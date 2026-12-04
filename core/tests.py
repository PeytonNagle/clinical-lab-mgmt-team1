import os
import smtplib
import subprocess
import sys
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from axes.models import AccessAttempt
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.core.management import CommandError, call_command
from django.template import RequestContext, Template
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from lab.models import Patient, TestOrder

from .models import ActivityLog, User, LabInfo
from .utils import log_event, notify_lab_managers


class UserModelTests(TestCase):
    def test_new_user_must_change_password_and_keeps_role(self):
        user = User.objects.create_user(
            username="tech1", password="s3cret-pass", role=User.Role.TECHNICIAN
        )
        self.assertTrue(user.must_change_password)
        self.assertEqual(user.role, User.Role.TECHNICIAN)

    def test_role_has_seven_choices(self):
        self.assertEqual(len(User.Role.choices), 7)


class SeedCommandTests(TestCase):
    def test_seed_twice_does_not_duplicate(self):
        call_command("seed", stdout=StringIO())
        call_command("seed", stdout=StringIO())

        seeded = ["manager1", "collector1", "tech1", "pathologist1", "cashier1", "patient1", "provider1"]
        self.assertEqual(User.objects.filter(username__in=seeded).count(), 7)
        self.assertEqual(User.objects.count(), 7)
        self.assertEqual(Patient.objects.count(), 10)

    def test_seed_puts_orders_at_each_validation_step(self):
        call_command("seed", stdout=StringIO())
        call_command("seed", stdout=StringIO())

        statuses = list(TestOrder.objects.exclude(status=TestOrder.Status.PENDING).values_list("status", flat=True))
        self.assertEqual(sorted(statuses), ["completed", "completed", "tech_validated", "validated"])
        validated = TestOrder.objects.get(status=TestOrder.Status.VALIDATED)
        self.assertEqual(validated.validated_by.username, "pathologist1")
        self.assertEqual(validated.tech_validated_by.username, "tech1")
        self.assertEqual(sum(order.has_critical() for order in TestOrder.objects.all()), 1)
        # Orders 1 to 10 are used by sample_data/, so they get no results.
        for order in TestOrder.objects.order_by("created_at", "pk")[:10]:
            self.assertEqual(order.panel_results(), [])


class BaseTemplateTests(TestCase):
    def render_page(self, user):
        request = RequestFactory().get("/")
        request.user = user
        page = Template('{% extends "base.html" %}{% block content %}page body{% endblock %}')
        return page.render(RequestContext(request))

    def test_navbar_shows_user_only_when_logged_in(self):
        user = User.objects.create_user(
            username="tech1", first_name="Aisha", last_name="Patel", role=User.Role.TECHNICIAN
        )
        logged_in = self.render_page(user)
        self.assertIn("Aisha Patel", logged_in)
        self.assertIn("Lab Technician", logged_in)

        anonymous = self.render_page(AnonymousUser())
        self.assertIn("page body", anonymous)
        self.assertNotIn("Lab Technician", anonymous)


class HomeRedirectTests(TestCase):
    def test_logged_out_user_is_sent_to_login(self):
        response = self.client.get("/")
        self.assertRedirects(response, "/accounts/login/?next=/", fetch_redirect_response=False)

    def test_each_staff_role_lands_on_its_home_page(self):
        staff_roles = [
            User.Role.LAB_MANAGER,
            User.Role.SPECIMEN_COLLECTOR,
            User.Role.TECHNICIAN,
            User.Role.PATHOLOGIST,
            User.Role.CASHIER,
        ]
        for role in staff_roles:
            with self.subTest(role=role):
                self.client.force_login(User.objects.create_user(username=role, role=role, must_change_password=False))
                response = self.client.get("/", follow=True)
                self.assertContains(response, f"{role.label} home")

    def test_patient_and_provider_go_to_the_portal(self):
        for role in (User.Role.PATIENT, User.Role.HEALTHCARE_PROVIDER):
            with self.subTest(role=role):
                self.client.force_login(User.objects.create_user(username=role, role=role, must_change_password=False))
                self.assertRedirects(self.client.get("/"), reverse("portal"))


class StaffLoginTests(TestCase):
    def login(self, username, password="s3cret-pass"):
        return self.client.post("/accounts/login/", {"username": username, "password": password}, follow=True)

    def test_correct_password_lands_on_role_home(self):
        User.objects.create_user(
            username="tech1", password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
        )
        response = self.login("tech1")
        self.assertRedirects(response, "/home/technician/", target_status_code=200)

    def test_wrong_password_is_rejected(self):
        User.objects.create_user(
            username="tech1", password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
        )
        response = self.login("tech1", password="wrong")
        self.assertFalse(response.context["user"].is_authenticated)
        self.assertTrue(response.context["form"].errors)

    def test_patient_is_blocked_on_staff_login(self):
        User.objects.create_user(
            username="pat1", password="s3cret-pass", role=User.Role.PATIENT, must_change_password=False
        )
        response = self.login("pat1")
        self.assertFalse(response.context["user"].is_authenticated)
        self.assertContains(response, "Patient accounts can&#x27;t sign in here.")


class LockoutTests(TestCase):
    def setUp(self):
        User.objects.create_user(
            username="tech1", password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
        )

    def login(self, password="s3cret-pass", username="tech1"):
        return self.client.post("/accounts/login/", {"username": username, "password": password})

    def fail(self, times):
        for _ in range(times):
            self.login(password="wrong")

    def assert_logged_in(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_four_failures_still_allow_login(self):
        self.fail(4)
        self.assert_logged_in(self.login())

    def test_fifth_failure_locks_the_account(self):
        self.fail(5)
        response = self.login()
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, "locked", status_code=429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_success_resets_the_count(self):
        self.fail(4)
        self.assert_logged_in(self.login())
        self.client.logout()
        self.fail(4)
        self.assert_logged_in(self.login())

    def test_lock_does_not_expire(self):
        self.fail(5)
        AccessAttempt.objects.update(attempt_time=timezone.now() - timedelta(days=30))
        self.assertEqual(self.login().status_code, 429)

    def test_lockout_emails_managers_and_logs_once(self):
        User.objects.create_user(username="m1", email="m1@lab.test", role=User.Role.LAB_MANAGER)
        self.fail(5)
        self.login()  # still locked: must not email again

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["m1@lab.test"])
        self.assertIn("tech1", mail.outbox[0].subject)
        locked = ActivityLog.objects.filter(action="account_locked")
        self.assertEqual(locked.count(), 1)
        self.assertIn("tech1", locked.get().details)

    def test_plain_unknown_username_sends_no_email(self):
        User.objects.create_user(username="m1", email="m1@lab.test", role=User.Role.LAB_MANAGER)
        for _ in range(5):
            self.login(username="ghost", password="wrong")

        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(ActivityLog.objects.filter(action="account_locked").exists())

    def test_unknown_username_locks_without_email_or_log(self):
        User.objects.create_user(username="m1", email="m1@lab.test", role=User.Role.LAB_MANAGER)
        for _ in range(5):
            response = self.login(username="ghost\nBcc: x@y.test", password="wrong")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(ActivityLog.objects.filter(action="account_locked").exists())

    def test_lock_is_per_username(self):
        User.objects.create_user(
            username="tech2", password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
        )
        self.fail(5)
        self.assert_logged_in(self.login(username="tech2"))


class PasswordTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tech1", password="temp-pass-123", role=User.Role.TECHNICIAN)
        self.client.force_login(self.user)

    def test_flagged_user_is_forced_to_set_password(self):
        response = self.client.get("/home/technician/")
        self.assertRedirects(response, "/accounts/password/set/")

    def test_setting_password_clears_flag(self):
        reused = self.client.post(
            "/accounts/password/set/", {"new_password1": "temp-pass-123", "new_password2": "temp-pass-123"}
        )
        self.assertTrue(reused.context["form"].errors)

        response = self.client.post(
            "/accounts/password/set/", {"new_password1": "fresh-pass-456", "new_password2": "fresh-pass-456"}, follow=True
        )
        self.assertRedirects(response, "/home/technician/")
        self.user.refresh_from_db()
        self.assertFalse(self.user.must_change_password)
        self.assertTrue(self.user.check_password("fresh-pass-456"))

    def test_change_password_saves_new_password(self):
        self.user.must_change_password = False
        self.user.save()
        self.client.post(
            "/accounts/password/change/",
            {"old_password": "temp-pass-123", "new_password1": "fresh-pass-456", "new_password2": "fresh-pass-456"},
        )
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("fresh-pass-456"))


class CreateLabManagerCommandTests(TestCase):
    def test_creates_lab_manager_with_temporary_password(self):
        out = StringIO()
        call_command("create_lab_manager", "boss", stdout=out)

        temporary_password = out.getvalue().split("Temporary password: ")[1].split()[0]
        user = User.objects.get(username="boss")
        self.assertEqual(user.role, User.Role.LAB_MANAGER)
        self.assertTrue(user.must_change_password)
        self.assertTrue(user.check_password(temporary_password))

    def test_refuses_existing_username(self):
        User.objects.create_user(username="boss", role=User.Role.TECHNICIAN)
        with self.assertRaises(CommandError):
            call_command("create_lab_manager", "boss", stdout=StringIO())

#verify manager can correctly create a staff account
class StaffRegistrationTests(TestCase):

    def test_lab_manager_can_create_staff_account(self):
        manager = User.objects.create_user(
            username="manager_test",
            password="testpassword123",
            role=User.Role.LAB_MANAGER,
            must_change_password=False
        )

        self.client.force_login(manager)

        response = self.client.post("/staff/register/", {
            "username": "newtech",
            "first_name": "John",
            "last_name": "Smith",
            "email": "john@example.com",
            "role": User.Role.TECHNICIAN
        })

        self.assertEqual(response.status_code, 200)

        new_user = User.objects.get(username="newtech")

        self.assertEqual(new_user.role, User.Role.TECHNICIAN)

        self.assertTrue(new_user.must_change_password)

        self.assertTrue(new_user.has_usable_password())       
        temporary_password = response.context["temporary_password"]
        self.assertTrue(new_user.check_password(temporary_password))

    #verify no other type of user can create a staff account other than lab manager (tech)
    def test_non_manager_cannot_create_staff_account(self):
        technician = User.objects.create_user(
            username="tech_test",
            password="testpassword123",
            role=User.Role.TECHNICIAN,
            must_change_password=False
        )

        self.client.force_login(technician)

        response = self.client.post("/staff/register/", {
            "username": "newtech",
            "first_name": "John",
            "last_name": "Smith",
            "email": "john@example.com",
            "role": User.Role.TECHNICIAN
        })

        self.assertEqual(response.status_code, 403)

        self.assertFalse(
            User.objects.filter(username="newtech").exists()
        )

class ActivityLogTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tech1", role=User.Role.TECHNICIAN)
        self.patient = Patient.objects.create(
            first_name="Jane", last_name="Doe", date_of_birth="1990-01-01",
            gender=Patient.Gender.FEMALE, address="1 Main St", phone="555-0100",
            insurance_provider="Acme", insurance_policy_number="P-1",
        )

    def test_log_event_saves_user_action_patient_and_details(self):
        entry = log_event(self.user, "order_created", patient=self.patient, details="Order 1")

        self.assertEqual(ActivityLog.objects.count(), 1)
        saved = ActivityLog.objects.get()
        self.assertEqual(saved, entry)
        self.assertEqual(saved.user, self.user)
        self.assertEqual(saved.action, "order_created")
        self.assertEqual(saved.patient, self.patient)
        self.assertEqual(saved.details, "Order 1")

    def test_log_event_without_patient(self):
        entry = log_event(self.user, "results_imported")
        self.assertIsNone(entry.patient)
        self.assertEqual(entry.details, "")

    def test_anonymous_user_is_saved_as_none(self):
        entry = log_event(AnonymousUser(), "login_failed")
        self.assertIsNone(entry.user)

    def test_entries_come_back_newest_first(self):
        old = log_event(self.user, "first")
        new = log_event(self.user, "second")
        # Both rows can share a timestamp within one test, so push the first one into the past.
        ActivityLog.objects.filter(pk=old.pk).update(timestamp=timezone.now() - timedelta(minutes=5))

        self.assertEqual(list(ActivityLog.objects.all()), [new, old])


class LoginLogoutLogTests(TestCase):
    """SXFT-107 K1: spec 6.5.1, sign-ins and sign-outs go in the activity log."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="tech1", password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
        )

    def login(self, password="s3cret-pass"):
        return self.client.post(reverse("login"), {"username": "tech1", "password": password})

    def test_login_is_logged(self):
        self.login()
        entry = ActivityLog.objects.get(action="logged_in")
        self.assertEqual(entry.user, self.user)
        self.assertIsNone(entry.patient)

    def test_logout_is_logged(self):
        self.login()
        self.client.post(reverse("logout"))
        self.assertEqual(
            list(ActivityLog.objects.order_by("pk").values_list("action", "user")),
            [("logged_in", self.user.pk), ("logged_out", self.user.pk)],
        )

    def test_failed_login_is_not_logged_as_a_login(self):
        self.login(password="wrong")
        self.assertFalse(ActivityLog.objects.filter(action="logged_in").exists())

    def test_logout_without_a_session_logs_nothing(self):
        self.client.post(reverse("logout"))
        self.assertFalse(ActivityLog.objects.exists())


class LabInfoTests(TestCase):
    """SXFT-16: the lab manager stores the lab's name, address and hours; every page shows them."""

    def setUp(self):
        self.url = reverse("lab_info")

    def login_as(self, role):
        user = User.objects.create_user(username=role, role=role, must_change_password=False)
        self.client.force_login(user)
        return user

    def post_info(self, **overrides):
        data = {"name": "Desert Clinical Lab", "address": "123 Main St, Tucson, AZ", "phone": "520-555-0101",
                "hours": "Mon-Fri 7am-5pm", "low_stock_percent": 20}
        data.update(overrides)
        return self.client.post(self.url, data)

    def test_manager_saves_lab_info(self):
        self.login_as(User.Role.LAB_MANAGER)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertRedirects(self.post_info(), self.url)
        self.assertEqual(LabInfo.load().name, "Desert Clinical Lab")
        self.assertTrue(ActivityLog.objects.filter(action="lab_info_updated").exists())

    def test_saving_again_edits_the_same_row(self):
        self.login_as(User.Role.LAB_MANAGER)
        self.post_info()
        self.post_info(name="New Name")
        self.assertEqual(LabInfo.objects.count(), 1)
        self.assertEqual(LabInfo.load().name, "New Name")

    def test_all_fields_are_required(self):
        self.login_as(User.Role.LAB_MANAGER)
        response = self.post_info(name="", address="", phone="", hours="")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(LabInfo.objects.exists())

    def test_other_roles_are_forbidden(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post_info().status_code, 403)
        self.assertFalse(LabInfo.objects.exists())

    def test_footer_shows_lab_info(self):
        LabInfo.objects.create(name="Desert Clinical Lab", address="123 Main St", phone="520-555-0101", hours="Mon-Fri 7am-5pm")
        response = self.client.get(reverse("login"))
        self.assertContains(response, "Desert Clinical Lab")
        self.assertContains(response, "520-555-0101")
        self.assertContains(response, "Mon-Fri 7am-5pm")

    def test_no_footer_before_lab_info_is_saved(self):
        self.assertNotContains(self.client.get(reverse("login")), "<footer")
    
    def test_bad_phone_is_rejected(self):
        self.login_as(User.Role.LAB_MANAGER)
        response = self.post_info(phone="not a phone")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(LabInfo.objects.exists())

    def test_lab_info_is_in_the_admin(self):
        from django.contrib import admin
        self.assertIn(LabInfo, admin.site._registry)


class NotifyLabManagersTests(TestCase):
    """SXFT-15: one email to every active lab manager that has an address."""

    def make_user(self, username, role=User.Role.LAB_MANAGER, **fields):
        return User.objects.create_user(username=username, role=role, **fields)

    def test_shared_address_gets_one_copy(self):
        self.make_user("m1", email="lab@lab.test")
        self.make_user("m2", email="lab@lab.test")

        self.assertEqual(notify_lab_managers("Locked out", "body"), 1)
        self.assertEqual(mail.outbox[0].to, ["lab@lab.test"])

    def test_sends_one_email_to_every_active_manager_with_an_address(self):
        self.make_user("m1", email="m1@lab.test")
        self.make_user("m2", email="m2@lab.test")

        sent = notify_lab_managers("Locked out", "tech1 is locked out")

        self.assertEqual(sent, 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(sorted(mail.outbox[0].to), ["m1@lab.test", "m2@lab.test"])
        self.assertEqual(mail.outbox[0].subject, "Locked out")
        self.assertEqual(mail.outbox[0].body, "tech1 is locked out")

    def test_skips_inactive_blank_email_and_other_roles(self):
        self.make_user("ok", email="ok@lab.test")
        self.make_user("inactive", email="inactive@lab.test", is_active=False)
        self.make_user("blank", email="")
        self.make_user("tech", role=User.Role.TECHNICIAN, email="tech@lab.test")

        sent = notify_lab_managers("s", "b")

        self.assertEqual(sent, 1)
        self.assertEqual(mail.outbox[0].to, ["ok@lab.test"])

    def test_no_recipients_sends_nothing(self):
        self.make_user("blank", email="")

        self.assertEqual(notify_lab_managers("s", "b"), 0)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(ActivityLog.objects.exists())

    def test_send_failure_is_logged_not_raised(self):
        self.make_user("m1", email="m1@lab.test")

        for error in (smtplib.SMTPException("relay down"), OSError("connection refused")):
            with self.subTest(error=error):
                ActivityLog.objects.all().delete()
                with patch("core.utils.send_mail", side_effect=error):
                    with self.assertLogs("core.utils", level="ERROR"):
                        sent = notify_lab_managers("Locked out", "body")

                self.assertEqual(sent, 0)
                entry = ActivityLog.objects.get()
                self.assertEqual(entry.action, "email_failed")
                self.assertIsNone(entry.user)
                self.assertIn("Locked out", entry.details)
                self.assertIn(str(error), entry.details)

    def test_other_errors_are_not_swallowed(self):
        self.make_user("m1", email="m1@lab.test")

        with patch("core.utils.send_mail", side_effect=ValueError("bug")):
            with self.assertRaises(ValueError):
                notify_lab_managers("s", "b")


class UnlockPageTests(TestCase):
    """SXFT-15: the lab manager lists locked accounts and unlocks them."""

    def setUp(self):
        for name in ("tech1", "tech2"):
            User.objects.create_user(
                username=name, password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
            )
        self.manager = User.objects.create_user(
            username="m1", role=User.Role.LAB_MANAGER, must_change_password=False
        )

    def attempt(self, username, password="wrong"):
        return self.client.post("/accounts/login/", {"username": username, "password": password})

    def lock(self, username):
        for _ in range(5):
            self.attempt(username)

    def test_lists_only_locked_accounts(self):
        self.lock("tech1")
        self.attempt("tech2")  # one failure is not a lock
        self.client.force_login(self.manager)

        response = self.client.get(reverse("locked_accounts"))
        self.assertContains(response, "tech1")
        self.assertNotContains(response, "tech2")

    def test_unlock_lets_the_user_sign_in_and_is_logged(self):
        self.lock("tech1")
        self.client.force_login(self.manager)
        self.client.post(reverse("unlock_account"), {"username": "tech1"})
        self.client.logout()

        response = self.attempt("tech1", password="s3cret-pass")
        self.assertEqual(response.status_code, 302)
        entry = ActivityLog.objects.get(action="account_unlocked")
        self.assertEqual(entry.user, self.manager)
        self.assertIn("tech1", entry.details)

    def test_lists_account_locked_from_two_browsers(self):
        for agent, times in (("browser-a", 3), ("browser-b", 2)):
            for _ in range(times):
                self.client.post("/accounts/login/", {"username": "tech1", "password": "wrong"}, HTTP_USER_AGENT=agent)
        self.assertEqual(self.attempt("tech1", password="s3cret-pass").status_code, 429)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("locked_accounts")), "tech1")

        self.client.post(reverse("unlock_account"), {"username": "tech1"})
        self.client.logout()
        self.assertEqual(self.attempt("tech1", password="s3cret-pass").status_code, 302)

    def test_unknown_username_is_not_listed_or_unlocked(self):
        self.lock("ghost")
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get(reverse("locked_accounts")), "ghost")

        self.client.post(reverse("unlock_account"), {"username": "ghost"})
        self.assertFalse(ActivityLog.objects.filter(action="account_unlocked").exists())

    def test_blank_username_unlocks_nothing(self):
        self.lock("tech1")
        self.client.force_login(self.manager)
        self.client.post(reverse("unlock_account"), {"username": ""})

        self.assertContains(self.client.get(reverse("locked_accounts")), "tech1")
        self.assertFalse(ActivityLog.objects.filter(action="account_unlocked").exists())

    def test_unlocking_an_account_that_is_not_locked_logs_nothing(self):
        self.attempt("tech2")
        self.client.force_login(self.manager)
        self.client.post(reverse("unlock_account"), {"username": "tech2"})

        self.assertFalse(ActivityLog.objects.filter(action="account_unlocked").exists())

    def test_other_roles_get_403(self):
        self.lock("tech2")
        self.client.force_login(User.objects.get(username="tech1"))
        self.assertEqual(self.client.get(reverse("locked_accounts")).status_code, 403)
        self.assertEqual(self.client.post(reverse("unlock_account"), {"username": "tech2"}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.attempt("tech2", password="s3cret-pass").status_code, 429)


def load_settings(**env_vars):
    # Settings load once per process, so each case needs a fresh interpreter.
    code = (
        "from django.conf import settings; "
        "print(settings.SECRET_KEY, settings.DEBUG, ','.join(settings.ALLOWED_HOSTS))"
    )
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings", **env_vars}
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=settings.BASE_DIR, env=env, capture_output=True, text=True,
    )


class SettingsFromEnvTests(SimpleTestCase):
    def test_reads_secret_key_debug_and_allowed_hosts_from_env(self):
        result = load_settings(
            SECRET_KEY="key-from-env", DEBUG="False", ALLOWED_HOSTS="clms.example.com,localhost"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "key-from-env False clms.example.com,localhost")

    def test_refuses_to_start_without_secret_key_when_debug_is_off(self):
        result = load_settings(SECRET_KEY="", DEBUG="False")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SECRET_KEY", result.stderr)


class AccessDeniedTests(TestCase):
    """SXFT-93: one rule for "not allowed". A wrong role gets a 403 with the same friendly page;
    someone not logged in is sent to log in."""

    @classmethod
    def setUpTestData(cls):
        from inventory.models import SupplyItem
        from lab.models import Sample
        from lab.tests import make_order

        cls.users = {
            role: User.objects.create_user(username=f"u-{role}", role=role, must_change_password=False)
            for role in User.Role
        }
        cls.order = make_order(["BMP"])
        cls.sample = Sample.objects.create(order=make_order(["BMP"]), sample_type=Sample.SampleType.BLOOD)
        cls.item = SupplyItem.objects.first()

    def login_as(self, role):
        self.client.force_login(self.users[role])

    def assert_denied(self, response, role):
        self.assertEqual(response.status_code, 403)
        self.assertTemplateUsed(response, "403.html")
        self.assertContains(response, "You don't have access to this", status_code=403)
        self.assertContains(response, f"logged in as a {User.Role(role).label}", status_code=403)

    def test_technician_on_manager_page_gets_the_403_page(self):
        self.login_as(User.Role.TECHNICIAN)
        response = self.client.get(reverse("lab_info"))
        self.assert_denied(response, User.Role.TECHNICIAN)
        self.assertContains(response, "Back to home", status_code=403)
        self.assertContains(response, f'href="{reverse("home")}"', status_code=403)
        self.assertNotContains(response, "PermissionDenied", status_code=403)

    def test_anonymous_user_is_sent_to_login_not_403(self):
        url = reverse("lab_info")
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('login')}?next={url}", fetch_redirect_response=False)

    def test_wrong_role_posting_an_action_gets_the_same_page(self):
        self.login_as(User.Role.CASHIER)
        response = self.client.post(reverse("sample_print", args=[self.sample.pk]))
        self.assert_denied(response, User.Role.CASHIER)
        self.sample.refresh_from_db()
        self.assertFalse(self.sample.is_printed)

    def test_register_staff_uses_the_same_page(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assert_denied(self.client.get(reverse("register_staff")), User.Role.TECHNICIAN)

    def test_patient_on_a_staff_page_can_go_back_to_their_portal(self):
        self.login_as(User.Role.PATIENT)
        response = self.client.get(reverse("patient_list"))
        self.assert_denied(response, User.Role.PATIENT)
        self.assertContains(response, f'href="{reverse("home")}"', status_code=403)

    def test_each_restricted_url_allows_only_its_roles(self):
        R = User.Role
        manager, collector, tech, cashier = R.LAB_MANAGER, R.SPECIMEN_COLLECTOR, R.TECHNICIAN, R.CASHIER
        staff = {manager, collector, tech, R.PATHOLOGIST, cashier}
        # (method, url, roles allowed, status the allowed role gets)
        cases = [
            ("get", reverse("lab_info"), {manager}, 200),
            ("get", reverse("locked_accounts"), {manager}, 200),
            ("get", reverse("register_staff"), {manager}, 200),
            ("get", reverse("item_list"), {manager}, 200),
            ("get", reverse("item_detail", args=[self.item.pk]), {manager}, 200),
            ("get", reverse("reorder_list"), {manager}, 200),
            ("get", reverse("result_upload"), {tech}, 200),
            ("get", reverse("collector_dashboard"), {collector, manager}, 200),
            ("get", reverse("sample_label", args=[self.sample.pk]), {collector, manager}, 200),
            ("get", reverse("checkout", args=[self.order.pk]), {cashier}, 200),
            ("get", reverse("patient_list"), staff, 200),
            ("get", reverse("order_list"), staff, 200),
            ("post", reverse("unlock_account"), {manager}, 302),
            ("post", reverse("sample_reprint", args=[self.sample.pk]), {manager}, 302),
            ("post", reverse("collect_sample", args=[self.order.pk]), {collector}, 302),
        ]
        for method, url, allowed, ok_status in cases:
            for role in User.Role:
                with self.subTest(method=method, url=url, role=role):
                    self.login_as(role)
                    response = getattr(self.client, method)(url)
                    if role in allowed:
                        self.assertEqual(response.status_code, ok_status)
                    else:
                        self.assert_denied(response, role)

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import ActivityLog, User, STAFF_ROLES
from inventory.models import StockLot, SupplyItem, TestSupply

from .barcodes import barcode_svg
from .importer import ParseError, import_results, parse_line
from .models import BMPResult, CBCResult, LipidResult, Patient, Sample, TestOrder, TestType
from .phone import normalize_phone


def make_patient(**overrides):
    """Build (unsaved) a Patient with valid values for every required field."""
    data = {
        "first_name": "Jane",
        "last_name": "Doe",
        "date_of_birth": date(1990, 5, 17),
        "gender": Patient.Gender.FEMALE,
        "address": "123 Main St, Tucson, AZ",
        "phone": "520-555-0100",
        "insurance_provider": "Acme Health",
        "insurance_policy_number": "POL-12345",
    }
    data.update(overrides)
    return Patient(**data)


class PatientModelTests(TestCase):
    def test_patient_saves_and_is_active_by_default(self):
        patient = make_patient()
        patient.full_clean()
        patient.save()
        self.assertTrue(Patient.objects.filter(pk=patient.pk).exists())
        self.assertTrue(patient.is_active)

    def test_missing_first_name_fails_validation(self):
        patient = make_patient(first_name="")
        with self.assertRaises(ValidationError) as ctx:
            patient.full_clean()
        self.assertIn("first_name", ctx.exception.message_dict)

    def test_deactivate_keeps_row_but_marks_inactive(self):
        patient = make_patient()
        patient.save()
        patient.deactivate()
        patient.refresh_from_db()
        self.assertFalse(patient.is_active)
        self.assertTrue(Patient.objects.filter(pk=patient.pk).exists())


PATIENT_FORM_DATA = {
    "first_name": "Jane",
    "last_name": "Doe",
    "date_of_birth": "1990-05-17",
    "gender": Patient.Gender.FEMALE,
    "address": "123 Main St, Tucson, AZ",
    "phone": "520-555-0100",
    "email": "",
    "insurance_provider": "Acme Health",
    "insurance_policy_number": "POL-12345",
}


class NormalizePhoneTests(SimpleTestCase):
    def test_every_accepted_format_becomes_the_recommended_one(self):
        for typed in ["5205550142", "520-555-0142", "(520) 555-0142", "520.555.0142", " 520 555 0142 ", "+1 520 555 0142", "1-520-555-0142"]:
            with self.subTest(typed=typed):
                self.assertEqual(normalize_phone(typed), "520-555-0142")

    def test_a_number_with_another_country_code_is_kept_as_plus_digits(self):
        self.assertEqual(normalize_phone("+44 20 7946 0958"), "+442079460958")

    def test_numbers_that_cannot_be_read_are_rejected(self):
        for typed in ["call me", "520-555-014", "520-555-0142 x12", "+1 520 555 014", "25205550142", "+0123456789", "+5203732222", "５２０５５５０１４２"]:
            with self.subTest(typed=typed):
                with self.assertRaises(ValidationError):
                    normalize_phone(typed)


class PatientViewTests(TestCase):
    def login_as(self, role):
        user = User.objects.create_user(
            username=role, password="s3cret-pass", role=role, must_change_password=False
        )
        self.client.force_login(user)
        return user

    def test_cashier_creates_patient_with_insurance(self):
        self.login_as(User.Role.CASHIER)
        response = self.client.post(reverse("patient_create"), PATIENT_FORM_DATA)
        self.assertRedirects(response, reverse("patient_list"))
        patient = Patient.objects.get()
        self.assertEqual(patient.insurance_provider, "Acme Health")
        self.assertEqual(patient.insurance_policy_number, "POL-12345")
        self.assertTrue(patient.is_active)

    def test_create_with_missing_insurance_shows_error_and_saves_nothing(self):
        self.login_as(User.Role.CASHIER)
        data = {**PATIENT_FORM_DATA, "insurance_policy_number": ""}
        response = self.client.post(reverse("patient_create"), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("insurance_policy_number", response.context["form"].errors)
        self.assertFalse(Patient.objects.exists())

    def test_policy_number_with_a_bad_character_is_rejected(self):
        self.login_as(User.Role.CASHIER)
        data = {**PATIENT_FORM_DATA, "insurance_policy_number": "POL 12345"}
        response = self.client.post(reverse("patient_create"), data)
        self.assertEqual(list(response.context["form"].errors), ["insurance_policy_number"])
        self.assertFalse(Patient.objects.exists())

    def test_patient_phone_is_cleaned_and_an_unreadable_one_is_rejected(self):
        self.login_as(User.Role.CASHIER)
        self.client.post(reverse("patient_create"), {**PATIENT_FORM_DATA, "phone": "(520) 555 0142"})
        self.assertEqual(Patient.objects.get().phone, "520-555-0142")
        response = self.client.post(reverse("patient_create"), {**PATIENT_FORM_DATA, "phone": "call me"})
        self.assertEqual(list(response.context["form"].errors), ["phone"])
        self.assertEqual(Patient.objects.count(), 1)

    def test_cashier_updates_patient(self):
        self.login_as(User.Role.CASHIER)
        patient = make_patient()
        patient.save()
        data = {**PATIENT_FORM_DATA, "phone": "520-555-9999"}
        response = self.client.post(reverse("patient_update", args=[patient.pk]), data)
        self.assertRedirects(response, reverse("patient_list"))
        patient.refresh_from_db()
        self.assertEqual(patient.phone, "520-555-9999")

    def test_cashier_removes_patient_and_row_is_kept(self):
        self.login_as(User.Role.CASHIER)
        patient = make_patient()
        patient.save()
        response = self.client.post(reverse("patient_remove", args=[patient.pk]))
        self.assertRedirects(response, reverse("patient_list"))
        patient.refresh_from_db()
        self.assertFalse(patient.is_active)

    def test_removed_patient_is_hidden_from_list_and_cannot_be_edited(self):
        self.login_as(User.Role.CASHIER)
        active = make_patient(first_name="Active")
        active.save()
        removed = make_patient(first_name="Removed", is_active=False)
        removed.save()
        response = self.client.get(reverse("patient_list"))
        self.assertEqual(list(response.context["patients"]), [active])
        response = self.client.get(reverse("patient_update", args=[removed.pk]))
        self.assertEqual(response.status_code, 404)

    def test_list_search_filters_by_name(self):
        self.login_as(User.Role.CASHIER)
        make_patient(first_name="Jane", last_name="Doe").save()
        make_patient(first_name="Carlos", last_name="Garcia").save()
        response = self.client.get(reverse("patient_list"), {"q": "garc"})
        self.assertEqual([p.last_name for p in response.context["patients"]], ["Garcia"])

    def test_list_search_finds_a_phone_however_it_is_typed(self):
        self.login_as(User.Role.CASHIER)
        make_patient(first_name="Jane", phone="520-555-0142").save()
        make_patient(first_name="Carlos", phone="520-555-0199").save()
        for query in ["5205550142", "(520) 555 0142", "5550142"]:
            with self.subTest(query=query):
                response = self.client.get(reverse("patient_list"), {"q": query})
                self.assertEqual([p.first_name for p in response.context["patients"]], ["Jane"])

    def test_technician_can_create_but_not_remove(self):
        self.login_as(User.Role.TECHNICIAN)
        response = self.client.post(reverse("patient_create"), PATIENT_FORM_DATA)
        self.assertRedirects(response, reverse("patient_list"))
        patient = Patient.objects.get()
        response = self.client.post(reverse("patient_remove", args=[patient.pk]))
        self.assertEqual(response.status_code, 403)
        patient.refresh_from_db()
        self.assertTrue(patient.is_active)

    def test_lab_manager_and_collector_can_remove(self):
        for role in (User.Role.LAB_MANAGER, User.Role.SPECIMEN_COLLECTOR):
            with self.subTest(role=role):
                self.login_as(role)
                patient = make_patient()
                patient.save()
                self.client.post(reverse("patient_remove", args=[patient.pk]))
                patient.refresh_from_db()
                self.assertFalse(patient.is_active)

    def test_get_on_remove_only_shows_confirmation(self):
        self.login_as(User.Role.CASHIER)
        patient = make_patient()
        patient.save()
        response = self.client.get(reverse("patient_remove", args=[patient.pk]))
        self.assertEqual(response.status_code, 200)
        patient.refresh_from_db()
        self.assertTrue(patient.is_active)

    def test_non_staff_role_is_forbidden(self):
        self.login_as(User.Role.PATIENT)
        response = self.client.get(reverse("patient_list"))
        self.assertEqual(response.status_code, 403)

    def test_logged_out_user_is_sent_to_login(self):
        response = self.client.get(reverse("patient_list"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])


class TestOrderModelTests(TestCase):
    def make_order(self, **overrides):
        patient = make_patient()
        patient.save()
        cashier = User.objects.create_user(
            username="cashier", password="s3cret-pass", role=User.Role.CASHIER
        )
        data = {
            "patient": patient,
            "source": TestOrder.Source.WALK_IN,
            "physician_name": "Dr. Ana Patel",
            "physician_license_id": "AZ-12345",
            "entered_by": cashier,
        }
        data.update(overrides)
        return TestOrder.objects.create(**data)

    def test_migrate_seeds_bmp_cbc_and_lipid_panel(self):
        self.assertEqual(
            dict(TestType.objects.values_list("code", "name")),
            {
                "BMP": "Basic metabolic panel",
                "CBC": "Complete blood count",
                "LIPID": "Lipid panel",
            },
        )

    def test_order_with_several_tests_is_pending_and_listed_under_patient(self):
        order = self.make_order()
        order.tests.set(TestType.objects.all())
        order.refresh_from_db()
        self.assertEqual(order.status, TestOrder.Status.PENDING)
        self.assertEqual(order.tests.count(), 3)
        self.assertEqual(list(order.patient.orders.all()), [order])

    def test_physician_license_id_is_trimmed_and_uppercased_on_save(self):
        order = self.make_order(physician_license_id="  az-12345 ")
        order.refresh_from_db()
        self.assertEqual(order.physician_license_id, "AZ-12345")


class OrderViewTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="tech", password="s3cret-pass", role=User.Role.TECHNICIAN, must_change_password=False
        )
        self.client.force_login(self.staff)

    def add_patient(self, **overrides):
        patient = make_patient(**overrides)
        patient.save()
        return patient

    def add_order(self, patient=None, codes=("BMP",), **overrides):
        data = {
            "patient": patient or self.add_patient(),
            "source": TestOrder.Source.WALK_IN,
            "physician_name": "Dr. Ana Patel",
            "physician_license_id": "AZ-12345",
            "insurance_provider": "Acme Health",
            "insurance_policy_number": "POL-12345",
            "entered_by": self.staff,
        }
        data.update(overrides)
        order = TestOrder.objects.create(**data)
        order.tests.set(TestType.objects.filter(code__in=codes))
        return order

    def form_data(self, patient, **overrides):
        data = {
            "patient": patient.pk,
            "source": "phone_in",
            "tests": list(TestType.objects.filter(code__in=["BMP", "LIPID"]).values_list("pk", flat=True)),
            "physician_name": "Dr. Ana Patel",
            "physician_license_id": "  az-12345 ",
            "physician_phone": " (520) 555-0199 ",
            "insurance_provider": "  Aetna ",
            "insurance_policy_number": " AET-558812 ",
        }
        data.update(overrides)
        return data

    def test_staff_places_order_and_lands_on_the_list(self):
        patient = self.add_patient(first_name="James", last_name="Anderson")
        response = self.client.post(reverse("order_create"), self.form_data(patient), follow=True)
        order = TestOrder.objects.get()
        self.assertRedirects(response, reverse("order_list"))
        self.assertContains(response, f"Order #{order.pk} created for Anderson, James")
        self.assertEqual(order.patient, patient)
        self.assertEqual(order.entered_by, self.staff)
        self.assertEqual(order.status, TestOrder.Status.PENDING)
        self.assertEqual(order.source, TestOrder.Source.PHONE_IN)
        self.assertEqual(order.physician_license_id, "AZ-12345")
        self.assertEqual(order.physician_phone, "520-555-0199")
        self.assertEqual((order.insurance_provider, order.insurance_policy_number), ("Aetna", "AET-558812"))
        self.assertEqual(sorted(order.tests.values_list("code", flat=True)), ["BMP", "LIPID"])

    def test_valid_order_is_logged_once_for_its_patient(self):
        patient = self.add_patient()
        self.client.post(reverse("order_create"), self.form_data(patient))
        order = TestOrder.objects.get()
        entry = ActivityLog.objects.get(action="order_created")
        self.assertEqual(ActivityLog.objects.exclude(action="logged_in").count(), 1)
        self.assertEqual((entry.user, entry.patient), (self.staff, patient))
        self.assertIn(f"Order #{order.pk}", entry.details)
        self.assertIn("BMP", entry.details)
        self.assertIn("Phone-in", entry.details)

    def test_invalid_order_is_not_logged(self):
        patient = self.add_patient()
        self.client.post(reverse("order_create"), {**self.form_data(patient), "tests": []})
        self.assertFalse(ActivityLog.objects.exclude(action="logged_in").exists())

    def test_each_required_field_is_enforced_and_nothing_is_saved(self):
        patient = self.add_patient()
        blanks = {
            "patient": "",
            "source": "",
            "tests": [],
            "physician_name": "   ",
            "physician_license_id": "   ",
            "insurance_provider": "   ",
            "insurance_policy_number": "   ",
        }
        for field, blank in blanks.items():
            with self.subTest(field=field):
                data = {**self.form_data(patient), field: blank}
                response = self.client.post(reverse("order_create"), data)
                self.assertEqual(list(response.context["form"].errors), [field])
        self.assertFalse(TestOrder.objects.exists())

    def test_physician_phone_is_optional_but_must_be_readable_if_given(self):
        patient = self.add_patient()
        self.client.post(reverse("order_create"), self.form_data(patient, physician_phone=""))
        self.assertEqual(TestOrder.objects.get().physician_phone, "")
        response = self.client.post(reverse("order_create"), self.form_data(patient, physician_phone="call me"))
        self.assertEqual(list(response.context["form"].errors), ["physician_phone"])
        self.assertEqual(TestOrder.objects.count(), 1)

    def test_order_keeps_its_own_insurance_when_the_patient_changes_later(self):
        patient = self.add_patient()
        data = self.form_data(patient, insurance_provider="Cigna", insurance_policy_number="CIG-330945")
        self.client.post(reverse("order_create"), data)
        patient.insurance_provider = "Humana"
        patient.save()
        order = TestOrder.objects.get()
        self.assertEqual((order.insurance_provider, order.insurance_policy_number), ("Cigna", "CIG-330945"))

    def test_policy_number_with_a_space_is_rejected_on_its_own_field(self):
        response = self.client.post(reverse("order_create"), self.form_data(self.add_patient(), insurance_policy_number="AET 558812"))
        self.assertEqual(list(response.context["form"].errors), ["insurance_policy_number"])
        self.assertFalse(TestOrder.objects.exists())

    def test_self_pay_is_accepted_in_both_insurance_fields(self):
        data = self.form_data(self.add_patient(), insurance_provider="SELF-PAY", insurance_policy_number="SELF-PAY")
        self.client.post(reverse("order_create"), data)
        order = TestOrder.objects.get()
        self.assertEqual((order.insurance_provider, order.insurance_policy_number), ("SELF-PAY", "SELF-PAY"))

    def test_patient_in_url_fills_in_their_insurance_only_if_active(self):
        active = self.add_patient(insurance_provider="Aetna", insurance_policy_number="AET-558812")
        removed = self.add_patient(insurance_provider="Humana", insurance_policy_number="HUM-610284")
        removed.deactivate()
        response = self.client.get(reverse("order_create"), {"patient": active.pk})
        self.assertContains(response, 'value="Aetna"')
        self.assertContains(response, 'value="AET-558812"')
        response = self.client.get(reverse("order_create"), {"patient": removed.pk})
        self.assertNotContains(response, 'value="HUM-610284"')

    def test_patient_dropdown_is_labelled_and_a_bad_patient_in_url_is_ignored(self):
        self.add_patient()
        for query in ({}, {"patient": "abc"}, {"patient": "²"}, {"patient": "99999999999999999999999"}):
            with self.subTest(query=query):
                response = self.client.get(reverse("order_create"), query)
                self.assertContains(response, "Search for a patient")
                self.assertContains(response, "born 1990-05-17")

    def test_both_forms_suggest_stored_providers_and_self_pay(self):
        self.add_patient(insurance_provider="Aetna")
        self.add_order(insurance_provider="Cigna")
        for name in ("order_create", "patient_create"):
            response = self.client.get(reverse(name))
            for provider in ("Aetna", "Cigna", "SELF-PAY"):
                with self.subTest(form=name, provider=provider):
                    self.assertContains(response, f'<option value="{provider}">')

    def test_removed_patient_cannot_be_ordered_for(self):
        patient = self.add_patient()
        patient.deactivate()
        response = self.client.post(reverse("order_create"), self.form_data(patient))
        self.assertIn("patient", response.context["form"].errors)
        self.assertFalse(TestOrder.objects.exists())

    def test_patient_in_url_is_preselected_only_if_active(self):
        active = self.add_patient(first_name="James", last_name="Anderson")
        removed = self.add_patient(first_name="Gone", last_name="Smith")
        removed.deactivate()
        self.assertContains(
            self.client.get(reverse("order_create"), {"patient": active.pk}), f'<option value="{active.pk}" selected>'
        )
        response = self.client.get(reverse("order_create"), {"patient": removed.pk})
        self.assertNotContains(response, "selected>")
        self.assertNotContains(response, "Smith, Gone")

    def test_patient_and_provider_roles_are_forbidden(self):
        order = self.add_order()
        urls = [
            reverse("order_create"),
            reverse("order_list"),
            reverse("order_detail", args=[order.pk]),
        ]
        for role in (User.Role.PATIENT, User.Role.HEALTHCARE_PROVIDER):
            self.client.force_login(
                User.objects.create_user(username=role, password="s3cret-pass", role=role, must_change_password=False)
            )
            for url in urls:
                with self.subTest(role=role, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)
            with self.subTest(role=role, url="post"):
                response = self.client.post(reverse("order_create"), self.form_data(order.patient))
                self.assertEqual(response.status_code, 403)
        self.assertEqual(TestOrder.objects.count(), 1)

    def test_list_shows_newest_first_and_keeps_orders_of_removed_patients(self):
        older = self.add_order(self.add_patient(first_name="James", last_name="Anderson"), codes=("BMP", "CBC"))
        TestOrder.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=1))
        removed = self.add_patient(first_name="Rosa", last_name="Lopez")
        self.add_order(removed, source=TestOrder.Source.PHONE_IN)
        removed.deactivate()

        html = self.client.get(reverse("order_list")).content.decode()
        self.assertLess(html.index("Lopez, Rosa"), html.index("Anderson, James"))
        for text in ("BMP, CBC", "Phone-in", "Walk-in", "Pending", "Removed"):
            self.assertIn(text, html)

    def test_list_is_paginated_25_per_page(self):
        oldest = self.add_order()
        for _ in range(25):
            self.add_order()
        oldest_url = reverse("order_detail", args=[oldest.pk])
        self.assertNotContains(self.client.get(reverse("order_list")), oldest_url)
        self.assertContains(self.client.get(reverse("order_list"), {"page": 2}), oldest_url)

    def test_detail_shows_whole_order_even_if_patient_was_removed(self):
        order = self.add_order(
            codes=("BMP", "LIPID"),
            physician_phone="520-555-0199",
            insurance_provider="Cigna",
            insurance_policy_number="CIG-330945",
        )
        order.patient.deactivate()
        response = self.client.get(reverse("order_detail", args=[order.pk]))
        for text in (
            "Dr. Ana Patel", "AZ-12345", "520-555-0199", "Cigna", "CIG-330945", "tech", "Doe, Jane",
            "Basic metabolic panel", "Lipid panel",
        ):
            self.assertContains(response, text)

class OrderRoleAccessTests(TestCase):
    #setup
    def setUp(self):
        self.patient = make_patient()
        self.patient.save()
        self.order = make_order(patient=self.patient)
        self.urls = [
            reverse("order_create"),
            reverse("order_list"),
            reverse("order_detail", args=[self.order.pk]),
        ]

    def login_as(self, role):
        user = User.objects.create_user(username=f"{role}-user", role=role, must_change_password=False)
        self.client.force_login(user)
        return user

    def order_form_data(self):
        return {
            "patient": self.patient.pk,
            "source": "walk_in",
            "tests": [TestType.objects.get(code="CBC").pk],
            "physician_name": "Dr. Jorge Smith",
            "physician_license_id": "AZ-12345",
            "insurance_provider": "West Health",
            "insurance_policy_number": "POL-12345",
        }
    #tests
    def test_each_staff_role_can_create_an_order(self):
        for role in sorted(STAFF_ROLES):
            with self.subTest(role=role):
                user = self.login_as(role)
                self.assertEqual(self.client.get(reverse("order_create")).status_code, 200)
                response = self.client.post(reverse("order_create"), self.order_form_data())
                self.assertRedirects(response, reverse("order_list"))
                self.assertTrue(TestOrder.objects.filter(entered_by=user).exists())
        self.assertEqual(TestOrder.objects.count(), 1 + len(STAFF_ROLES))

    def test_patient_and_provider_roles_get_403(self):
        for role in (User.Role.PATIENT, User.Role.HEALTHCARE_PROVIDER):
            self.login_as(role)
            for url in self.urls:
                with self.subTest(role=role, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)
            with self.subTest(role=role, url="post"):
                response = self.client.post(reverse("order_create"), self.order_form_data())
                self.assertEqual(response.status_code, 403)
        self.assertEqual(TestOrder.objects.count(), 1)

    def test_logged_out_user_is_sent_to_login(self):
        for url in self.urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse("login"), response["Location"])
        response = self.client.post(reverse("order_create"), self.order_form_data())
        self.assertIn(reverse("login"), response["Location"])
        self.assertEqual(TestOrder.objects.count(), 1)

def make_order(codes=("BMP",), patient=None):
    """Save an order for the given panel codes, with a new patient unless one is given."""
    if patient is None:
        patient = make_patient()
        patient.save()
    cashier, _ = User.objects.get_or_create(
        username="cashier", defaults={"role": User.Role.CASHIER}
    )
    order = TestOrder.objects.create(
        patient=patient,
        source=TestOrder.Source.WALK_IN,
        physician_name="Dr. Ana Patel",
        physician_license_id="AZ-12345",
        entered_by=cashier,
    )
    order.tests.set(TestType.objects.filter(code__in=codes))
    return order


def collect_sample(order):
    """Mark the order's sample as collected, straight in the DB (no collector page, so no stock used)."""
    return Sample.objects.create(order=order, sample_type=Sample.SampleType.BLOOD, collected_at=timezone.now())


def make_collected_order(codes=("BMP",), patient=None):
    """An order whose sample has been collected, so the importer accepts its results (SXFT-100)."""
    order = make_order(codes, patient)
    collect_sample(order)
    return order


def stock_everything(quantity=100):
    """Put a fresh lot of every supply item in stock, so collecting isn't blocked."""
    manager, _ = User.objects.get_or_create(username="stock-manager", defaults={"role": User.Role.LAB_MANAGER})
    for item in SupplyItem.objects.all():
        StockLot.objects.create(
            item=item, lot_number="STOCK", quantity=quantity, received_by=manager,
            expiry_date=timezone.localdate() + timedelta(days=60),
        )


def bmp_lines(order_id, glucose="92", sodium="140", potassium="4.1"):
    return (
        f"{order_id}|Test^GLU^Glucose|{glucose}|202610211340\n"
        f"{order_id}|Test^NA^Sodium|{sodium}|202610211340\n"
        f"{order_id}|Test^K^Potassium|{potassium}|202610211341\n"
    )


def cbc_lines(order_id):
    return (
        f"{order_id}|Test^WBC^White blood cells|7.2|202610211400\n"
        f"{order_id}|Test^HGB^Hemoglobin|14.1|202610211400\n"
        f"{order_id}|Test^PLT^Platelets|250|202610211400\n"
    )


def lipid_lines(order_id):
    return (
        f"{order_id}|Test^CHOL^Total cholesterol|185|202610211420\n"
        f"{order_id}|Test^HDL^HDL cholesterol|55|202610211420\n"
        f"{order_id}|Test^LDL^LDL cholesterol|110|202610211420\n"
        f"{order_id}|Test^TRIG^Triglycerides|130|202610211420\n"
    )


class PanelResultModelTests(TestCase):
    """SXFT-55: one result model per panel, each with its own values and normal ranges."""

    def test_each_panel_has_its_own_values(self):
        self.assertEqual([a.field for a in BMPResult.ANALYTES], ["glucose", "sodium", "potassium"])
        self.assertEqual([a.field for a in CBCResult.ANALYTES], ["wbc", "hemoglobin", "platelets"])
        self.assertEqual(
            [a.field for a in LipidResult.ANALYTES],
            ["total_cholesterol", "hdl", "ldl", "triglycerides"],
        )

    def test_flags_values_outside_the_normal_range(self):
        sodium = BMPResult.analyte_for("NA")
        self.assertEqual(sodium.flag(Decimal("130")), "L")
        self.assertEqual(sodium.flag(Decimal("140")), "")
        self.assertEqual(sodium.flag(Decimal("150")), "H")

    def test_one_sided_ranges(self):
        hdl = LipidResult.analyte_for("HDL")
        ldl = LipidResult.analyte_for("LDL")
        self.assertEqual(hdl.flag(Decimal("90")), "")
        self.assertEqual(hdl.flag(Decimal("35")), "L")
        self.assertEqual(ldl.flag(Decimal("99")), "")
        self.assertEqual(ldl.flag(Decimal("100")), "H")

    def test_rows_pair_each_value_with_its_flag(self):
        order = make_order(["BMP"])
        tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN)
        result = BMPResult.objects.create(
            order=order, performed_by=tech, measured_at=order.created_at,
            glucose=Decimal("150"), sodium=Decimal("140"), potassium=Decimal("4.0"),
        )
        self.assertEqual([flag for _, _, flag in result.rows()], ["H", "", ""])
        self.assertEqual(result.patient, order.patient)


class SampleModelTests(TestCase):
    """SXFT-19 B1: one sample (tube) per order, barcoded with the order's ID."""

    def test_barcode_is_set_to_the_order_id(self):
        order = make_order()
        sample = Sample.objects.create(order=order, sample_type=Sample.SampleType.BLOOD)
        self.assertEqual(sample.barcode, str(order.pk))
        self.assertEqual(str(sample), f"Sample {order.pk} - {order.patient}")

    def test_barcodes_are_unique(self):
        first = Sample.objects.create(order=make_order(), sample_type=Sample.SampleType.BLOOD)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Sample.objects.create(
                order=make_order(), sample_type=Sample.SampleType.URINE, barcode=first.barcode
            )

    def test_only_one_sample_per_order(self):
        order = make_order()
        Sample.objects.create(order=order, sample_type=Sample.SampleType.BLOOD)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Sample.objects.create(order=order, sample_type=Sample.SampleType.URINE, barcode="other")

    def test_is_collected_once_collected_at_is_set(self):
        sample = Sample.objects.create(order=make_order(), sample_type=Sample.SampleType.BLOOD)
        self.assertFalse(sample.is_collected)
        sample.collected_at = timezone.now()
        sample.save()
        sample.refresh_from_db()
        self.assertTrue(sample.is_collected)


class BarcodeSvgTests(SimpleTestCase):
    """SXFT-19 B2: Code 128 barcode rendered as inline SVG."""

    def test_returns_inline_svg(self):
        svg = barcode_svg("1234")
        self.assertIn("<svg", svg)
        self.assertFalse(svg.startswith("<?xml"))


class SampleLabelViewTests(TestCase):
    """SXFT-19 B2: printable label page, specimen collectors only (spec 6.3.4)."""

    def setUp(self):
        self.order = make_order()
        self.sample = Sample.objects.create(order=self.order, sample_type=Sample.SampleType.BLOOD)
        self.url = reverse("sample_label", args=[self.sample.pk])

    def login_as(self, role):
        user = User.objects.create_user(
            username=role, password="s3cret-pass", role=role, must_change_password=False
        )
        self.client.force_login(user)

    def test_specimen_collector_sees_label(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<svg")
        self.assertContains(response, self.sample.barcode)
        self.assertContains(response, self.order.patient.last_name)
        self.assertContains(response, self.order.patient.first_name)
        self.assertContains(response, "Not collected yet")

    def test_technician_is_forbidden(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_anonymous_user_is_sent_to_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_unknown_sample_returns_404(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.client.get(reverse("sample_label", args=[self.sample.pk + 999]))
        self.assertEqual(response.status_code, 404)


class SamplePrintOnceTests(TestCase):
    """SXFT-19 B3: a collector prints a label once; only the lab manager can reprint, with a reason."""

    def setUp(self):
        self.order = make_order()
        self.sample = Sample.objects.create(order=self.order, sample_type=Sample.SampleType.BLOOD)
        self.label_url = reverse("sample_label", args=[self.sample.pk])
        self.print_url = reverse("sample_print", args=[self.sample.pk])
        self.reprint_url = reverse("sample_reprint", args=[self.sample.pk])
        self.collector = self.make_user(User.Role.SPECIMEN_COLLECTOR)
        self.manager = self.make_user(User.Role.LAB_MANAGER)

    def make_user(self, role):
        return User.objects.create_user(
            username=role, password="s3cret-pass", role=role, must_change_password=False
        )

    def print_as_collector(self):
        self.client.force_login(self.collector)
        return self.client.post(self.print_url)

    def test_first_print_marks_sample_and_logs_it(self):
        response = self.print_as_collector()
        self.assertRedirects(response, f"{self.label_url}?print=1")
        self.sample.refresh_from_db()
        self.assertIsNotNone(self.sample.printed_at)
        self.assertEqual(self.sample.printed_by, self.collector)
        self.assertTrue(self.sample.is_printed)
        log = ActivityLog.objects.get(action="label_printed")
        self.assertEqual(log.user, self.collector)
        self.assertEqual(log.patient, self.order.patient)
        self.assertEqual(log.details, f"barcode {self.sample.barcode}")

    def test_second_print_changes_nothing(self):
        self.print_as_collector()
        self.sample.refresh_from_db()
        first_printed_at = self.sample.printed_at
        response = self.client.post(self.print_url)
        self.assertRedirects(response, self.label_url, fetch_redirect_response=False)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.printed_at, first_printed_at)
        self.assertEqual(ActivityLog.objects.filter(action="label_printed").count(), 1)

    def test_label_shows_once_right_after_printing_then_is_hidden(self):
        response = self.client.get(self.print_as_collector()["Location"])
        self.assertContains(response, "<svg")
        self.assertContains(response, "window.print()")
        # Reloading, even with ?print=1, no longer shows the label.
        response = self.client.get(f"{self.label_url}?print=1")
        self.assertNotContains(response, "<svg")
        self.assertNotContains(response, "window.print()")
        self.assertContains(response, "Label already printed on")
        self.assertContains(response, "Ask the lab manager to reprint.")

    def test_collector_label_page_hides_barcode_after_printing(self):
        self.print_as_collector()
        response = self.client.get(self.label_url)
        self.assertNotContains(response, "<svg")
        self.assertNotContains(response, 'class="barcode-value"')
        self.assertContains(response, "Label already printed on")
        self.assertNotContains(response, self.print_url)

    def test_manager_can_reprint_with_a_reason(self):
        self.print_as_collector()
        self.sample.refresh_from_db()
        original = (self.sample.printed_at, self.sample.printed_by)
        self.client.force_login(self.manager)
        response = self.client.post(self.reprint_url, {"reason": "label smudged"})
        self.assertRedirects(response, f"{self.label_url}?print=1", fetch_redirect_response=False)
        log = ActivityLog.objects.get(action="label_reprinted")
        self.assertEqual(log.user, self.manager)
        self.assertEqual(log.details, f"barcode {self.sample.barcode}, reason: label smudged")
        self.sample.refresh_from_db()
        self.assertEqual((self.sample.printed_at, self.sample.printed_by), original)
        # The manager's label page prints automatically and offers another reprint.
        response = self.client.get(response["Location"])
        self.assertContains(response, "<svg")
        self.assertContains(response, "window.print()")
        self.assertContains(response, "Reason for reprint")

    def test_reprint_needs_a_real_reason(self):
        self.print_as_collector()
        self.client.force_login(self.manager)
        for reason in ("", "    ", "oops"):
            with self.subTest(reason=reason):
                response = self.client.post(self.reprint_url, {"reason": reason})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "is-invalid")
                self.assertNotContains(response, "window.print()")
        self.assertFalse(ActivityLog.objects.filter(action="label_reprinted").exists())

    def test_reprint_before_first_print_is_refused(self):
        self.client.force_login(self.manager)
        response = self.client.post(self.reprint_url, {"reason": "label smudged"})
        self.assertRedirects(response, self.label_url, fetch_redirect_response=False)
        self.assertFalse(ActivityLog.objects.filter(action="label_reprinted").exists())

    def test_manager_sees_label_but_no_print_button_before_first_print(self):
        self.client.force_login(self.manager)
        response = self.client.get(self.label_url)
        self.assertContains(response, "<svg")
        self.assertContains(response, "Waiting for the specimen collector to print")
        self.assertNotContains(response, self.print_url)

    def test_collector_cannot_reprint(self):
        self.print_as_collector()
        response = self.client.post(self.reprint_url, {"reason": "label smudged"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ActivityLog.objects.filter(action="label_reprinted").exists())

    def test_technician_is_forbidden_everywhere(self):
        self.client.force_login(self.make_user(User.Role.TECHNICIAN))
        self.assertEqual(self.client.get(self.label_url).status_code, 403)
        for url in (self.print_url, self.reprint_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, {"reason": "label smudged"}).status_code, 403)
        self.sample.refresh_from_db()
        self.assertFalse(self.sample.is_printed)

    def test_print_and_reprint_are_post_only(self):
        self.client.force_login(self.collector)
        self.assertEqual(self.client.get(self.print_url).status_code, 405)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(self.reprint_url).status_code, 405)
        self.sample.refresh_from_db()
        self.assertFalse(self.sample.is_printed)


class ParseLineTests(TestCase):
    def test_reads_a_valid_line(self):
        line = parse_line("12|Test^GLU^Glucose|92.5|202610211340", 1)
        self.assertEqual((line.barcode, line.test_id, line.value), ("12", "GLU", Decimal("92.5")))
        self.assertEqual(line.measured_at.strftime("%Y-%m-%d %H:%M"), "2026-10-21 13:40")

    def test_rejects_malformed_lines(self):
        bad = [
            "12|Test^GLU^Glucose|92",  # missing field
            "12|GLU|92|202610211340",  # no Test^ID^description
            "12|Test^GLU^Glucose|high|202610211340",  # not a number
            "12|Test^GLU^Glucose|92|2026-10-21",  # bad date
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ParseError):
                parse_line(text, 1)


class ImportResultsTests(TestCase):
    """SXFT-57: each result is matched to its order and patient; anything unmatched is rejected."""

    def setUp(self):
        self.tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN)

    def test_saves_all_three_panels_to_their_order_and_patient(self):
        order = make_collected_order(["BMP", "CBC", "LIPID"])
        report = import_results(bmp_lines(order.pk) + cbc_lines(order.pk) + lipid_lines(order.pk), self.tech)
        self.assertEqual(report.rejected, [])
        self.assertEqual(len(report.saved), 3)
        bmp = BMPResult.objects.get(order=order)
        self.assertEqual(bmp.potassium, Decimal("4.1"))
        self.assertEqual(bmp.performed_by, self.tech)
        self.assertEqual(bmp.measured_at.strftime("%H:%M"), "13:41")  # latest line on the panel
        self.assertEqual(CBCResult.objects.get(order=order).patient, order.patient)
        self.assertEqual(LipidResult.objects.get(order=order).ldl, Decimal("110"))

    def test_rejects_unknown_order(self):
        report = import_results(bmp_lines(9999), self.tech)
        self.assertEqual(report.rejected, [("Order 9999, BMP", "no order with this ID")])
        self.assertFalse(BMPResult.objects.exists())

    def test_rejects_panel_the_order_did_not_request(self):
        order = make_collected_order(["BMP"])
        report = import_results(cbc_lines(order.pk), self.tech)
        self.assertEqual(report.rejected, [(f"Order {order.pk}, CBC", "the order did not request a CBC")])

    def test_rejects_removed_patient(self):
        order = make_collected_order(["BMP"])
        order.patient.deactivate()
        report = import_results(bmp_lines(order.pk), self.tech)
        self.assertIn("removed", report.rejected[0][1])
        self.assertFalse(BMPResult.objects.exists())

    def test_rejects_incomplete_panel(self):
        order = make_collected_order(["BMP"])
        text = "\n".join(bmp_lines(order.pk).splitlines()[:2])
        report = import_results(text, self.tech)
        self.assertEqual(report.rejected, [(f"Order {order.pk}, BMP", "missing K")])

    def test_rejects_second_result_for_the_same_panel(self):
        order = make_collected_order(["BMP"])
        import_results(bmp_lines(order.pk), self.tech)
        report = import_results(bmp_lines(order.pk, glucose="200"), self.tech)
        self.assertIn("already has a result", report.rejected[0][1])
        self.assertEqual(BMPResult.objects.get(order=order).glucose, Decimal("92"))

    def test_rejects_unknown_test_id_and_bad_lines_but_keeps_the_rest(self):
        order = make_collected_order(["BMP"])
        text = bmp_lines(order.pk) + f"{order.pk}|Test^XYZ^Mystery|1|202610211340\nnot a result line\n"
        report = import_results(text, self.tech)
        self.assertEqual(len(report.saved), 1)
        self.assertEqual(
            report.rejected,
            [("Line 4", "unknown Test ID 'XYZ'"), ("Line 5", "expected 4 fields separated by |")],
        )


class ResultUploadViewTests(TestCase):
    """SXFT-58: technicians upload a result file and see what was saved and rejected."""

    def login_as(self, role):
        user = User.objects.create_user(username=role, role=role, must_change_password=False)
        self.client.force_login(user)
        return user

    def upload(self, text, name="results.txt"):
        return self.client.post(
            reverse("result_upload"), {"file": SimpleUploadedFile(name, text.encode())}
        )

    def test_technician_uploads_file_and_sees_saved_and_rejected(self):
        tech = self.login_as(User.Role.TECHNICIAN)
        order = make_collected_order(["BMP"])
        response = self.upload(bmp_lines(order.pk, glucose="150") + bmp_lines(9999))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(BMPResult.objects.get(order=order).performed_by, tech)
        self.assertContains(response, "Saved (1)")
        self.assertContains(response, "High")
        self.assertContains(response, "Order 9999, BMP")

    def test_upload_logs_summary_each_saved_panel_and_each_rejection(self):
        tech = self.login_as(User.Role.TECHNICIAN)
        bmp_order, cbc_order = make_collected_order(["BMP"]), make_collected_order(["CBC"])
        # Two complete panels (one per order) and one line that can't be read.
        self.upload(bmp_lines(bmp_order.pk) + cbc_lines(cbc_order.pk) + "not a result line\n", name="day1.txt")

        self.assertEqual(ActivityLog.objects.filter(user=tech).exclude(action="logged_in").count(), 4)
        summary = ActivityLog.objects.get(action="results_imported")
        self.assertIsNone(summary.patient)
        self.assertEqual(summary.details, "day1.txt: 2 saved, 1 rejected")

        saved = ActivityLog.objects.filter(action="result_saved")
        self.assertEqual({entry.patient for entry in saved}, {bmp_order.patient, cbc_order.patient})
        self.assertEqual(
            saved.get(patient=bmp_order.patient).details,
            f"Order #{bmp_order.pk}, BMP: GLU 92 mg/dL, NA 140 mmol/L, K 4.1 mmol/L",
        )

        rejected = ActivityLog.objects.get(action="result_rejected")
        self.assertIsNone(rejected.patient)
        self.assertEqual(rejected.details, "day1.txt, Line 7: expected 4 fields separated by |")

    def test_rejects_non_txt_file(self):
        self.login_as(User.Role.TECHNICIAN)
        response = self.upload("anything", name="results.csv")
        self.assertContains(response, "Upload a .txt file.")

    def test_other_roles_are_forbidden(self):
        self.login_as(User.Role.CASHIER)
        self.assertEqual(self.client.get(reverse("result_upload")).status_code, 403)

    def test_navbar_shows_upload_link_only_to_technicians(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assertContains(self.client.get(reverse("patient_list")), "Upload results")
        self.client.logout()
        self.login_as(User.Role.CASHIER)
        self.assertNotContains(self.client.get(reverse("patient_list")), "Upload results")
class ParseLineEdgeCaseTests(SimpleTestCase):
    """C6: the parser reads tidy-but-sloppy lines and rejects anything a machine shouldn't send."""

    def test_extra_spaces_and_lowercase_test_id_are_accepted(self):
        line = parse_line(" 12 | Test^glu^Glucose | 92 | 202610211340 ", 1)
        self.assertEqual((line.barcode, line.test_id, line.value), ("12", "GLU", Decimal("92")))

    def test_rejects_each_kind_of_bad_line_with_a_clear_reason(self):
        bad = {
            "|Test^GLU^Glucose|92|202610211340": "order ID is missing",
            "12|Test^GLU^Glucose|92|202610211340|extra": "expected 4 fields",
            "12|Test^GLU|92|202610211340": "Test^<Test ID>^<description>",
            "12|Result^GLU^Glucose|92|202610211340": "Test^<Test ID>^<description>",
            "12|Test^GLU^Glucose|NaN|202610211340": "is not a number",
            "12|Test^GLU^Glucose|Infinity|202610211340": "is not a number",
            "12|Test^GLU^Glucose|-4|202610211340": "is negative",
            "12|Test^GLU^Glucose|92|202613011340": "is not YYYYMMDDHHMM",  # month 13
        }
        for text, reason in bad.items():
            with self.subTest(text=text):
                with self.assertRaises(ParseError) as caught:
                    parse_line(text, 1)
                self.assertIn(reason, str(caught.exception))


class ImportEdgeCaseTests(TestCase):
    """C6: whole-file cases: empty files, blank lines, duplicates, and results landing on the right order."""

    def setUp(self):
        self.tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN)

    def test_empty_file_saves_and_rejects_nothing(self):
        report = import_results("", self.tech)
        self.assertEqual((report.saved, report.rejected), ([], []))

    def test_blank_lines_are_skipped_but_line_numbers_stay_right(self):
        order = make_collected_order(["BMP"])
        report = import_results("\n" + bmp_lines(order.pk) + "\nnot a result line", self.tech)
        self.assertEqual(len(report.saved), 1)
        self.assertEqual(report.rejected, [("Line 6", "expected 4 fields separated by |")])

    def test_rejects_a_value_sent_twice_on_one_panel(self):
        order = make_collected_order(["BMP"])
        text = bmp_lines(order.pk) + f"{order.pk}|Test^GLU^Glucose|95|202610211342\n"
        report = import_results(text, self.tech)
        self.assertEqual(report.rejected, [(f"Order {order.pk}, BMP", "GLU appears more than once")])
        self.assertFalse(BMPResult.objects.exists())

    def test_rejects_order_id_that_is_not_a_number(self):
        report = import_results(bmp_lines("abc"), self.tech)
        self.assertEqual(report.rejected, [("Order abc, BMP", "no order with this ID")])

    def test_rejects_value_too_large_for_the_database(self):
        order = make_collected_order(["BMP"])
        report = import_results(bmp_lines(order.pk, glucose="12345678"), self.tech)
        self.assertEqual(len(report.rejected), 1)
        self.assertIn("glucose", report.rejected[0][1])
        self.assertFalse(BMPResult.objects.exists())

    def test_a_bad_panel_does_not_block_another_panel_on_the_same_order(self):
        order = make_collected_order(["BMP", "CBC"])
        incomplete_cbc = "\n".join(cbc_lines(order.pk).splitlines()[:2])
        report = import_results(bmp_lines(order.pk) + incomplete_cbc, self.tech)
        self.assertEqual(len(report.saved), 1)
        self.assertEqual(report.rejected, [(f"Order {order.pk}, CBC", "missing PLT")])
        self.assertTrue(BMPResult.objects.filter(order=order).exists())

    def test_each_order_gets_its_own_values_and_patient(self):
        first = make_collected_order(["BMP"])
        second_patient = make_patient(first_name="John")
        second_patient.save()
        second = make_collected_order(["BMP"], patient=second_patient)
        import_results(bmp_lines(first.pk, glucose="80") + bmp_lines(second.pk, glucose="130"), self.tech)
        self.assertEqual(BMPResult.objects.get(order=first).glucose, Decimal("80"))
        self.assertEqual(BMPResult.objects.get(order=second).glucose, Decimal("130"))
        self.assertEqual(BMPResult.objects.get(order=second).patient, second_patient)


class ImportRequiresCollectedSampleTests(TestCase):
    """SXFT-100 (F3): results are only imported for an order whose sample has been collected."""

    def setUp(self):
        self.tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN, must_change_password=False)

    def upload(self, text, name="results.txt"):
        self.client.force_login(self.tech)
        return self.client.post(reverse("result_upload"), {"file": SimpleUploadedFile(name, text.encode())})

    def test_order_with_collected_sample_is_saved(self):
        order = make_collected_order(["BMP"])
        report = import_results(bmp_lines(order.pk), self.tech)
        self.assertEqual(report.rejected, [])
        self.assertEqual(len(report.saved), 1)
        self.assertTrue(BMPResult.objects.filter(order=order).exists())

    def test_order_with_no_sample_is_rejected_and_logged(self):
        order = make_order(["BMP"])
        response = self.upload(bmp_lines(order.pk), name="day1.txt")
        reason = f"Sample not collected for order {order.pk}"
        self.assertEqual(response.context["report"].rejected, [(f"Order {order.pk}, BMP", reason)])
        self.assertContains(response, reason)
        self.assertFalse(BMPResult.objects.exists())
        rejected = ActivityLog.objects.get(action="result_rejected")
        self.assertEqual(rejected.patient, order.patient)
        self.assertEqual(rejected.details, f"day1.txt, Order {order.pk}, BMP: {reason}")

    def test_sample_not_yet_collected_is_rejected_the_same_way(self):
        order = make_order(["BMP"])
        Sample.objects.create(order=order, sample_type=Sample.SampleType.BLOOD)  # label made, not drawn
        report = import_results(bmp_lines(order.pk), self.tech)
        self.assertEqual(
            report.rejected, [(f"Order {order.pk}, BMP", f"Sample not collected for order {order.pk}")]
        )
        self.assertEqual(report.rejected_patients, {f"Order {order.pk}, BMP": order.patient})
        self.assertFalse(BMPResult.objects.exists())

    def test_mixed_file_saves_the_collected_order_and_rejects_the_other(self):
        collected, uncollected = make_collected_order(["BMP"]), make_order(["BMP"])
        response = self.upload(bmp_lines(collected.pk) + bmp_lines(uncollected.pk), name="mixed.txt")
        report = response.context["report"]
        self.assertEqual([r.order for r in report.saved], [collected])
        self.assertEqual(
            report.rejected,
            [(f"Order {uncollected.pk}, BMP", f"Sample not collected for order {uncollected.pk}")],
        )
        self.assertContains(response, "Saved (1)")
        self.assertContains(response, "Rejected (1)")
        self.assertTrue(BMPResult.objects.filter(order=collected).exists())
        self.assertFalse(BMPResult.objects.filter(order=uncollected).exists())
        summary = ActivityLog.objects.get(action="results_imported")
        self.assertEqual(summary.details, "mixed.txt: 1 saved, 1 rejected")
        self.assertEqual(ActivityLog.objects.get(action="result_rejected").patient, uncollected.patient)


SAMPLE_DIR = Path(settings.BASE_DIR) / "sample_data"


class SampleDataTests(TestCase):
    """C6: each file in sample_data/ imports the way it should through the real importer.

    The files use the order IDs that `seed` makes on a fresh database (1 to 30), where order N asks
    for BMP, BMP + CBC, or all three panels in turn. The test builds orders the same way and
    points the files at them, since test database IDs don't start at 1.
    """

    def setUp(self):
        self.tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN)
        patient = make_patient()
        patient.save()
        panels = ["BMP", "CBC", "LIPID"]
        self.orders = {str(n): make_collected_order(panels[: (n - 1) % 3 + 1], patient) for n in range(1, 11)}

    def load(self, name):
        """The sample file with each seed order ID swapped for the matching test order's ID."""
        lines = []
        for line in (SAMPLE_DIR / name).read_text(encoding="utf-8").splitlines():
            order_id, rest = line.split("|", 1)
            order = self.orders.get(order_id)
            lines.append(f"{order.pk if order else order_id}|{rest}")
        return "\n".join(lines)

    def test_valid_file_for_each_panel_saves_every_result(self):
        expected = {"chemistry_bmp.txt": 6, "hematology_cbc.txt": 4, "chemistry_lipid.txt": 3}
        for name, count in expected.items():
            with self.subTest(file=name):
                report = import_results(self.load(name), self.tech)
                self.assertEqual(report.rejected, [])
                self.assertEqual(len(report.saved), count)

    def test_some_sample_values_are_flagged_high_or_low(self):
        import_results(self.load("chemistry_bmp.txt"), self.tech)
        order_2 = BMPResult.objects.get(order=self.orders["2"])
        order_6 = BMPResult.objects.get(order=self.orders["6"])
        self.assertEqual(BMPResult.analyte_for("GLU").flag(order_2.glucose), "H")
        self.assertEqual(BMPResult.analyte_for("K").flag(order_6.potassium), "L")

    def test_broken_format_file_keeps_the_good_panel_and_rejects_the_rest(self):
        report = import_results(self.load("broken_format.txt"), self.tech)
        self.assertEqual(len(report.saved), 1)
        self.assertEqual(report.saved[0].order, self.orders["7"])
        reasons = [reason for _, reason in report.rejected]
        self.assertEqual(len(reasons), 5)
        for expected in (
            "is not a number", "expected 4 fields", "is not YYYYMMDDHHMM",
            "unknown Test ID 'XYZ'", "missing PLT",
        ):
            self.assertTrue(any(expected in reason for reason in reasons), expected)

    def test_missing_order_file_saves_nothing(self):
        report = import_results(self.load("missing_order.txt"), self.tech)
        self.assertEqual(report.saved, [])
        self.assertEqual(report.rejected, [("Order 999, BMP", "no order with this ID")])

class PatientDetailViewTests(TestCase):
    """SXFT-21 D3: a patient's details with their full order and result history."""

    def setUp(self):
        self.patient = make_patient(first_name="James", last_name="Anderson")
        self.patient.save()

    def login_as(self, role):
        user = User.objects.create_user(username=role, role=role, must_change_password=False)
        self.client.force_login(user)
        return user

    def get_page(self, pk=None):
        return self.client.get(reverse("patient_detail", args=[pk or self.patient.pk]))

    def add_bmp_result(self, order, glucose="150"):
        return BMPResult.objects.create(
            order=order, performed_by=order.entered_by, measured_at=timezone.now(),
            glucose=Decimal(glucose), sodium=Decimal("140"), potassium=Decimal("4.1"),
        )

    def test_staff_sees_the_patient(self):
        self.login_as(User.Role.CASHIER)
        response = self.get_page()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Anderson, James")

    def test_logged_out_user_is_sent_to_login(self):
        response = self.get_page()
        self.assertRedirects(response, f"{reverse('login')}?next=/patients/{self.patient.pk}/",
                             fetch_redirect_response=False)

    def test_patient_role_is_forbidden(self):
        self.login_as(User.Role.PATIENT)
        self.assertEqual(self.get_page().status_code, 403)

    def test_order_and_its_results_are_shown(self):
        self.login_as(User.Role.TECHNICIAN)
        with_result = make_order(["BMP"], patient=self.patient)
        self.add_bmp_result(with_result)
        without_result = make_order(["CBC"], patient=self.patient)

        response = self.get_page()
        self.assertContains(response, f"Order #{with_result.pk}")
        self.assertContains(response, "Glucose")
        self.assertContains(response, "150.00")
        self.assertContains(response, "70–99")
        self.assertContains(response, "mg/dL")
        self.assertContains(response, "High")
        self.assertContains(response, f"Order #{without_result.pk}")
        self.assertContains(response, "No results yet", count=1)
        # Newest order first.
        self.assertEqual([o.pk for o in response.context["orders"]], [without_result.pk, with_result.pk])

    def test_patient_without_orders_shows_empty_message(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assertContains(self.get_page(), "No orders yet")

    def test_unknown_patient_is_404(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assertEqual(self.get_page(pk=9999).status_code, 404)

    def test_removed_patient_still_shows_with_inactive_badge(self):
        self.login_as(User.Role.TECHNICIAN)
        self.patient.deactivate()
        self.assertContains(self.get_page(), "Inactive")

    def test_query_count_does_not_grow_with_orders(self):
        self.login_as(User.Role.TECHNICIAN)
        self.add_bmp_result(make_order(["BMP"], patient=self.patient))
        with CaptureQueriesContext(connection) as one_order:
            self.get_page()
        for _ in range(3):
            self.add_bmp_result(make_order(["BMP", "CBC"], patient=self.patient))
        with CaptureQueriesContext(connection) as four_orders:
            self.get_page()
        self.assertEqual(len(one_order), len(four_orders))

    def test_activity_log_shows_this_patients_entries_newest_first(self):
        tech = self.login_as(User.Role.TECHNICIAN)
        tech.first_name, tech.last_name = "Aisha", "Patel"
        tech.save()
        older = ActivityLog.objects.create(user=tech, patient=self.patient, action="order_created", details="Order #1")
        ActivityLog.objects.filter(pk=older.pk).update(timestamp=timezone.now() - timedelta(hours=1))
        ActivityLog.objects.create(user=tech, patient=self.patient, action="result_saved", details="Order #1, BMP")

        response = self.get_page()
        self.assertEqual([e.action for e in response.context["activity"]], ["result_saved", "order_created"])
        self.assertContains(response, "Aisha Patel")
        self.assertContains(response, "Order created")
        self.assertContains(response, "Result saved")
        self.assertNotContains(response, "No activity yet")

    def test_activity_log_hides_other_patients_entries(self):
        self.login_as(User.Role.TECHNICIAN)
        other = make_patient(first_name="Maria", last_name="Lopez")
        other.save()
        ActivityLog.objects.create(patient=other, action="order_created", details="someone else's order")
        response = self.get_page()
        self.assertNotContains(response, "someone else&#x27;s order")
        self.assertContains(response, "No activity yet")

    def test_activity_entry_without_user_shows_system(self):
        self.login_as(User.Role.TECHNICIAN)
        ActivityLog.objects.create(patient=self.patient, action="order_created")
        self.assertContains(self.get_page(), "<td>System</td>", html=True)

    def test_patient_without_activity_shows_empty_message(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assertContains(self.get_page(), "No activity yet")

    def test_activity_log_shows_only_the_50_most_recent(self):
        self.login_as(User.Role.TECHNICIAN)
        ActivityLog.objects.bulk_create(
            ActivityLog(patient=self.patient, action="order_created", details=f"entry {n}") for n in range(55)
        )
        entries = list(self.get_page().context["activity"])
        self.assertEqual(len(entries), 50)
        self.assertEqual(entries[0].details, "entry 54")

    def test_patient_list_links_to_detail(self):
        self.login_as(User.Role.TECHNICIAN)
        response = self.client.get(reverse("patient_list"))
        self.assertContains(response, f'href="{reverse("patient_detail", args=[self.patient.pk])}"')


class PatientHistoryEndToEndTests(TestCase):
    """SXFT-21 D5: the demo flow, all through the real views: patient -> order -> result upload -> patient page."""

    @classmethod
    def setUpTestData(cls):
        # Technicians are the only role that can upload results, and they can also add patients and orders.
        cls.tech = User.objects.create_user(
            username="tech", first_name="Aisha", last_name="Patel",
            role=User.Role.TECHNICIAN, must_change_password=False,
        )

    def sample_bmp_file_for(self, order):
        """Order 1's lines from sample_data/chemistry_bmp.txt, pointed at `order`."""
        lines = (SAMPLE_DIR / "chemistry_bmp.txt").read_text(encoding="utf-8").splitlines()
        return "\n".join(f"{order.pk}|{line.split('|', 1)[1]}" for line in lines if line.startswith("1|"))

    def test_order_upload_and_patient_page_flow(self):
        self.client.force_login(self.tech)

        self.client.post(reverse("patient_create"), PATIENT_FORM_DATA)
        patient = Patient.objects.get()

        bmp = TestType.objects.get(code="BMP")
        self.client.post(reverse("order_create"), {
            "patient": patient.pk,
            "source": TestOrder.Source.WALK_IN,
            "tests": [bmp.pk],
            "physician_name": "Dr. Ana Patel",
            "physician_license_id": "AZ-12345",
            "insurance_provider": patient.insurance_provider,
            "insurance_policy_number": patient.insurance_policy_number,
        })
        order = TestOrder.objects.get(patient=patient)
        collect_sample(order)  # SXFT-100: results import only for a collected sample.

        upload = SimpleUploadedFile("chemistry_bmp.txt", self.sample_bmp_file_for(order).encode())
        self.client.post(reverse("result_upload"), {"file": upload})

        response = self.client.get(reverse("patient_detail", args=[patient.pk]))
        self.assertContains(response, "Doe, Jane")
        # Order history: the order and the uploaded glucose value with its units.
        self.assertContains(response, f"Order #{order.pk}")
        self.assertContains(response, "Glucose")
        self.assertContains(response, "88.00")
        self.assertContains(response, "mg/dL")
        self.assertNotContains(response, "No results yet")
        # Activity log: this patient's order and saved result, both by the technician.
        self.assertEqual(
            [(e.action, e.user) for e in response.context["activity"]],
            [("result_saved", self.tech), ("order_created", self.tech)],
        )
        self.assertContains(response, "Order created")
        self.assertContains(response, "Result saved")
        self.assertContains(response, "Aisha Patel")
        # The file summary has no patient (a file can cover several), so it isn't on this page.
        self.assertNotContains(response, "Results imported")


class CollectorDashboardTests(TestCase):
    """SXFT-19 B4: collectors see orders waiting for a specimen and collect them."""

    def setUp(self):
        self.order = make_order(["BMP", "CBC"])
        self.url = reverse("collector_dashboard")
        self.collect_url = reverse("collect_sample", args=[self.order.pk])
        # Plenty of every supply, so collection isn't blocked (SXFT-99 is tested in CollectionBlockingTests).
        stock_everything()

    def login_as(self, role):
        user = User.objects.create_user(
            username=role, password="s3cret-pass", role=role, must_change_password=False
        )
        self.client.force_login(user)
        return user

    def collect(self, sample_type=Sample.SampleType.URINE):
        return self.client.post(self.collect_url, {"sample_type": sample_type})

    def test_collector_sees_waiting_order(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["waiting"]), [self.order])
        self.assertContains(response, f"#{self.order.pk}")
        self.assertContains(response, str(self.order.patient))
        self.assertContains(response, "BMP, CBC")
        self.assertContains(response, self.collect_url)
        self.assertContains(response, "Nothing collected today.")

    def test_oldest_order_first(self):
        newer = make_order()
        TestOrder.objects.filter(pk=self.order.pk).update(created_at=timezone.now() - timedelta(days=1))
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.assertEqual(list(self.client.get(self.url).context["waiting"]), [self.order, newer])

    def test_technician_is_forbidden(self):
        self.login_as(User.Role.TECHNICIAN)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.collect().status_code, 403)
        self.assertFalse(Sample.objects.exists())

    def test_lab_manager_can_view_but_not_collect(self):
        self.login_as(User.Role.LAB_MANAGER)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"#{self.order.pk}")
        self.assertNotContains(response, self.collect_url)
        self.assertNotContains(response, ">Collect</button>")
        self.assertEqual(self.collect().status_code, 403)
        self.assertFalse(Sample.objects.exists())

    def test_collect_creates_sample_logs_and_goes_to_label(self):
        collector = self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.collect(Sample.SampleType.URINE)
        sample = Sample.objects.get(order=self.order)
        self.assertRedirects(response, reverse("sample_label", args=[sample.pk]))
        self.assertEqual(sample.collected_by, collector)
        self.assertIsNotNone(sample.collected_at)
        self.assertEqual(sample.sample_type, Sample.SampleType.URINE)
        log = ActivityLog.objects.get(action="sample_collected")
        self.assertEqual(log.user, collector)
        self.assertEqual(log.patient, self.order.patient)
        self.assertEqual(log.details, f"order {self.order.pk}, barcode {sample.barcode}, Urine")

    def test_collect_uses_existing_uncollected_sample(self):
        sample = Sample.objects.create(order=self.order, sample_type=Sample.SampleType.BLOOD)
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.assertRedirects(self.collect(Sample.SampleType.TISSUE), reverse("sample_label", args=[sample.pk]))
        sample.refresh_from_db()
        self.assertTrue(sample.is_collected)
        self.assertEqual(sample.sample_type, Sample.SampleType.TISSUE)
        self.assertEqual(Sample.objects.count(), 1)

    def test_collecting_twice_changes_nothing(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.collect(Sample.SampleType.URINE)
        first = Sample.objects.get(order=self.order)
        response = self.collect(Sample.SampleType.BLOOD)
        self.assertRedirects(response, self.url)
        second = Sample.objects.get(order=self.order)
        self.assertEqual(second.collected_at, first.collected_at)
        self.assertEqual(second.sample_type, Sample.SampleType.URINE)
        self.assertEqual(ActivityLog.objects.filter(action="sample_collected").count(), 1)

    def test_collected_order_moves_to_collected_today(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.collect()
        sample = Sample.objects.get(order=self.order)
        response = self.client.get(self.url)
        self.assertEqual(list(response.context["waiting"]), [])
        self.assertEqual(list(response.context["collected_today"]), [sample])
        self.assertContains(response, "No orders waiting.")
        self.assertContains(response, "Print label")
        # After the label is printed, the row shows a badge instead.
        Sample.objects.filter(pk=sample.pk).update(printed_at=timezone.now())
        response = self.client.get(self.url)
        self.assertNotContains(response, "Print label")
        self.assertContains(response, ">Printed</a>")

    def test_samples_collected_before_today_are_not_listed(self):
        Sample.objects.create(
            order=self.order, sample_type=Sample.SampleType.BLOOD,
            collected_at=timezone.now() - timedelta(days=2),
        )
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.client.get(self.url)
        self.assertEqual(list(response.context["collected_today"]), [])
        self.assertEqual(list(response.context["waiting"]), [])

    def test_inactive_patients_and_completed_orders_are_not_listed(self):
        completed = make_order()
        TestOrder.objects.filter(pk=completed.pk).update(status=TestOrder.Status.COMPLETED)
        self.order.patient.deactivate()
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.assertEqual(list(self.client.get(self.url).context["waiting"]), [])
        # Posting directly is refused too.
        self.assertRedirects(self.collect(), self.url)
        self.assertFalse(Sample.objects.exists())

    def test_collect_is_post_only_and_needs_a_valid_type(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.assertEqual(self.client.get(self.collect_url).status_code, 405)
        self.assertRedirects(self.collect("plasma"), self.url)
        self.assertFalse(Sample.objects.exists())

    def test_unknown_order_returns_404(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.client.post(reverse("collect_sample", args=[self.order.pk + 999]), {"sample_type": "blood"})
        self.assertEqual(response.status_code, 404)

    def test_query_count_does_not_grow_with_rows(self):
        collector = self.login_as(User.Role.SPECIMEN_COLLECTOR)
        Sample.objects.create(
            order=make_order(), sample_type=Sample.SampleType.BLOOD,
            collected_at=timezone.now(), collected_by=collector,
        )
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.url)
        for _ in range(3):
            make_order(["BMP", "CBC"])
            Sample.objects.create(order=make_order(), sample_type=Sample.SampleType.URINE)
            Sample.objects.create(
                order=make_order(), sample_type=Sample.SampleType.BLOOD,
                collected_at=timezone.now(), collected_by=collector,
            )
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.url)
        self.assertEqual(len(response.context["waiting"]), 7)
        self.assertEqual(len(few), len(many))


class CollectorSupplyStatusTests(TestCase):
    """SXFT-98 F1: each waiting order shows its supply status before Collect (6.3.3). Display only."""

    def setUp(self):
        self.manager = User.objects.create_user(username="manager", role=User.Role.LAB_MANAGER, must_change_password=False)
        self.collector = User.objects.create_user(
            username="collector", role=User.Role.SPECIMEN_COLLECTOR, must_change_password=False
        )
        self.client.force_login(self.collector)
        # A BMP needs 1 tube, 1 cartridge and 2 pipette tips.
        self.needs = {s.item.name: s.quantity for s in TestSupply.objects.filter(test_type__code="BMP").select_related("item")}
        self.url = reverse("collector_dashboard")

    def lot(self, name, quantity, days_left=30, lot_number="LOT-1"):
        need = TestSupply.objects.get(test_type__code="BMP", item__name=name)
        StockLot.objects.create(
            item=need.item, lot_number=lot_number, quantity=quantity, received_by=self.manager,
            expiry_date=timezone.localdate() + timedelta(days=days_left),
        )

    def stock_bmp(self, quantity=10):
        for name in self.needs:
            self.lot(name, quantity)

    def statuses(self, response, order):
        shown = next(o for o in response.context["waiting"] if o.pk == order.pk)
        return {row.item.name: (row.needed, row.available, row.status) for row in shown.supply_rows}, shown.supply_ready

    def test_plentiful_supplies_are_in_stock_and_ready(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        response = self.client.get(self.url)
        rows, ready = self.statuses(response, order)
        self.assertEqual(rows, {name: (need, 10, "In stock") for name, need in self.needs.items()})
        self.assertTrue(ready)
        self.assertContains(response, ">Ready</span>")
        self.assertContains(response, "Pipette tips: need 2, have 10 tips")
        self.assertNotContains(response, "Supply problem")

    def test_enough_but_under_three_times_the_need_is_low_and_still_ready(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=5)  # need 2: 2 <= 5 < 6
        response = self.client.get(self.url)
        rows, ready = self.statuses(response, order)
        self.assertEqual(rows["Pipette tips"], (2, 5, "Low"))
        self.assertTrue(ready)
        self.assertContains(response, '<span class="badge text-bg-warning">Low</span>', html=True)

    def test_exactly_three_times_the_need_is_in_stock(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=6)
        rows, _ = self.statuses(self.client.get(self.url), order)
        self.assertEqual(rows["Pipette tips"], (2, 6, "In stock"))

    def test_too_little_unexpired_stock_is_out_of_stock(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=1)
        # Expired tips don't count, and some usable stock means out of stock rather than expired.
        self.lot("Pipette tips", 50, days_left=-1, lot_number="OLD")
        response = self.client.get(self.url)
        rows, ready = self.statuses(response, order)
        self.assertEqual(rows["Pipette tips"], (2, 1, "Out of stock"))
        self.assertFalse(ready)
        self.assertContains(response, "Supply problem")
        self.assertContains(response, '<span class="badge text-bg-danger">Out of stock</span>', html=True)

    def test_no_lots_at_all_is_out_of_stock(self):
        order = make_order(["BMP"])
        rows, ready = self.statuses(self.client.get(self.url), order)
        self.assertEqual({status for _, _, status in rows.values()}, {"Out of stock"})
        self.assertFalse(ready)

    def test_only_expired_lots_is_expired(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        StockLot.objects.filter(item__name="BMP reagent cartridge").update(
            expiry_date=timezone.localdate() - timedelta(days=1)
        )
        response = self.client.get(self.url)
        rows, ready = self.statuses(response, order)
        self.assertEqual(rows["BMP reagent cartridge"], (1, 0, "Expired"))
        self.assertFalse(ready)
        self.assertContains(response, '<span class="badge text-bg-danger">Expired</span>', html=True)

    def test_a_lot_expiring_today_still_counts(self):
        order = make_order(["BMP"])
        for name in self.needs:
            self.lot(name, 10, days_left=0)
        rows, ready = self.statuses(self.client.get(self.url), order)
        self.assertEqual({status for _, _, status in rows.values()}, {"In stock"})
        self.assertTrue(ready)

    def test_needs_add_up_across_an_orders_tests(self):
        order = make_order(["BMP", "CBC"])
        tips = sum(TestSupply.objects.filter(test_type__code__in=["BMP", "CBC"], item__name="Pipette tips")
                   .values_list("quantity", flat=True))
        rows, _ = self.statuses(self.client.get(self.url), order)
        self.assertEqual(rows["Pipette tips"][0], tips)

    def test_query_count_is_the_same_for_one_and_three_orders(self):
        self.stock_bmp(10)
        make_order(["BMP"])
        with CaptureQueriesContext(connection) as one:
            self.client.get(self.url)
        make_order(["BMP", "CBC"])
        make_order(["LIPID"])
        with CaptureQueriesContext(connection) as three:
            response = self.client.get(self.url)
        self.assertEqual(len(response.context["waiting"]), 3)
        self.assertEqual(len(one), len(three))

    def test_a_supply_problem_shows_blocked_instead_of_collect(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        StockLot.objects.filter(item__name="BMP reagent cartridge").update(
            expiry_date=timezone.localdate() - timedelta(days=1)
        )
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=1)
        response = self.client.get(self.url)
        self.assertContains(response, "Supply problem")
        self.assertContains(response, '<button type="button" class="btn btn-sm btn-secondary" disabled>Blocked</button>', html=True)
        self.assertContains(response, "Expired: BMP reagent cartridge")
        self.assertContains(response, "Out of stock: Pipette tips")
        self.assertNotContains(response, reverse("collect_sample", args=[order.pk]))
        self.assertNotContains(response, ">Collect</button>")

    def test_low_still_shows_collect(self):
        order = make_order(["BMP"])
        self.stock_bmp(10)
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=3)
        response = self.client.get(self.url)
        self.assertContains(response, reverse("collect_sample", args=[order.pk]))
        self.assertNotContains(response, ">Blocked</button>")

    def test_lab_manager_sees_no_blocked_button(self):
        make_order(["BMP"])
        self.client.force_login(self.manager)
        response = self.client.get(self.url)
        self.assertContains(response, "Supply problem")
        self.assertNotContains(response, ">Blocked</button>")

    def test_checking_status_uses_no_stock(self):
        self.stock_bmp(10)
        make_order(["BMP"])
        self.client.get(self.url)
        self.assertEqual(set(StockLot.objects.values_list("quantity", flat=True)), {10})


class CollectionBlockingTests(TestCase):
    """SXFT-99 F2: an Expired or Out of stock supply blocks collection on the server (spec 6.3.7)."""

    def setUp(self):
        self.collector = User.objects.create_user(
            username="collector", role=User.Role.SPECIMEN_COLLECTOR, must_change_password=False
        )
        self.client.force_login(self.collector)
        stock_everything(10)
        self.order = make_order(["BMP"])
        self.url = reverse("collect_sample", args=[self.order.pk])

    def collect(self):
        return self.client.post(self.url, {"sample_type": Sample.SampleType.BLOOD})

    def stock_levels(self):
        return dict(StockLot.objects.values_list("pk", "quantity"))

    def assert_blocked(self, response, before):
        self.assertRedirects(response, reverse("collector_dashboard"))
        self.assertFalse(Sample.objects.exists())
        self.assertEqual(self.stock_levels(), before)
        self.assertFalse(ActivityLog.objects.filter(action__in=["sample_collected", "stock_used"]).exists())
        return ActivityLog.objects.get(action="test_blocked")

    def messages_of(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    def test_expired_supply_blocks_logs_and_explains(self):
        StockLot.objects.filter(item__name="BMP reagent cartridge").update(
            expiry_date=timezone.localdate() - timedelta(days=1)
        )
        before = self.stock_levels()
        response = self.collect()
        log = self.assert_blocked(response, before)
        self.assertEqual(log.user, self.collector)
        self.assertEqual(log.patient, self.order.patient)
        self.assertEqual(log.details, f"order {self.order.pk}: BMP reagent cartridge expired")
        self.assertEqual(
            self.messages_of(response),
            [f"Can't collect order #{self.order.pk}: Expired: BMP reagent cartridge. Tell the lab manager."],
        )

    def test_out_of_stock_supply_blocks_and_says_how_much(self):
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=1)
        before = self.stock_levels()
        response = self.collect()
        log = self.assert_blocked(response, before)
        self.assertEqual(log.details, f"order {self.order.pk}: Pipette tips needs 2, has 1")
        self.assertIn("Out of stock: Pipette tips", self.messages_of(response)[0])

    def test_every_problem_is_listed(self):
        StockLot.objects.filter(item__name="BMP reagent cartridge").update(
            expiry_date=timezone.localdate() - timedelta(days=1)
        )
        StockLot.objects.filter(item__name="Pipette tips").delete()
        log = self.assert_blocked(self.collect(), self.stock_levels())
        self.assertEqual(
            log.details, f"order {self.order.pk}: BMP reagent cartridge expired; Pipette tips needs 2, has 0"
        )

    def test_blocking_leaves_an_existing_sample_uncollected(self):
        sample = Sample.objects.create(order=self.order, sample_type=Sample.SampleType.URINE)
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=0)
        self.assertRedirects(self.collect(), reverse("collector_dashboard"))
        sample.refresh_from_db()
        self.assertFalse(sample.is_collected)
        self.assertEqual(sample.sample_type, Sample.SampleType.URINE)

    def test_low_does_not_block(self):
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=3)  # need 2, under 3x
        response = self.collect()
        sample = Sample.objects.get(order=self.order)
        self.assertRedirects(response, reverse("sample_label", args=[sample.pk]))
        self.assertTrue(sample.is_collected)
        self.assertEqual(StockLot.objects.get(item__name="Pipette tips").quantity, 1)
        self.assertFalse(ActivityLog.objects.filter(action="test_blocked").exists())

    def test_the_last_units_can_be_used_then_the_next_order_is_blocked(self):
        StockLot.objects.filter(item__name="Pipette tips").update(quantity=2)
        self.collect()
        self.assertTrue(Sample.objects.get(order=self.order).is_collected)
        second = make_order(["BMP"])
        self.client.post(reverse("collect_sample", args=[second.pk]), {"sample_type": Sample.SampleType.BLOOD})
        self.assertFalse(Sample.objects.filter(order=second).exists())
        log = ActivityLog.objects.get(action="test_blocked")
        self.assertEqual(log.details, f"order {second.pk}: Pipette tips needs 2, has 0")

    def test_the_needed_lots_are_locked_before_the_check(self):
        with CaptureQueriesContext(connection) as queries:
            self.collect()
        sql = [q["sql"] for q in queries]
        lock = next(i for i, s in enumerate(sql) if 'FROM "inventory_stocklot"' in s)
        create = next(i for i, s in enumerate(sql) if s.startswith('INSERT INTO "lab_sample"'))
        self.assertLess(lock, create)
        if connection.features.has_select_for_update:
            self.assertIn("FOR UPDATE", sql[lock])


class CollectSampleAccessTests(TestCase):
    """SXFT-101: only a specimen collector can collect; nobody else can use stock that way."""

    @classmethod
    def setUpTestData(cls):
        stock_everything(10)
        cls.order = make_order(["BMP"])
        cls.url = reverse("collect_sample", args=[cls.order.pk])

    def post(self):
        return self.client.post(self.url, {"sample_type": Sample.SampleType.BLOOD})

    def test_every_other_role_is_forbidden_to_collect(self):
        before = dict(StockLot.objects.values_list("pk", "quantity"))
        others = [
            User.Role.CASHIER, User.Role.PATHOLOGIST, User.Role.TECHNICIAN,
            User.Role.LAB_MANAGER, User.Role.PATIENT, User.Role.HEALTHCARE_PROVIDER,
        ]
        for role in others:
            with self.subTest(role=role):
                self.client.force_login(
                    User.objects.create_user(username=f"u-{role}", role=role, must_change_password=False)
                )
                self.assertEqual(self.post().status_code, 403)
        self.assertFalse(Sample.objects.exists())
        self.assertEqual(dict(StockLot.objects.values_list("pk", "quantity")), before)

    def test_anonymous_user_is_sent_to_login(self):
        response = self.post()
        self.assertRedirects(response, f"{reverse('login')}?next={self.url}", fetch_redirect_response=False)
        self.assertFalse(Sample.objects.exists())


class SupplyCheckDemoFlowTests(TestCase):
    """SXFT-101 end to end: Ready -> collect -> stock drops -> a supply expires -> the next order is blocked."""

    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(username="manager", role=User.Role.LAB_MANAGER, must_change_password=False)
        cls.collector = User.objects.create_user(
            username="collector", role=User.Role.SPECIMEN_COLLECTOR, must_change_password=False
        )
        # A test of our own that needs exactly two supplies, so the numbers are easy to follow.
        cls.test_type = TestType.objects.create(code="DEMO", name="Demo panel")
        cls.tube = SupplyItem.objects.create(name="Demo tube", unit="tubes")
        cls.reagent = SupplyItem.objects.create(name="Demo reagent", unit="tests")
        TestSupply.objects.create(test_type=cls.test_type, item=cls.tube, quantity=1)
        TestSupply.objects.create(test_type=cls.test_type, item=cls.reagent, quantity=2)
        in_a_month = (timezone.now() + timedelta(days=30)).date()
        cls.tube_lot = StockLot.objects.create(
            item=cls.tube, lot_number="TUBE-1", quantity=10, expiry_date=in_a_month, received_by=cls.manager
        )
        cls.reagent_lot = StockLot.objects.create(
            item=cls.reagent, lot_number="REAG-1", quantity=10, expiry_date=in_a_month, received_by=cls.manager
        )
        cls.patient = make_patient(first_name="Demo", last_name="Patient")
        cls.patient.save()

    def setUp(self):
        self.client.force_login(self.collector)

    def order_demo(self):
        return make_order(["DEMO"], patient=self.patient)

    def collect(self, order):
        return self.client.post(reverse("collect_sample", args=[order.pk]), {"sample_type": Sample.SampleType.BLOOD})

    def test_demo_flow_from_ready_to_blocked(self):
        dashboard = reverse("collector_dashboard")

        # 1. The collector sees the new order as Ready, with both supplies and a Collect button.
        first = self.order_demo()
        response = self.client.get(dashboard)
        self.assertContains(response, ">Ready</span>")
        self.assertContains(response, "Demo tube: need 1, have 10 tubes")
        self.assertContains(response, "Demo reagent: need 2, have 10 tests")
        self.assertContains(response, reverse("collect_sample", args=[first.pk]))

        # 2. Collecting it takes 1 tube and 2 reagent tests.
        response = self.collect(first)
        sample = Sample.objects.get(order=first)
        self.assertRedirects(response, reverse("sample_label", args=[sample.pk]))
        self.assertTrue(sample.is_collected)
        self.tube_lot.refresh_from_db()
        self.reagent_lot.refresh_from_db()
        self.assertEqual((self.tube_lot.quantity, self.reagent_lot.quantity), (9, 8))

        # 3. The reagent's only lot expires.
        StockLot.objects.filter(pk=self.reagent_lot.pk).update(
            expiry_date=(timezone.now() - timedelta(days=1)).date()
        )

        # 4. A second order for the same test shows Blocked instead of Collect.
        second = self.order_demo()
        response = self.client.get(dashboard)
        self.assertContains(response, "Supply problem")
        self.assertContains(response, ">Blocked</button>")
        self.assertContains(response, "Expired: Demo reagent")
        self.assertNotContains(response, reverse("collect_sample", args=[second.pk]))

        # 5. Posting anyway is refused on the server: no Sample, no stock used, and it's logged.
        response = self.collect(second)
        self.assertRedirects(response, dashboard)
        self.assertFalse(Sample.objects.filter(order=second).exists())
        self.tube_lot.refresh_from_db()
        self.assertEqual(self.tube_lot.quantity, 9)
        log = ActivityLog.objects.get(action="test_blocked")
        self.assertEqual(log.patient, self.patient)
        self.assertEqual(log.user, self.collector)
        self.assertEqual(log.details, f"order {second.pk}: Demo reagent expired")

        # 6. It shows on the patient's activity log.
        response = self.client.get(reverse("patient_detail", args=[self.patient.pk]))
        self.assertContains(response, "Test blocked")
        self.assertContains(response, f"order {second.pk}: Demo reagent expired")

    def test_dashboard_lists_every_supply_the_order_needs(self):
        self.order_demo()
        response = self.client.get(reverse("collector_dashboard"))
        self.assertContains(response, "Demo tube: need 1, have 10 tubes", count=1)
        self.assertContains(response, "Demo reagent: need 2, have 10 tests", count=1)
        self.assertContains(response, '<span class="badge text-bg-success">In stock</span>', count=2, html=True)


class SupplyCheckPageTests(TestCase):
    """SXFT-23: the collector checks supplies before a test runs; problems block it and are logged."""

    def setUp(self):
        self.collector = self.make_user("collector", User.Role.SPECIMEN_COLLECTOR)
        self.manager = self.make_user("manager", User.Role.LAB_MANAGER)
        self.sample = Sample.objects.create(
            order=make_order(["BMP"]), sample_type=Sample.SampleType.BLOOD,
            collected_at=timezone.now(), collected_by=self.collector,
        )
        self.url = reverse("supply_check", args=[self.sample.pk])

    def make_user(self, username, role):
        return User.objects.create_user(username=username, role=role, must_change_password=False)

    def stock(self, days_left=30):
        for need in TestSupply.objects.filter(test_type__code="BMP"):
            StockLot.objects.create(
                item=need.item, lot_number="LOT-1", quantity=10, received_by=self.manager,
                expiry_date=timezone.localdate() + timedelta(days=days_left),
            )

    def test_in_stock_lets_the_test_run(self):
        self.stock()
        self.client.force_login(self.collector)
        self.assertContains(self.client.get(self.url), "All supplies are in stock")
        self.assertRedirects(self.client.post(self.url), reverse("collector_dashboard"))
        self.assertFalse(ActivityLog.objects.filter(action="test_blocked").exists())

    def test_expired_supplies_block_and_are_logged(self):
        self.stock(days_left=-1)
        self.client.force_login(self.collector)
        self.assertContains(self.client.get(self.url), "expired")
        self.assertRedirects(self.client.post(self.url), self.url)
        log = ActivityLog.objects.get(action="test_blocked")
        self.assertEqual(log.patient, self.sample.order.patient)
        self.assertIn(self.sample.barcode, log.details)
        self.assertIn("BMP", log.details)
    

    def test_no_stock_blocks(self):
        self.client.force_login(self.collector)
        self.assertRedirects(self.client.post(self.url), self.url)
        self.assertTrue(ActivityLog.objects.filter(action="test_blocked").exists())

    def test_manager_can_look_but_not_run(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.post(self.url).status_code, 403)

    def test_other_roles_are_forbidden(self):
        self.client.force_login(self.make_user("tech", User.Role.TECHNICIAN))
        self.assertEqual(self.client.get(self.url).status_code, 403)

def make_user(role, username=None):
    return User.objects.create_user(username=username or f"{role}1", role=role, must_change_password=False)


def make_completed_order(codes=("BMP",), potassium="4.1"):
    """An order with all its results imported, so it is waiting for the technician."""
    order = make_collected_order(codes)
    lines = {"BMP": bmp_lines(order.pk, potassium=potassium), "CBC": cbc_lines(order.pk), "LIPID": lipid_lines(order.pk)}
    tech, _ = User.objects.get_or_create(username="importer", defaults={"role": User.Role.TECHNICIAN})
    import_results("".join(lines[code] for code in codes), tech)
    order.refresh_from_db()
    return order


class OrderCompletedTests(TestCase):
    """SXFT-119: an order moves to Completed once every test on it has a result."""

    def setUp(self):
        self.tech = make_user(User.Role.TECHNICIAN)

    def test_all_results_in_marks_the_order_completed(self):
        order = make_collected_order(["BMP", "CBC"])
        import_results(bmp_lines(order.pk) + cbc_lines(order.pk), self.tech)
        order.refresh_from_db()
        self.assertEqual(order.status, TestOrder.Status.COMPLETED)

    def test_order_stays_pending_while_a_result_is_missing(self):
        order = make_collected_order(["BMP", "CBC"])
        import_results(bmp_lines(order.pk), self.tech)
        order.refresh_from_db()
        self.assertEqual(order.status, TestOrder.Status.PENDING)

        import_results(cbc_lines(order.pk), self.tech)
        order.refresh_from_db()
        self.assertEqual(order.status, TestOrder.Status.COMPLETED)

    def test_panel_results_are_in_panel_order(self):
        order = make_completed_order(["BMP", "CBC", "LIPID"])
        self.assertEqual([r.TEST_CODE for r in order.panel_results()], ["BMP", "CBC", "LIPID"])
        self.assertTrue(order.has_all_results())


class ValidateResultsTests(TestCase):
    """SXFT-119: the technician validates, then the pathologist, each with who and when."""

    def setUp(self):
        self.tech = make_user(User.Role.TECHNICIAN)
        self.pathologist = make_user(User.Role.PATHOLOGIST)
        self.order = make_completed_order()

    def validate(self, user):
        self.client.force_login(user)
        return self.client.post(reverse("order_validate", args=[self.order.pk]))

    def test_technician_then_pathologist_validates(self):
        response = self.validate(self.tech)
        self.assertRedirects(response, reverse("validation_queue"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, TestOrder.Status.TECH_VALIDATED)
        self.assertEqual(self.order.tech_validated_by, self.tech)
        self.assertIsNotNone(self.order.tech_validated_at)
        self.assertIsNone(self.order.validated_at)

        self.validate(self.pathologist)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, TestOrder.Status.VALIDATED)
        self.assertEqual(self.order.validated_by, self.pathologist)
        self.assertGreaterEqual(self.order.validated_at, self.order.tech_validated_at)

    def test_each_step_is_logged_on_the_patient(self):
        self.validate(self.tech)
        self.validate(self.pathologist)
        tech_entry = ActivityLog.objects.get(action="results_tech_validated")
        path_entry = ActivityLog.objects.get(action="results_validated")
        self.assertEqual((tech_entry.user, tech_entry.patient), (self.tech, self.order.patient))
        self.assertEqual((path_entry.user, path_entry.patient), (self.pathologist, self.order.patient))
        self.assertEqual(path_entry.details, f"Order #{self.order.pk}")

    def test_pathologist_cannot_validate_before_the_technician(self):
        response = self.validate(self.pathologist)
        self.assertRedirects(response, reverse("order_detail", args=[self.order.pk]))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, TestOrder.Status.COMPLETED)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(f"Order #{self.order.pk} needs the technician to validate it first.", messages)

    def test_technician_cannot_validate_twice(self):
        self.validate(self.tech)
        self.validate(self.tech)
        self.assertEqual(ActivityLog.objects.filter(action="results_tech_validated").count(), 1)

    def test_pending_order_cannot_be_validated(self):
        order = make_collected_order(["BMP", "CBC"])
        import_results(bmp_lines(order.pk), self.tech)
        self.client.force_login(self.tech)
        self.client.post(reverse("order_validate", args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.status, TestOrder.Status.PENDING)
        self.assertIsNone(order.tech_validated_at)

    def test_other_roles_are_forbidden(self):
        for role in (User.Role.LAB_MANAGER, User.Role.CASHIER, User.Role.SPECIMEN_COLLECTOR):
            with self.subTest(role=role):
                self.client.force_login(make_user(role))
                response = self.client.post(reverse("order_validate", args=[self.order.pk]))
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.client.get(reverse("validation_queue")).status_code, 403)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, TestOrder.Status.COMPLETED)

    def test_validate_needs_post(self):
        self.client.force_login(self.tech)
        self.assertEqual(self.client.get(reverse("order_validate", args=[self.order.pk])).status_code, 405)


class ValidationPagesTests(TestCase):
    """SXFT-119: the queue shows each role its step, and the order page shows who validated."""

    def setUp(self):
        self.tech = make_user(User.Role.TECHNICIAN)
        self.pathologist = make_user(User.Role.PATHOLOGIST)

    def test_technician_queue_lists_completed_orders_only(self):
        completed = make_completed_order()
        pending = make_collected_order()
        self.client.force_login(self.tech)
        orders = list(self.client.get(reverse("validation_queue")).context["orders"])
        self.assertEqual(orders, [completed])
        self.assertNotIn(pending, orders)

    def test_pathologist_queue_lists_technician_validated_orders_only(self):
        waiting = make_completed_order()
        make_completed_order()
        TestOrder.objects.filter(pk=waiting.pk).update(
            status=TestOrder.Status.TECH_VALIDATED, tech_validated_by=self.tech, tech_validated_at=timezone.now()
        )
        self.client.force_login(self.pathologist)
        response = self.client.get(reverse("validation_queue"))
        self.assertEqual([o.pk for o in response.context["orders"]], [waiting.pk])
        self.assertContains(response, "technician")

    def test_critical_orders_come_first(self):
        normal = make_completed_order()
        critical = make_completed_order(potassium="7.2")
        self.client.force_login(self.tech)
        response = self.client.get(reverse("validation_queue"))
        self.assertEqual([o.pk for o in response.context["orders"]], [critical.pk, normal.pk])
        self.assertContains(response, "Critical value")

    def test_order_page_shows_button_only_at_your_step(self):
        order = make_completed_order()
        url = reverse("order_detail", args=[order.pk])
        self.client.force_login(self.tech)
        self.assertContains(self.client.get(url), "Validate results</button>")
        self.client.force_login(self.pathologist)
        self.assertNotContains(self.client.get(url), "Validate results</button>")

    def test_order_page_shows_results_and_who_validated(self):
        order = make_completed_order()
        TestOrder.objects.filter(pk=order.pk).update(
            status=TestOrder.Status.VALIDATED,
            tech_validated_by=self.tech, tech_validated_at=timezone.now(),
            validated_by=self.pathologist, validated_at=timezone.now(),
        )
        self.client.force_login(self.tech)
        response = self.client.get(reverse("order_detail", args=[order.pk]))
        self.assertContains(response, "Validated")
        self.assertContains(response, "Glucose")
        self.assertContains(response, "pathologist1")
        self.assertNotContains(response, "Validate results</button>")

    def test_navbar_link_for_technician_and_pathologist_only(self):
        for user, shown in ((self.tech, True), (self.pathologist, True), (make_user(User.Role.CASHIER), False)):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                response = self.client.get(reverse("order_list"))
                if shown:
                    self.assertContains(response, reverse("validation_queue"))
                else:
                    self.assertNotContains(response, reverse("validation_queue"))


class CriticalValueTests(TestCase):
    """SXFT-120: critical limits on top of the normal high and low flags."""

    def test_critical_flags_past_the_limits(self):
        potassium = BMPResult.analyte_for("K")
        self.assertEqual(potassium.flag(Decimal("2.4")), "LL")
        self.assertEqual(potassium.flag(Decimal("3.0")), "L")
        self.assertEqual(potassium.flag(Decimal("4.0")), "")
        self.assertEqual(potassium.flag(Decimal("6.0")), "H")
        self.assertEqual(potassium.flag(Decimal("7.1")), "HH")

    def test_value_at_the_limit_is_not_critical(self):
        hemoglobin = CBCResult.analyte_for("HGB")
        self.assertEqual(hemoglobin.flag(Decimal("7.0")), "L")
        self.assertEqual(hemoglobin.flag(Decimal("6.9")), "LL")

    def test_analytes_without_a_critical_limit_only_get_high_or_low(self):
        ldl = LipidResult.analyte_for("LDL")
        self.assertEqual(ldl.flag(Decimal("400")), "H")
        self.assertEqual(ldl.critical_display(), "")
        self.assertEqual(LipidResult.analyte_for("TRIG").flag(Decimal("1200")), "HH")

    def test_critical_display(self):
        self.assertEqual(BMPResult.analyte_for("K").critical_display(), "< 2.5 or > 6.5")
        self.assertEqual(LipidResult.analyte_for("TRIG").critical_display(), "> 1000")

    def test_result_and_order_know_about_critical_values(self):
        normal = make_completed_order()
        critical = make_completed_order(potassium="7.2")
        self.assertFalse(normal.has_critical())
        self.assertTrue(critical.has_critical())
        rows = BMPResult.objects.get(order=critical).critical_rows()
        self.assertEqual([(a.test_id, flag) for a, _, flag in rows], [("K", "HH")])

    def test_upload_shows_and_logs_critical_values(self):
        tech = make_user(User.Role.TECHNICIAN)
        order = make_collected_order()
        self.client.force_login(tech)
        response = self.client.post(
            reverse("result_upload"),
            {"file": SimpleUploadedFile("k.txt", bmp_lines(order.pk, potassium="7.2").encode())},
        )
        self.assertContains(response, "Critical high")
        self.assertContains(response, "table-danger")
        entry = ActivityLog.objects.get(action="critical_result")
        self.assertEqual(entry.patient, order.patient)
        self.assertEqual(entry.details, f"Order #{order.pk}, BMP: K 7.2 mmol/L (critical high)")

    def test_normal_upload_logs_no_critical_entry(self):
        self.client.force_login(make_user(User.Role.TECHNICIAN))
        order = make_collected_order()
        self.client.post(reverse("result_upload"), {"file": SimpleUploadedFile("ok.txt", bmp_lines(order.pk).encode())})
        self.assertFalse(ActivityLog.objects.filter(action="critical_result").exists())

    def test_pathologist_log_lists_the_critical_values(self):
        order = make_completed_order(potassium="7.2")
        TestOrder.objects.filter(pk=order.pk).update(status=TestOrder.Status.TECH_VALIDATED)
        self.client.force_login(make_user(User.Role.PATHOLOGIST))
        self.client.post(reverse("order_validate", args=[order.pk]))
        entry = ActivityLog.objects.get(action="results_validated")
        self.assertEqual(entry.details, f"Order #{order.pk}, critical: K 7.20 mmol/L")

    def test_patient_page_shows_critical_label(self):
        order = make_completed_order(potassium="1.9")
        self.client.force_login(make_user(User.Role.TECHNICIAN))
        response = self.client.get(reverse("patient_detail", args=[order.patient.pk]))
        self.assertContains(response, "Critical low")


class PortalTests(TestCase):
    """SXFT-127 N2: patients and providers see only their own validated results."""

    def setUp(self):
        self.patient = make_patient(first_name="Alex", last_name="Rivera")
        self.patient.save()
        self.patient_user = User.objects.create_user(
            username="patient1", role=User.Role.PATIENT, must_change_password=False
        )
        self.patient.user = self.patient_user
        self.patient.save()
        self.provider = User.objects.create_user(
            username="provider1", role=User.Role.HEALTHCARE_PROVIDER, license_id=" az-12345 ",
            must_change_password=False,
        )

    def order_at(self, status, patient=None, license_id="AZ-12345", glucose="92"):
        """A BMP order with a result, moved to `status`."""
        order = make_order(["BMP"], patient=patient or self.patient)
        BMPResult.objects.create(
            order=order, performed_by=order.entered_by, measured_at=timezone.now(),
            glucose=Decimal(glucose), sodium=Decimal("140"), potassium=Decimal("4.1"),
        )
        fields = {"status": status, "physician_license_id": license_id.upper()}
        if status == TestOrder.Status.VALIDATED:
            fields["validated_at"] = timezone.now()
        TestOrder.objects.filter(pk=order.pk).update(**fields)
        return order

    def portal_orders(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("portal"))
        self.assertEqual(response.status_code, 200)
        return [order.pk for order in response.context["orders"]]

    def test_provider_license_id_is_cleaned_like_orders(self):
        self.assertEqual(self.provider.license_id, "AZ-12345")

    def test_patient_sees_only_validated_orders(self):
        validated = self.order_at(TestOrder.Status.VALIDATED)
        for status in (TestOrder.Status.PENDING, TestOrder.Status.COMPLETED, TestOrder.Status.TECH_VALIDATED):
            self.order_at(status)
        self.assertEqual(self.portal_orders(self.patient_user), [validated.pk])

    def test_patient_never_sees_another_patients_results(self):
        other = make_patient(first_name="Sam", last_name="Other")
        other.save()
        self.order_at(TestOrder.Status.VALIDATED, patient=other)
        self.assertEqual(self.portal_orders(self.patient_user), [])

    def test_provider_sees_validated_orders_with_their_license_only(self):
        mine = self.order_at(TestOrder.Status.VALIDATED)
        other_patient = make_patient(first_name="Sam", last_name="Other")
        other_patient.save()
        mine_other_patient = self.order_at(TestOrder.Status.VALIDATED, patient=other_patient)
        self.order_at(TestOrder.Status.VALIDATED, license_id="AZ-99999")
        self.order_at(TestOrder.Status.TECH_VALIDATED)
        self.assertCountEqual(self.portal_orders(self.provider), [mine.pk, mine_other_patient.pk])

    def test_page_shows_values_flags_and_critical(self):
        self.order_at(TestOrder.Status.VALIDATED, glucose="30")
        self.client.force_login(self.patient_user)
        response = self.client.get(reverse("portal"))
        for text in ("My results", "Glucose", "30.00", "mg/dL", "Critical value", "Validated"):
            with self.subTest(text=text):
                self.assertContains(response, text)

    def test_provider_page_names_the_patient(self):
        self.order_at(TestOrder.Status.VALIDATED)
        self.client.force_login(self.provider)
        response = self.client.get(reverse("portal"))
        self.assertContains(response, "Results for my patients")
        self.assertContains(response, "Rivera, Alex")

    def test_unlinked_accounts_see_a_message_not_an_error(self):
        lonely_patient = User.objects.create_user(username="p2", role=User.Role.PATIENT, must_change_password=False)
        no_license = User.objects.create_user(username="d2", role=User.Role.HEALTHCARE_PROVIDER, must_change_password=False)
        self.order_at(TestOrder.Status.VALIDATED, license_id="")
        for user, message in ((lonely_patient, "isn't linked to a patient record"), (no_license, "no license ID")):
            with self.subTest(user=user.username):
                self.assertEqual(self.portal_orders(user), [])
                self.assertContains(self.client.get(reverse("portal")), message)

    def test_staff_cannot_open_the_portal(self):
        for role in STAFF_ROLES:
            with self.subTest(role=role):
                self.client.force_login(User.objects.create_user(username=f"s-{role}", role=role, must_change_password=False))
                self.assertEqual(self.client.get(reverse("portal")).status_code, 403)

    def test_portal_users_cannot_open_staff_pages(self):
        order = self.order_at(TestOrder.Status.VALIDATED)
        for user in (self.patient_user, self.provider):
            self.client.force_login(user)
            for url in (reverse("patient_list"), reverse("order_detail", args=[order.pk]),
                        reverse("patient_detail", args=[self.patient.pk])):
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_navbar_shows_only_the_portal_link(self):
        self.client.force_login(self.patient_user)
        response = self.client.get(reverse("portal"))
        self.assertContains(response, f'href="{reverse("portal")}"')
        self.assertNotContains(response, f'href="{reverse("patient_list")}"')
        self.assertNotContains(response, f'href="{reverse("order_list")}"')


class PortalLoginTests(TestCase):
    """SXFT-126 N1: the patient and provider tabs sign in only their own role."""

    def setUp(self):
        for username, role in (("pat", User.Role.PATIENT), ("doc", User.Role.HEALTHCARE_PROVIDER),
                               ("tech", User.Role.TECHNICIAN)):
            User.objects.create_user(username=username, password="s3cret-pass", role=role, must_change_password=False)

    def login(self, url_name, username):
        return self.client.post(reverse(url_name), {"username": username, "password": "s3cret-pass"}, follow=True)

    def test_patient_tab_signs_a_patient_into_the_portal(self):
        response = self.login("patient_login", "pat")
        self.assertRedirects(response, reverse("portal"))

    def test_provider_tab_signs_a_provider_into_the_portal(self):
        response = self.login("provider_login", "doc")
        self.assertRedirects(response, reverse("portal"))

    def test_each_tab_refuses_other_roles(self):
        for url_name, username in (("patient_login", "doc"), ("patient_login", "tech"),
                                   ("provider_login", "pat"), ("login", "doc")):
            with self.subTest(url_name=url_name, username=username):
                response = self.login(url_name, username)
                self.assertFalse(response.context["user"].is_authenticated)
                self.assertContains(response, "accounts can&#x27;t sign in here.")

    def test_a_failed_patient_login_reopens_the_patient_tab(self):
        response = self.client.post(reverse("patient_login"), {"username": "pat", "password": "wrong"})
        self.assertEqual(response.context["active_tab"], "patient")
        self.assertContains(response, 'id="patient-pane" role="tabpanel"')
        self.assertContains(response, 'class="tab-pane fade show active" id="patient-pane"')

    def test_login_page_has_three_working_forms(self):
        response = self.client.get(reverse("login"))
        for url_name in ("login", "patient_login", "provider_login"):
            with self.subTest(url_name=url_name):
                self.assertContains(response, f'action="{reverse(url_name)}"')
        self.assertContains(response, 'class="tab-pane fade show active" id="staff-pane"')


class CreatePortalLoginTests(TestCase):
    """SXFT-126 N1: the lab manager gives a patient a portal login from the patient page."""

    def setUp(self):
        self.manager = User.objects.create_user(username="boss", role=User.Role.LAB_MANAGER, must_change_password=False)
        self.client.force_login(self.manager)
        self.patient = make_patient(first_name="Jane", last_name="Doe", email="jane@example.com")
        self.patient.save()
        self.url = reverse("create_portal_login", args=[self.patient.pk])

    def test_creates_a_linked_login_with_a_temporary_password(self):
        response = self.client.post(self.url)
        self.patient.refresh_from_db()
        user = self.patient.user
        self.assertEqual((user.username, user.role, user.email), ("jdoe", User.Role.PATIENT, "jane@example.com"))
        self.assertTrue(user.must_change_password)
        password = response.context["temporary_password"]
        self.assertContains(response, password)
        self.assertTrue(user.check_password(password))
        entry = ActivityLog.objects.get(action="portal_login_created")
        self.assertEqual((entry.user, entry.patient, entry.details), (self.manager, self.patient, "Username jdoe"))

    def test_username_gets_a_number_when_taken(self):
        User.objects.create_user(username="jdoe", role=User.Role.CASHIER)
        self.client.post(self.url)
        self.patient.refresh_from_db()
        self.assertEqual(self.patient.user.username, "jdoe2")

    def test_a_patient_gets_only_one_login(self):
        self.client.post(self.url)
        response = self.client.post(self.url)
        self.assertRedirects(response, reverse("patient_detail", args=[self.patient.pk]))
        self.assertEqual(User.objects.filter(role=User.Role.PATIENT).count(), 1)

    def test_new_login_must_change_password_then_lands_on_the_portal(self):
        response = self.client.post(self.url)
        password = response.context["temporary_password"]
        self.client.logout()
        self.client.post(reverse("patient_login"), {"username": "jdoe", "password": password})
        response = self.client.post(reverse("set_password"), {
            "old_password": password, "new_password1": "Brand-new-pass-42", "new_password2": "Brand-new-pass-42",
        }, follow=True)
        self.assertRedirects(response, reverse("portal"))

    def test_patient_page_shows_the_button_to_the_manager_only(self):
        detail = reverse("patient_detail", args=[self.patient.pk])
        self.assertContains(self.client.get(detail), self.url)
        self.client.force_login(User.objects.create_user(username="c", role=User.Role.CASHIER, must_change_password=False))
        self.assertNotContains(self.client.get(detail), self.url)

    def test_only_the_lab_manager_can_create_one(self):
        self.client.force_login(User.objects.create_user(username="c", role=User.Role.CASHIER, must_change_password=False))
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.patient.refresh_from_db()
        self.assertIsNone(self.patient.user)

    def test_removed_patients_get_no_login(self):
        self.patient.deactivate()
        self.assertEqual(self.client.post(self.url).status_code, 404)

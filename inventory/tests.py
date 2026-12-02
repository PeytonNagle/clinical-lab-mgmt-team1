from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.messages import get_messages
from django.core import mail
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, transaction, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import ActivityLog, STAFF_ROLES, User
from lab import views as lab_views
from lab.importer import import_results
from lab.models import Sample
from lab.tests import bmp_lines, cbc_lines, make_collected_order, make_order

from .models import Reorder, StockLot, SupplyItem, TestSupply
from .alerts import alert_summary, email_alert_summary, expiring_lots, low_stock_items
from .stock import on_hand, use_supplies, check_supplies

TODAY = timezone.localdate()


def make_manager(username="manager"):
    return User.objects.create_user(username=username, role=User.Role.LAB_MANAGER, must_change_password=False)


def add_lot(item, quantity, days_left=30, lot_number="LOT-1", received_by=None):
    return StockLot.objects.create(
        item=item, lot_number=lot_number, quantity=quantity,
        expiry_date=TODAY + timedelta(days=days_left), received_by=received_by or make_manager(f"m{StockLot.objects.count()}"),
    )


def supply(name):
    """A supply item seeded by the inventory migration."""
    return SupplyItem.objects.get(name=name, is_active=True)


class SeededTestSuppliesTests(TestCase):
    """SXFT-79: the migration says which supplies each test uses and how much."""

    def test_every_panel_uses_supplies(self):
        for code in ("BMP", "CBC", "LIPID"):
            with self.subTest(code=code):
                self.assertTrue(TestSupply.objects.filter(test_type__code=code).exists())

    def test_bmp_uses_one_tube_one_cartridge_and_two_tips(self):
        needs = {s.item.name: s.quantity for s in TestSupply.objects.filter(test_type__code="BMP")}
        self.assertEqual(
            needs,
            {"Serum separator tube (gold top)": 1, "BMP reagent cartridge": 1, "Pipette tips": 2},
        )

    def test_seeded_items_start_with_no_stock(self):
        self.assertFalse(StockLot.objects.exists())


class SupplyModelTests(TestCase):
    """SXFT-78: items and lots, and the database never holds negative stock."""

    def test_lot_quantity_cannot_go_below_zero_in_the_database(self):
        lot = add_lot(supply("Pipette tips"), 5)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StockLot.objects.filter(pk=lot.pk).update(quantity=-1)

    def test_two_active_items_cannot_share_a_name_in_any_case(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            SupplyItem.objects.create(name="pipette TIPS", unit="tips")

    def test_a_removed_items_name_can_be_used_again(self):
        supply("Pipette tips").deactivate()
        SupplyItem.objects.create(name="Pipette tips", unit="tips")
        self.assertEqual(SupplyItem.objects.filter(name="Pipette tips").count(), 2)

    def test_on_hand_counts_only_unexpired_lots(self):
        item = supply("Pipette tips")
        add_lot(item, 10)
        add_lot(item, 7, days_left=-1, lot_number="OLD")
        add_lot(item, 3, days_left=0, lot_number="LAST-DAY")
        self.assertEqual(on_hand(item), 13)


class UseSuppliesTests(TestCase):
    """SXFT-82: running a test takes its supplies, soonest-expiring lot first."""

    def setUp(self):
        self.manager = make_manager()
        self.tips = supply("Pipette tips")
        self.tubes = supply("Serum separator tube (gold top)")
        self.cartridges = supply("BMP reagent cartridge")

    def lot(self, item, quantity, days_left=30, lot_number="LOT-1"):
        return add_lot(item, quantity, days_left, lot_number, self.manager)

    def stock_everything(self):
        for item in (self.tips, self.tubes, self.cartridges):
            self.lot(item, 10)

    def test_a_bmp_takes_each_supply_by_its_amount(self):
        self.stock_everything()
        self.assertEqual(use_supplies("BMP"), [])
        self.assertEqual(on_hand(self.tubes), 9)
        self.assertEqual(on_hand(self.cartridges), 9)
        self.assertEqual(on_hand(self.tips), 8)

    def test_the_lot_that_expires_first_is_used_first(self):
        self.stock_everything()
        later = self.lot(self.tubes, 5, days_left=90, lot_number="LATER")
        sooner = self.lot(self.tubes, 5, days_left=3, lot_number="SOONER")
        use_supplies("BMP")
        sooner.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual((sooner.quantity, later.quantity), (4, 5))

    def test_a_need_spans_two_lots_when_the_first_runs_out(self):
        self.stock_everything()
        self.tips.lots.update(quantity=0)
        first = self.lot(self.tips, 1, days_left=2, lot_number="A")
        second = self.lot(self.tips, 5, days_left=9, lot_number="B")
        self.assertEqual(use_supplies("BMP"), [])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.quantity, second.quantity), (0, 4))

    def test_expired_lots_are_not_used(self):
        self.stock_everything()
        self.tubes.lots.update(quantity=0)
        expired = self.lot(self.tubes, 5, days_left=-1, lot_number="EXPIRED")
        self.assertEqual(use_supplies("BMP"), [(self.tubes, 1)])
        expired.refresh_from_db()
        self.assertEqual(expired.quantity, 5)

    def test_stock_never_goes_below_zero_and_the_shortfall_is_returned(self):
        self.lot(self.tips, 1)
        shortages = use_supplies("BMP")
        self.assertEqual(
            sorted((item.name, missing) for item, missing in shortages),
            [("BMP reagent cartridge", 1), ("Pipette tips", 1), ("Serum separator tube (gold top)", 1)],
        )
        self.assertEqual(StockLot.objects.get().quantity, 0)
        self.assertFalse(StockLot.objects.filter(quantity__lt=0).exists())

    def test_removed_items_are_skipped(self):
        self.stock_everything()
        self.tips.deactivate()
        self.assertEqual(use_supplies("BMP"), [])
        self.assertEqual(self.tips.lots.get().quantity, 10)


def stock_levels():
    """{item name: units on hand} for every seeded item."""
    return {item.name: on_hand(item) for item in SupplyItem.objects.all()}


class CollectionUsesStockTests(TestCase):
    """SXFT-97: stock is taken when the specimen is collected (6.4.1), not when results are imported."""

    def setUp(self):
        manager = make_manager()
        for item in SupplyItem.objects.all():
            add_lot(item, 10, received_by=manager)
        self.order = make_order(["BMP", "CBC"])
        self.collect_url = reverse("collect_sample", args=[self.order.pk])

    def login_as(self, role):
        user = User.objects.create_user(username=role, role=role, must_change_password=False)
        self.client.force_login(user)
        return user

    def collect(self):
        return self.client.post(self.collect_url, {"sample_type": Sample.SampleType.BLOOD})

    def expected_after_one_collection(self):
        expected = stock_levels()
        for need in TestSupply.objects.filter(test_type__code__in=["BMP", "CBC"]).select_related("item"):
            expected[need.item.name] -= need.quantity
        return expected

    def test_collecting_takes_each_supply_by_its_test_supply_amount(self):
        expected = self.expected_after_one_collection()
        collector = self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.collect()
        sample = Sample.objects.get(order=self.order)
        self.assertRedirects(response, reverse("sample_label", args=[sample.pk]))
        self.assertTrue(sample.is_collected)
        self.assertEqual(stock_levels(), expected)
        # Pipette tips are used by both panels, so their amounts add up.
        self.assertEqual(on_hand(supply("Pipette tips")), 10 - sum(
            TestSupply.objects.filter(test_type__code__in=["BMP", "CBC"], item__name="Pipette tips")
            .values_list("quantity", flat=True)
        ))
        log = ActivityLog.objects.get(action="stock_used")
        self.assertEqual(log.user, collector)
        self.assertEqual(log.patient, self.order.patient)
        self.assertTrue(log.details.startswith(f"order {self.order.pk}: "))
        self.assertIn("BMP reagent cartridge x1", log.details)
        self.assertNotIn("short", log.details)

    def test_collecting_the_same_order_twice_takes_stock_once(self):
        expected = self.expected_after_one_collection()
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.collect()
        self.assertRedirects(self.collect(), reverse("collector_dashboard"))
        self.assertEqual(stock_levels(), expected)
        self.assertEqual(ActivityLog.objects.filter(action="stock_used").count(), 1)

    def test_a_stock_failure_leaves_the_sample_uncollected(self):
        before = stock_levels()
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        # Fails on the second test, after the first one's stock was already taken.
        real = lab_views.use_supplies
        calls = []

        def failing(code):
            calls.append(code)
            if len(calls) == 2:
                raise DatabaseError("lock timeout")
            return real(code)

        with mock.patch.object(lab_views, "use_supplies", side_effect=failing):
            response = self.collect()
        self.assertRedirects(response, reverse("collector_dashboard"))
        self.assertEqual(len(calls), 2)
        self.assertFalse(Sample.objects.filter(order=self.order, collected_at__isnull=False).exists())
        self.assertEqual(stock_levels(), before)
        self.assertFalse(ActivityLog.objects.filter(action__in=["sample_collected", "stock_used"]).exists())

    def test_a_shortage_blocks_and_takes_no_stock(self):
        # SXFT-99: since F2, a shortage stops collection before any stock is used.
        supply("BMP reagent cartridge").lots.update(quantity=0)
        before = stock_levels()
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        response = self.collect()
        self.assertRedirects(response, reverse("collector_dashboard"))
        self.assertFalse(Sample.objects.exists())
        self.assertEqual(stock_levels(), before)
        self.assertFalse(ActivityLog.objects.filter(action="stock_used").exists())
        shown = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("Out of stock: BMP reagent cartridge" in m for m in shown), shown)

    def test_technician_and_lab_manager_cannot_collect_or_use_stock(self):
        before = stock_levels()
        for role in (User.Role.TECHNICIAN, User.Role.LAB_MANAGER):
            with self.subTest(role=role):
                self.login_as(role)
                self.assertEqual(self.collect().status_code, 403)
        self.assertFalse(Sample.objects.exists())
        self.assertEqual(stock_levels(), before)

    def test_importing_results_for_a_collected_order_does_not_change_stock(self):
        self.login_as(User.Role.SPECIMEN_COLLECTOR)
        self.collect()
        after_collection = stock_levels()
        tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN, must_change_password=False)
        report = import_results(bmp_lines(self.order.pk) + cbc_lines(self.order.pk), tech)
        self.assertEqual(len(report.saved), 2)
        self.assertEqual(stock_levels(), after_collection)
        self.assertFalse(hasattr(report, "stock_warnings"))


class ImportDoesNotUseStockTests(TestCase):
    """SXFT-97: importing results never changes inventory, even when stock is short."""

    def setUp(self):
        self.tech = User.objects.create_user(username="tech", role=User.Role.TECHNICIAN, must_change_password=False)
        manager = make_manager()
        for item in SupplyItem.objects.all():
            add_lot(item, 10, received_by=manager)

    def test_saved_panels_take_no_stock(self):
        before = stock_levels()
        bmp_order, cbc_order = make_collected_order(["BMP"]), make_collected_order(["CBC"])
        report = import_results(bmp_lines(bmp_order.pk) + cbc_lines(cbc_order.pk), self.tech)
        self.assertEqual(len(report.saved), 2)
        self.assertEqual(stock_levels(), before)
        self.assertFalse(ActivityLog.objects.filter(action="stock_used").exists())

    def test_rejected_panels_take_nothing(self):
        report = import_results(bmp_lines(9999), self.tech)
        self.assertEqual(len(report.rejected), 1)
        self.assertEqual(on_hand(supply("BMP reagent cartridge")), 10)

    def test_no_stock_still_saves_the_result(self):
        supply("BMP reagent cartridge").lots.update(quantity=0)
        order = make_collected_order(["BMP"])
        report = import_results(bmp_lines(order.pk), self.tech)
        self.assertEqual(len(report.saved), 1)
        self.assertEqual(report.rejected, [])


class InventoryRoleAccessTests(TestCase):
    """SXFT-83: only the lab manager can open the inventory pages."""

    def setUp(self):
        self.item = supply("Pipette tips")
        self.lot = add_lot(self.item, 5)
        self.urls = [
            reverse("item_list"),
            reverse("item_create"),
            reverse("item_detail", args=[self.item.pk]),
            reverse("item_update", args=[self.item.pk]),
            reverse("item_remove", args=[self.item.pk]),
            reverse("lot_receive", args=[self.item.pk]),
            reverse("lot_update", args=[self.lot.pk]),
        ]

    def test_lab_manager_can_open_every_page(self):
        self.client.force_login(make_manager("boss"))
        for url in self.urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_other_roles_are_forbidden(self):
        for role in (set(STAFF_ROLES) | {User.Role.PATIENT}) - {User.Role.LAB_MANAGER}:
            self.client.force_login(User.objects.create_user(username=role, role=role, must_change_password=False))
            for url in self.urls:
                with self.subTest(role=role, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_logged_out_user_is_sent_to_login(self):
        response = self.client.get(reverse("item_list"))
        self.assertRedirects(response, f"{reverse('login')}?next=/inventory/", fetch_redirect_response=False)

    def test_navbar_shows_inventory_only_to_the_lab_manager(self):
        self.client.force_login(make_manager("boss"))
        self.assertContains(self.client.get(reverse("patient_list")), "Inventory")
        self.client.force_login(User.objects.create_user(username="c", role=User.Role.CASHIER, must_change_password=False))
        self.assertNotContains(self.client.get(reverse("patient_list")), "Inventory")


class SupplyItemViewTests(TestCase):
    """SXFT-80: the manager adds, edits and removes supply items."""

    def setUp(self):
        self.manager = make_manager()
        self.client.force_login(self.manager)

    def test_list_shows_stock_out_of_stock_and_expired(self):
        tips = supply("Pipette tips")
        add_lot(tips, 12, received_by=self.manager)
        add_lot(supply("EDTA tube (lavender top)"), 4, days_left=-2, received_by=self.manager)
        response = self.client.get(reverse("item_list"))
        items = {item.name: item for item in response.context["items"]}
        self.assertEqual(items["Pipette tips"].on_hand, 12)
        self.assertEqual(items["EDTA tube (lavender top)"].on_hand, 0)
        self.assertEqual(items["EDTA tube (lavender top)"].expired, 4)
        self.assertContains(response, "Out of stock")
        self.assertContains(response, "4 expired on the shelf")

    def test_create_item(self):
        response = self.client.post(reverse("item_create"), {"name": "  Urine cup ", "unit": "cups"})
        item = SupplyItem.objects.get(name="Urine cup")
        self.assertRedirects(response, reverse("item_detail", args=[item.pk]))
        self.assertEqual(ActivityLog.objects.get(action="supply_added").user, self.manager)

    def test_create_rejects_a_name_already_in_use(self):
        response = self.client.post(reverse("item_create"), {"name": "PIPETTE TIPS", "unit": "tips"})
        self.assertContains(response, "A supply with this name already exists.")

    def test_create_requires_name_and_unit(self):
        response = self.client.post(reverse("item_create"), {"name": "", "unit": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.context["form"].errors), {"name", "unit"})

    def test_edit_item(self):
        item = supply("Pipette tips")
        self.client.post(reverse("item_update", args=[item.pk]), {"name": "Pipette tips (200 µL)", "unit": "tips"})
        item.refresh_from_db()
        self.assertEqual(item.name, "Pipette tips (200 µL)")

    def test_remove_confirms_then_soft_deletes(self):
        item = supply("Pipette tips")
        add_lot(item, 5, received_by=self.manager)
        confirm = self.client.get(reverse("item_remove", args=[item.pk]))
        self.assertContains(confirm, "Those tests will stop taking it from stock.")

        response = self.client.post(reverse("item_remove", args=[item.pk]), {"reason": "discontinued"})
        self.assertRedirects(response, reverse("item_list"))
        item.refresh_from_db()
        self.assertFalse(item.is_active)
        self.assertEqual(ActivityLog.objects.get(action="supply_removed").details, f"{item}, reason: discontinued")
        self.assertTrue(item.lots.exists())
        self.assertNotContains(self.client.get(reverse("item_list")), "Pipette tips")
        self.assertEqual(self.client.get(reverse("item_detail", args=[item.pk])).status_code, 404)

    def test_remove_needs_a_real_reason(self):
        item = supply("Pipette tips")
        for reason in ("", "    ", "oops"):
            with self.subTest(reason=reason):
                response = self.client.post(reverse("item_remove", args=[item.pk]), {"reason": reason})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "is-invalid")
                item.refresh_from_db()
                self.assertTrue(item.is_active)
        self.assertFalse(ActivityLog.objects.filter(action="supply_removed").exists())


class ReceiveAndUpdateLotTests(TestCase):
    """SXFT-81: receiving a delivery adds a lot; a lot can be corrected after a count."""

    def setUp(self):
        self.manager = make_manager()
        self.client.force_login(self.manager)
        self.item = supply("EDTA tube (lavender top)")

    def receive(self, **overrides):
        data = {"lot_number": " edta-001 ", "quantity": "50", "expiry_date": (TODAY + timedelta(days=60)).isoformat()}
        data.update(overrides)
        return self.client.post(reverse("lot_receive", args=[self.item.pk]), data)

    def test_receiving_adds_a_lot_to_stock(self):
        response = self.receive()
        self.assertRedirects(response, reverse("item_detail", args=[self.item.pk]))
        lot = self.item.lots.get()
        self.assertEqual((lot.lot_number, lot.quantity, lot.received_by), ("EDTA-001", 50, self.manager))
        self.assertEqual(on_hand(self.item), 50)
        self.assertIn("EDTA-001", ActivityLog.objects.get(action="stock_received").details)

    def test_receiving_zero_or_negative_is_rejected(self):
        for quantity in ("0", "-5"):
            with self.subTest(quantity=quantity):
                response = self.receive(quantity=quantity)
                self.assertIn("quantity", response.context["form"].errors)
        self.assertFalse(self.item.lots.exists())

    def test_receiving_an_expired_lot_is_rejected(self):
        response = self.receive(expiry_date=(TODAY - timedelta(days=1)).isoformat())
        self.assertContains(response, "already expired")
        self.assertFalse(self.item.lots.exists())

    def test_lot_quantity_can_be_corrected_but_not_below_zero(self):
        lot = add_lot(self.item, 20, received_by=self.manager)
        url = reverse("lot_update", args=[lot.pk])
        expiry = lot.expiry_date.isoformat()

        response = self.client.post(url, {"lot_number": lot.lot_number, "quantity": "-1", "expiry_date": expiry})
        self.assertIn("quantity", response.context["form"].errors)

        self.client.post(url, {"lot_number": lot.lot_number, "quantity": "18", "expiry_date": expiry})
        lot.refresh_from_db()
        self.assertEqual(lot.quantity, 18)
        self.assertIn("20 -> 18", ActivityLog.objects.get(action="stock_updated").details)

    def test_detail_page_lists_lots_and_marks_expired(self):
        add_lot(self.item, 3, days_left=-1, lot_number="OLD-LOT", received_by=self.manager)
        add_lot(self.item, 8, lot_number="NEW-LOT", received_by=self.manager)
        response = self.client.get(reverse("item_detail", args=[self.item.pk]))
        self.assertContains(response, "OLD-LOT")
        self.assertContains(response, "Expired")
        self.assertEqual(response.context["on_hand"], 8)
        self.assertContains(response, "CBC 1")


class UploadIgnoresStockTests(TestCase):
    """SXFT-97 through the real upload page: with no stock at all, results save and no stock warning shows."""

    def test_upload_page_saves_without_stock_warning(self):
        self.client.force_login(User.objects.create_user(username="t", role=User.Role.TECHNICIAN, must_change_password=False))
        order = make_collected_order(["BMP"])
        upload = SimpleUploadedFile("bmp.txt", bmp_lines(order.pk).encode())
        response = self.client.post(reverse("result_upload"), {"file": upload})
        self.assertContains(response, "Saved (1)")
        self.assertNotContains(response, "Stock warnings")
        self.assertNotContains(response, "ran out")


class SupplyCheckTests(TestCase):
    """SXFT-23: before a test runs, every supply must be in stock and not expired."""

    def setUp(self):
        self.tube = supply("Serum separator tube (gold top)")
        self.cartridge = supply("BMP reagent cartridge")
        self.tips = supply("Pipette tips")

    def stock_bmp(self, tips=10, tip_days_left=30):
        add_lot(self.tube, 10, lot_number="T-1")
        add_lot(self.cartridge, 10, lot_number="C-1")
        add_lot(self.tips, tips, days_left=tip_days_left, lot_number="P-1")

    def test_in_stock_passes(self):
        self.stock_bmp()
        self.assertEqual(check_supplies(["BMP"]), [])

    def test_expired_blocks(self):
        self.stock_bmp(tip_days_left=-1)
        problems = check_supplies(["BMP"])
        self.assertEqual([item for item, _ in problems], [self.tips])
        self.assertIn("expired", problems[0][1])

    def test_too_little_stock_blocks(self):
        self.stock_bmp(tips=1)
        problems = check_supplies(["BMP"])
        self.assertEqual([item for item, _ in problems], [self.tips])
        self.assertIn("low", problems[0][1])

    def test_checking_does_not_use_stock(self):
        self.stock_bmp()
        check_supplies(["BMP"])
        self.assertEqual(on_hand(self.tips), 10)
    def test_mixed_lots_pass_if_enough_unexpired_stock(self):
        self.stock_bmp(tips=1)
        add_lot(self.tips, 5, days_left=-1, lot_number="P-OLD")   # expired, doesn't count
        add_lot(self.tips, 1, days_left=10, lot_number="P-2")     # 1 + 1 = the 2 tips a BMP needs
        self.assertEqual(check_supplies(["BMP"]), [])

    def test_mixed_lots_block_if_unexpired_stock_is_short(self):
        self.stock_bmp(tips=1)
        add_lot(self.tips, 5, days_left=-1, lot_number="P-OLD")
        problems = check_supplies(["BMP"])
        self.assertEqual([item for item, _ in problems], [self.tips])
        self.assertIn("expired", problems[0][1])

    def test_no_stock_at_all_is_out_of_stock(self):
        problems = check_supplies(["BMP"])
        self.assertEqual(len(problems), 3)
        self.assertTrue(all("out of stock" in message for _, message in problems))

    def test_check_makes_no_database_writes(self):
        self.stock_bmp()
        with CaptureQueriesContext(connection) as queries:
            check_supplies(["BMP"])
        self.assertTrue(all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries))

class RecordUsageTests(TestCase):
    """SXFT-96: a manager can take units out of a lot for use outside imported results."""

    def setUp(self):
        self.manager = make_manager()
        self.client.force_login(self.manager)
        self.item = supply("Pipette tips")
        self.lot = add_lot(self.item, 10, received_by=self.manager)
        self.url = reverse("lot_use", args=[self.lot.pk])

    def test_only_the_lab_manager_can_open_the_page(self):
        for role in (set(STAFF_ROLES) | {User.Role.PATIENT}) - {User.Role.LAB_MANAGER}:
            self.client.force_login(User.objects.create_user(username=role, role=role, must_change_password=False))
            with self.subTest(role=role):
                self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_usage_lowers_the_lot_and_is_logged(self):
        response = self.client.post(self.url, {"units_used": "4", "note": " QC run "})
        self.assertRedirects(response, reverse("item_detail", args=[self.item.pk]))
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.quantity, 6)
        details = ActivityLog.objects.get(action="stock_used").details
        self.assertIn("used 4, 10 -> 6", details)
        self.assertTrue(details.endswith("note: QC run"))

    def test_using_more_than_the_lot_holds_is_rejected(self):
        response = self.client.post(self.url, {"units_used": "11"})
        self.assertIn("units_used", response.context["form"].errors)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.quantity, 10)
        self.assertFalse(ActivityLog.objects.filter(action="stock_used").exists())

    def test_using_zero_is_rejected(self):
        response = self.client.post(self.url, {"units_used": "0"})
        self.assertIn("units_used", response.context["form"].errors)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.quantity, 10)

    def test_lot_of_a_removed_item_is_not_found(self):
        self.item.deactivate()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {"units_used": "1"}).status_code, 404)


# SXFT-24: low-stock and expiry alerts, and reorders.

def alert_user(username, role=User.Role.LAB_MANAGER):
    return User.objects.create_user(username=username, role=role, must_change_password=False)


def alert_item(name="Urine cup", full=100, kind=SupplyItem.Kind.CONSUMABLE):
    return SupplyItem.objects.create(name=name, unit="cups", kind=kind, full_stock_quantity=full)


def alert_lot(item, quantity, days_left=90, lot_number="LOT-1"):
    return StockLot.objects.create(
        item=item, lot_number=lot_number, quantity=quantity,
        expiry_date=TODAY + timedelta(days=days_left),
        received_by=User.objects.filter(role=User.Role.LAB_MANAGER).first() or alert_user("receiver"),
    )


class SupplyItemKindAndFullStockTests(TestCase):
    """SXFT-94"""

    def setUp(self):
        self.manager = alert_user("manager")
        self.client.force_login(self.manager)

    def test_seeded_items_get_kind_and_full_stock(self):
        tips = SupplyItem.objects.get(name="Pipette tips", is_active=True)
        cartridge = SupplyItem.objects.get(name="BMP reagent cartridge", is_active=True)
        self.assertEqual((tips.kind, tips.full_stock_quantity), (SupplyItem.Kind.CONSUMABLE, 1000))
        self.assertEqual((cartridge.kind, cartridge.full_stock_quantity), (SupplyItem.Kind.REAGENT, 100))

    def test_create_item_with_kind_and_full_stock(self):
        self.client.post(
            reverse("item_create"),
            {"name": "Strep A kit", "unit": "tests", "kind": "test_kit", "full_stock_quantity": 50},
        )
        item = SupplyItem.objects.get(name="Strep A kit")
        self.assertEqual((item.kind, item.full_stock_quantity), (SupplyItem.Kind.TEST_KIT, 50))

    def test_kind_and_full_stock_are_optional(self):
        self.client.post(reverse("item_create"), {"name": "Gauze", "unit": "pads"})
        item = SupplyItem.objects.get(name="Gauze")
        self.assertEqual((item.kind, item.full_stock_quantity), (SupplyItem.Kind.CONSUMABLE, None))

    def test_full_stock_must_be_at_least_one(self):
        response = self.client.post(
            reverse("item_create"), {"name": "Gauze", "unit": "pads", "full_stock_quantity": 0}
        )
        self.assertIn("full_stock_quantity", response.context["form"].errors)


class LowStockTests(TestCase):
    """SXFT-102"""

    def setUp(self):
        SupplyItem.objects.update(full_stock_quantity=None)
        self.item = alert_item(full=100)

    def low_names(self):
        return [item.name for item in low_stock_items()]

    def test_under_20_percent_is_low(self):
        alert_lot(self.item, 19)
        self.assertEqual(self.low_names(), ["Urine cup"])
        self.assertEqual(low_stock_items()[0].on_hand, 19)

    def test_exactly_20_percent_is_not_low(self):
        alert_lot(self.item, 20)
        self.assertEqual(self.low_names(), [])

    def test_no_stock_at_all_is_low(self):
        self.assertEqual(self.low_names(), ["Urine cup"])

    def test_expired_lots_do_not_count(self):
        alert_lot(self.item, 10, lot_number="GOOD")
        alert_lot(self.item, 90, days_left=-1, lot_number="OLD")
        self.assertEqual(self.low_names(), ["Urine cup"])

    def test_item_without_full_stock_is_skipped(self):
        self.item.full_stock_quantity = None
        self.item.save()
        self.assertEqual(self.low_names(), [])

    def test_removed_item_is_skipped(self):
        self.item.deactivate()
        self.assertEqual(self.low_names(), [])


class ExpiringLotTests(TestCase):
    """SXFT-102"""

    def setUp(self):
        self.item = alert_item()

    def test_within_30_days_is_included_and_31_is_not(self):
        alert_lot(self.item, 5, days_left=30, lot_number="SOON")
        alert_lot(self.item, 5, days_left=31, lot_number="LATER")
        self.assertEqual([lot.lot_number for lot in expiring_lots()], ["SOON"])
        self.assertEqual(expiring_lots()[0].days_left, 30)

    def test_expired_lot_with_units_is_included(self):
        alert_lot(self.item, 5, days_left=-3, lot_number="OLD")
        self.assertEqual(expiring_lots()[0].days_left, -3)

    def test_empty_lot_is_skipped(self):
        alert_lot(self.item, 0, days_left=5)
        self.assertEqual(expiring_lots(), [])


class AlertPanelTests(TestCase):
    """SXFT-103"""

    def setUp(self):
        self.client.force_login(alert_user("manager"))
        SupplyItem.objects.update(full_stock_quantity=None)

    def test_panel_shows_low_item_and_expiring_lot(self):
        item = alert_item(full=100)
        alert_lot(item, 5, days_left=10, lot_number="CUP-9")
        response = self.client.get(reverse("item_list"))
        self.assertContains(response, "Inventory alerts")
        self.assertContains(response, "5 of 100 cups")
        self.assertContains(response, "lot CUP-9")
        self.assertContains(response, "10 days left")
        self.assertContains(response, reverse("reorder_create", args=[item.pk]))

    def test_no_panel_when_nothing_to_alert(self):
        alert_lot(alert_item(full=100), 100)
        self.assertNotContains(self.client.get(reverse("item_list")), "Inventory alerts")

    def test_item_with_open_reorder_shows_reordered(self):
        item = alert_item(full=100)
        Reorder.objects.create(item=item, quantity=50, placed_by=alert_user("other"))
        response = self.client.get(reverse("item_list"))
        self.assertContains(response, "Reordered")
        self.assertNotContains(response, reverse("reorder_create", args=[item.pk]))


class ReorderTests(TestCase):
    """SXFT-105"""

    def setUp(self):
        self.manager = alert_user("manager")
        self.client.force_login(self.manager)
        self.item = alert_item(full=100)
        alert_lot(self.item, 10, lot_number="OLD-1")

    def place(self, quantity=90):
        self.client.post(reverse("reorder_create", args=[self.item.pk]), {"quantity": quantity})
        return Reorder.objects.get(item=self.item)

    def test_form_suggests_refilling_to_full_stock(self):
        response = self.client.get(reverse("reorder_create", args=[self.item.pk]))
        self.assertEqual(response.context["form"].initial["quantity"], 90)

    def test_place_reorder(self):
        response = self.client.post(reverse("reorder_create", args=[self.item.pk]), {"quantity": 90})
        self.assertRedirects(response, reverse("reorder_list"))
        reorder = Reorder.objects.get(item=self.item)
        self.assertEqual((reorder.quantity, reorder.placed_by, reorder.is_open), (90, self.manager, True))
        self.assertEqual(ActivityLog.objects.get(action="reorder_placed").details, "Urine cup: 90 cups")

    def test_reorder_needs_at_least_one_unit(self):
        response = self.client.post(reverse("reorder_create", args=[self.item.pk]), {"quantity": 0})
        self.assertIn("quantity", response.context["form"].errors)
        self.assertFalse(Reorder.objects.exists())

    def test_receive_adds_a_lot_and_closes_the_reorder(self):
        reorder = self.place()
        response = self.client.post(
            reverse("reorder_receive", args=[reorder.pk]),
            {"lot_number": "new-2", "quantity": 90, "expiry_date": TODAY + timedelta(days=200)},
        )
        self.assertRedirects(response, reverse("item_detail", args=[self.item.pk]))
        reorder.refresh_from_db()
        self.assertFalse(reorder.is_open)
        self.assertEqual((reorder.lot.lot_number, reorder.lot.received_by), ("NEW-2", self.manager))
        self.assertEqual(on_hand(self.item), 100)
        self.assertNotIn(self.item, low_stock_items())
        self.assertTrue(ActivityLog.objects.filter(action="stock_received").exists())
        self.assertTrue(ActivityLog.objects.filter(action="reorder_received").exists())

    def test_cannot_receive_the_same_reorder_twice(self):
        reorder = self.place()
        data = {"lot_number": "NEW-2", "quantity": 90, "expiry_date": TODAY + timedelta(days=200)}
        self.client.post(reverse("reorder_receive", args=[reorder.pk]), data)
        response = self.client.post(reverse("reorder_receive", args=[reorder.pk]), data)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.item.lots.count(), 2)

    def test_receive_rejects_an_expired_delivery(self):
        reorder = self.place()
        response = self.client.post(
            reverse("reorder_receive", args=[reorder.pk]),
            {"lot_number": "NEW-2", "quantity": 90, "expiry_date": TODAY - timedelta(days=1)},
        )
        self.assertEqual(response.status_code, 200)
        reorder.refresh_from_db()
        self.assertTrue(reorder.is_open)

    def test_reorder_list_shows_open_and_received(self):
        self.place()
        response = self.client.get(reverse("reorder_list"))
        self.assertContains(response, "Mark received")
        self.assertContains(response, "90 cups")

    def test_only_the_lab_manager_can_reorder(self):
        reorder = self.place()
        self.client.force_login(alert_user("tech", role=User.Role.TECHNICIAN))
        for url in (
            reverse("reorder_create", args=[self.item.pk]),
            reverse("reorder_list"),
            reverse("reorder_receive", args=[reorder.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)


class AlertSummaryEmailTests(TestCase):
    """SXFT-121: email the lab managers a summary of the inventory alerts."""

    def setUp(self):
        self.manager = User.objects.create_user(
            username="manager", email="manager@lab.test", role=User.Role.LAB_MANAGER, must_change_password=False
        )
        # Only the items made in each test should alert.
        SupplyItem.objects.update(full_stock_quantity=None)

    def test_summary_lists_low_stock_and_expiring_lots(self):
        item = alert_item(full=100)
        alert_lot(item, 5, days_left=10, lot_number="CUP-9")
        alert_lot(alert_item(name="Gloves", full=100), 50, days_left=-2, lot_number="OLD-1")
        summary = alert_summary()
        self.assertIn("Low stock (under 20% of full stock):", summary)
        self.assertIn("- Urine cup: 5 of 100 cups", summary)
        self.assertIn("Urine cup lot CUP-9: 5 cups", summary)
        self.assertIn("(10 days left)", summary)
        self.assertIn("Gloves lot OLD-1: 50 cups", summary)
        self.assertIn("(expired)", summary)

    def test_summary_shows_open_reorder(self):
        item = alert_item(full=100)
        Reorder.objects.create(item=item, quantity=50, placed_by=self.manager)
        self.assertIn("(reordered ", alert_summary())

    def test_summary_is_empty_without_alerts(self):
        alert_lot(alert_item(full=100), 100)
        self.assertEqual(alert_summary(), "")

    def test_email_goes_to_lab_managers_and_is_logged(self):
        alert_lot(alert_item(full=100), 5)
        sent = email_alert_summary(user=self.manager)
        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["manager@lab.test"])
        self.assertEqual(mail.outbox[0].subject, "CLMS inventory alerts")
        self.assertIn("Urine cup: 5 of 100 cups", mail.outbox[0].body)
        entry = ActivityLog.objects.get(action="alert_summary_emailed")
        self.assertEqual(entry.user, self.manager)
        self.assertEqual(entry.details, "1 low stock, 0 expiring, to 1 manager(s)")

    def test_nothing_sent_without_alerts(self):
        self.assertEqual(email_alert_summary(), 0)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(ActivityLog.objects.filter(action="alert_summary_emailed").exists())

    def test_nothing_logged_when_no_manager_has_an_email(self):
        User.objects.filter(pk=self.manager.pk).update(email="")
        alert_lot(alert_item(full=100), 5)
        self.assertEqual(email_alert_summary(), 0)
        self.assertFalse(ActivityLog.objects.filter(action="alert_summary_emailed").exists())

    def test_command_sends_the_summary(self):
        alert_lot(alert_item(full=100), 5)
        out = StringIO()
        call_command("email_inventory_alerts", stdout=out)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("emailed to 1 lab manager(s)", out.getvalue())

    def test_command_says_when_there_is_nothing_to_send(self):
        out = StringIO()
        call_command("email_inventory_alerts", stdout=out)
        self.assertEqual(mail.outbox, [])
        self.assertIn("No inventory alerts", out.getvalue())

    def test_manager_button_sends_the_summary(self):
        alert_lot(alert_item(full=100), 5)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("item_list")), "Email alert summary")
        response = self.client.post(reverse("alerts_email"))
        self.assertRedirects(response, reverse("item_list"))
        self.assertEqual(len(mail.outbox), 1)

    def test_button_is_manager_only_and_post_only(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("alerts_email")).status_code, 405)
        self.client.force_login(alert_user("tech", role=User.Role.TECHNICIAN))
        self.assertEqual(self.client.post(reverse("alerts_email")).status_code, 403)
        self.assertEqual(mail.outbox, [])

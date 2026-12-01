from datetime import date, datetime
from decimal import Decimal

from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from billing.models import Purchase
from billing.tests import make_user
from core.models import LabInfo, User
from inventory.models import StockLot, StockMovement, SupplyItem, TestSupply
from inventory.stock import record_movement, use_supplies
from lab.models import PANEL_MODELS, TestOrder, TestType
from lab.tests import make_order


def at(month, day, hour=12):
    """An aware datetime in 2026 in the current time zone."""
    return datetime(2026, month, day, hour, tzinfo=timezone.get_current_timezone())


class FinancialReportTests(TestCase):
    """SXFT-123 L1: purchases in a date range, totalled by payment type."""

    url = reverse("financial_report")

    def setUp(self):
        self.client.force_login(make_user(User.Role.LAB_MANAGER))
        self.cashier = make_user(User.Role.CASHIER)

    def pay(self, amount, payment_type, when):
        purchase = Purchase.objects.create(
            order=make_order(["BMP"]), amount=Decimal(amount), payment_type=payment_type, cashier=self.cashier
        )
        Purchase.objects.filter(pk=purchase.pk).update(created_at=when)

    def test_totals_cover_both_end_days_and_nothing_outside(self):
        self.pay("10.00", Purchase.PaymentType.CASH, at(11, 1, 0))
        self.pay("20.50", Purchase.PaymentType.CASH, at(11, 30, 23))
        self.pay("1200.00", Purchase.PaymentType.CREDIT, at(11, 15))
        self.pay("99.00", Purchase.PaymentType.DEBIT, at(10, 31, 23))
        self.pay("99.00", Purchase.PaymentType.DEBIT, at(12, 1, 0))

        response = self.client.get(self.url, {"start": "2026-11-01", "end": "2026-11-30"})

        self.assertEqual(
            response.context["summary"],
            [("Cash", 2, Decimal("30.50")), ("Debit card", 0, Decimal("0")), ("Credit card", 1, Decimal("1200.00"))],
        )
        self.assertEqual(response.context["grand"], {"count": 3, "total": Decimal("1230.50")})
        self.assertContains(response, "$1,200.00")

    def test_start_after_end_is_rejected_and_shows_no_figures(self):
        response = self.client.get(self.url, {"start": "2026-11-30", "end": "2026-11-01"})
        self.assertContains(response, "The start date must be on or before the end date.")
        self.assertNotIn("summary", response.context)

    def test_only_the_lab_manager_can_open_it(self):
        for role in (User.Role.TECHNICIAN, User.Role.CASHIER):
            with self.subTest(role=role):
                self.client.force_login(make_user(role, username=f"{role}-viewer"))
                self.assertEqual(self.client.get(self.url).status_code, 403)


class RemovalLedgerTests(TestCase):
    """SXFT-124 L2: a removal records the usable units it retired, once."""

    def test_removal_counts_only_usable_units_and_is_recorded_once(self):
        manager = make_user(User.Role.LAB_MANAGER)
        self.client.force_login(manager)
        cups = SupplyItem.objects.create(name="Urine cup", unit="cups")
        for number, quantity, expiry in (("OK", 5, date(2099, 1, 1)), ("OLD", 4, date(2000, 1, 1))):
            StockLot.objects.create(item=cups, lot_number=number, quantity=quantity, expiry_date=expiry, received_by=manager)
        url = reverse("item_remove", args=[cups.pk])

        self.client.post(url, {"reason": "Discontinued"})
        self.assertEqual(self.client.post(url, {"reason": "Discontinued"}).status_code, 404)

        self.assertEqual(list(StockMovement.objects.values_list("kind", "change")), [("removed", -5)])


class InventoryReportTests(TestCase):
    """SXFT-124 L2: stock levels today, plus movements in a date range."""

    url = reverse("inventory_report")

    def setUp(self):
        self.manager = make_user(User.Role.LAB_MANAGER)
        self.client.force_login(self.manager)
        self.cups = SupplyItem.objects.create(name="Urine cup", unit="cups", full_stock_quantity=10)

    def move(self, kind, change, when, note=""):
        movement = record_movement(kind, self.cups, change, user=self.manager, note=note)
        StockMovement.objects.filter(pk=movement.pk).update(created_at=when)

    def report(self):
        return self.client.get(self.url, {"start": "2026-11-01", "end": "2026-11-30"}).context

    def test_usage_totals_by_kind_in_range_and_removals_listed_apart(self):
        Kind = StockMovement.Kind
        self.move(Kind.RECEIVED, 30, at(11, 1, 0))
        self.move(Kind.USED, -4, at(11, 10))
        self.move(Kind.USED, -2, at(11, 30, 23))
        self.move(Kind.ADJUSTED, -1, at(11, 12))
        self.move(Kind.REMOVED, -23, at(11, 20), note="Supplier discontinued")
        self.move(Kind.USED, -50, at(10, 31, 23))

        context = self.report()

        row = context["usage"].get()
        self.assertEqual(
            (row["received"], row["used"], row["adjusted"], row["net"]), (30, -6, -1, 23)
        )
        removal = context["removals"].get()
        self.assertEqual((removal.units, removal.note), (23, "Supplier discontinued"))

    def flags(self):
        return next(item.flags for item in self.report()["items"] if item.pk == self.cups.pk)

    def test_low_flag_follows_the_lab_info_percent(self):
        StockLot.objects.create(
            item=self.cups, lot_number="L1", quantity=4, expiry_date=date(2099, 1, 1), received_by=self.manager
        )
        LabInfo.objects.create(name="Lab", address="1 Main", phone="520-555-0101", hours="9-5", low_stock_percent=20)
        self.assertEqual(self.flags(), [])

        LabInfo.objects.update(low_stock_percent=50)
        self.assertEqual(self.flags(), ["Low"])


class StockLedgerTests(TestCase):
    """SXFT-124 L2: every stock change the app makes lands in the ledger the report reads."""

    def setUp(self):
        self.manager = make_user(User.Role.LAB_MANAGER)
        self.client.force_login(self.manager)
        self.cups = SupplyItem.objects.create(name="Urine cup", unit="cups", full_stock_quantity=10)

    def ledger(self):
        return list(StockMovement.objects.order_by("pk").values_list("kind", "change"))

    def test_receive_use_adjust_collect_and_remove_are_recorded(self):
        self.client.post(
            reverse("lot_receive", args=[self.cups.pk]),
            {"lot_number": "L1", "quantity": 10, "expiry_date": "2099-01-01"},
        )
        lot = StockLot.objects.get()
        self.client.post(reverse("lot_use", args=[lot.pk]), {"units_used": 3, "note": "spill"})
        self.client.post(
            reverse("lot_update", args=[lot.pk]), {"lot_number": "L1", "quantity": 5, "expiry_date": "2099-01-01"}
        )
        TestSupply.objects.create(test_type=TestType.objects.get(code="BMP"), item=self.cups, quantity=2)
        with transaction.atomic():
            use_supplies("BMP")
        self.client.post(reverse("item_remove", args=[self.cups.pk]), {"reason": "Supplier discontinued"})

        self.assertEqual(
            self.ledger(), [("received", 10), ("used", -3), ("adjusted", -2), ("used", -2), ("removed", -3)]
        )


class OperationalReportTests(TestCase):
    """SXFT-125 L3: turnaround and tests run, by the date each result was saved."""

    url = reverse("operational_report")

    def setUp(self):
        self.amy = User.objects.create_user(
            username="amy", first_name="Amy", last_name="Lee", role=User.Role.TECHNICIAN, must_change_password=False
        )
        self.bo = make_user(User.Role.TECHNICIAN, username="bo")
        self.client.force_login(self.amy)

    def result(self, code, tech, ordered, saved):
        order = make_order([code])
        TestOrder.objects.filter(pk=order.pk).update(created_at=ordered)
        values = {
            "BMP": {"glucose": 90, "sodium": 140, "potassium": 4},
            "CBC": {"wbc": 6, "hemoglobin": 14, "platelets": 250},
            "LIPID": {"total_cholesterol": 180, "hdl": 50, "ldl": 100, "triglycerides": 120},
        }[code]
        model = PANEL_MODELS[code]
        result = model.objects.create(order=order, performed_by=tech, measured_at=saved, **values)
        model.objects.filter(pk=result.pk).update(received_at=saved)

    def test_turnaround_machines_and_technicians_in_range(self):
        self.result("BMP", self.amy, at(11, 1, 8), at(11, 1, 10))
        self.result("BMP", self.amy, at(11, 29, 12), at(11, 30, 23))
        self.result("CBC", self.bo, at(11, 2, 9), at(11, 2, 10))
        self.result("LIPID", self.bo, at(10, 30, 0), at(10, 31, 23))

        context = self.client.get(self.url, {"start": "2026-11-01", "end": "2026-11-30"}).context

        self.assertEqual(
            context["turnaround"], [("BMP", 2, 18.5, 35.0), ("CBC", 1, 1.0, 1.0), ("LIPID", 0, None, None)]
        )
        self.assertEqual(
            context["machines"],
            [("Chemistry", [("BMP", 2), ("LIPID", 0)], 2), ("Hematology", [("CBC", 1)], 1)],
        )
        self.assertEqual(context["technicians"], [("Amy Lee", [2, 0, 0], 2), ("Emily Johnson", [0, 1, 0], 1)])

    def test_technician_sees_only_the_operational_report(self):
        index = self.client.get(reverse("report_index"))
        self.assertEqual([title for title, *_ in index.context["reports"]], ["Operational report"])
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.get(reverse("inventory_report")).status_code, 403)

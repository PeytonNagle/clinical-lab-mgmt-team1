from datetime import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from billing.models import Purchase
from billing.tests import make_user
from core.models import User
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
                self.assertEqual(self.client.get(reverse("report_index")).status_code, 403)

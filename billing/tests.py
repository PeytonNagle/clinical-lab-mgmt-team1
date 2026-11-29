from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from core.models import ActivityLog, LabInfo, STAFF_ROLES, User
from lab.tests import make_order

from .models import Purchase


def make_user(role, username=None):
    return User.objects.create_user(
        username=username or f"{role}-user", first_name="Emily", last_name="Johnson",
        role=role, must_change_password=False,
    )


class PurchaseModelTests(TestCase):
    """SXFT-110 J1: one payment per order, always more than zero."""

    def setUp(self):
        self.cashier = make_user(User.Role.CASHIER)
        self.order = make_order(["BMP"])

    def pay(self, amount="45.00", order=None):
        return Purchase.objects.create(
            order=order or self.order, amount=Decimal(amount),
            payment_type=Purchase.PaymentType.CASH, cashier=self.cashier,
        )

    def test_purchase_saves_with_its_order_and_cashier(self):
        purchase = self.pay()
        self.assertEqual(self.order.purchase, purchase)
        self.assertEqual(purchase.cashier, self.cashier)
        self.assertIsNotNone(purchase.created_at)

    def test_an_order_can_only_be_paid_once(self):
        self.pay()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.pay()

    def test_amount_must_be_more_than_zero_in_the_database(self):
        for amount in ("0", "-5.00"):
            with self.subTest(amount=amount), self.assertRaises(IntegrityError), transaction.atomic():
                self.pay(amount, order=make_order(["CBC"]))


class CheckoutViewTests(TestCase):
    """SXFT-111 J2 and SXFT-113 J4: a cashier takes payment for an order, and it is logged."""

    def setUp(self):
        self.cashier = make_user(User.Role.CASHIER)
        self.client.force_login(self.cashier)
        self.order = make_order(["BMP", "LIPID"])
        self.url = reverse("checkout", args=[self.order.pk])

    def post(self, amount="85.50", payment_type=Purchase.PaymentType.DEBIT):
        return self.client.post(self.url, {"amount": amount, "payment_type": payment_type})

    def test_page_shows_the_order(self):
        response = self.client.get(self.url)
        self.assertContains(response, f"Check out order #{self.order.pk}")
        self.assertContains(response, "Basic metabolic panel")
        self.assertContains(response, "Debit card")

    def test_payment_is_saved_and_shows_the_receipt(self):
        response = self.post()
        purchase = Purchase.objects.get()
        self.assertRedirects(response, reverse("receipt", args=[purchase.pk]))
        self.assertEqual(purchase.order, self.order)
        self.assertEqual(purchase.amount, Decimal("85.50"))
        self.assertEqual(purchase.payment_type, Purchase.PaymentType.DEBIT)
        self.assertEqual(purchase.cashier, self.cashier)

    def test_payment_is_logged_on_the_patients_activity(self):
        self.post(payment_type=Purchase.PaymentType.CASH)
        purchase = Purchase.objects.get()
        entry = ActivityLog.objects.get(action="purchase_made")
        self.assertEqual((entry.user, entry.patient), (self.cashier, self.order.patient))
        self.assertEqual(entry.details, f"Receipt #{purchase.pk}: order #{self.order.pk}, $85.50, Cash")

    def test_every_payment_type_is_accepted(self):
        for payment_type in Purchase.PaymentType.values:
            with self.subTest(payment_type=payment_type):
                order = make_order(["CBC"])
                self.client.post(reverse("checkout", args=[order.pk]), {"amount": "20", "payment_type": payment_type})
                self.assertEqual(order.purchase.payment_type, payment_type)

    def test_amount_must_be_more_than_zero(self):
        for amount in ("0", "-1", "0.00", "abc", ""):
            with self.subTest(amount=amount):
                response = self.post(amount=amount)
                self.assertIn("amount", response.context["form"].errors)
        self.assertFalse(Purchase.objects.exists())

    def test_payment_type_is_required(self):
        response = self.client.post(self.url, {"amount": "10"})
        self.assertIn("payment_type", response.context["form"].errors)
        self.assertFalse(Purchase.objects.exists())

    def test_a_paid_order_goes_to_its_receipt_instead_of_paying_twice(self):
        self.post()
        purchase = Purchase.objects.get()
        for response in (self.client.get(self.url), self.post(amount="1.00")):
            self.assertRedirects(response, reverse("receipt", args=[purchase.pk]))
        self.assertEqual(Purchase.objects.count(), 1)
        self.assertEqual(Purchase.objects.get().amount, Decimal("85.50"))

    def test_unknown_order_is_404(self):
        self.assertEqual(self.client.get(reverse("checkout", args=[9999])).status_code, 404)

    def test_order_page_shows_check_out_then_receipt(self):
        order_url = reverse("order_detail", args=[self.order.pk])
        self.assertContains(self.client.get(order_url), self.url)
        self.post()
        response = self.client.get(order_url)
        self.assertNotContains(response, self.url)
        self.assertContains(response, reverse("receipt", args=[Purchase.objects.get().pk]))


class ReceiptViewTests(TestCase):
    """SXFT-112 J3: a printable receipt with the lab's details and a signature line."""

    def setUp(self):
        self.cashier = make_user(User.Role.CASHIER)
        self.order = make_order(["CBC"])
        self.purchase = Purchase.objects.create(
            order=self.order, amount=Decimal("32.00"),
            payment_type=Purchase.PaymentType.CREDIT, cashier=self.cashier,
        )
        self.url = reverse("receipt", args=[self.purchase.pk])

    def test_receipt_shows_lab_payment_and_signature_line(self):
        LabInfo(name="Desert Clinical Lab", address="100 Main St\nTucson, AZ", phone="520-555-0199",
                hours="Mon–Fri 7am–5pm").save()
        self.client.force_login(self.cashier)
        response = self.client.get(self.url)
        for text in ("Desert Clinical Lab", "100 Main St", "520-555-0199", f"Receipt #{self.purchase.pk}",
                     "Complete blood count", "Credit card", "$32.00", "Emily Johnson", "Patient signature",
                     "window.print()"):
            with self.subTest(text=text):
                self.assertContains(response, text)

    def test_receipt_works_before_lab_info_is_set(self):
        self.client.force_login(self.cashier)
        self.assertContains(self.client.get(self.url), "Lab details aren't set yet.")

    def test_cashier_and_lab_manager_can_open_it(self):
        for role in (User.Role.CASHIER, User.Role.LAB_MANAGER):
            with self.subTest(role=role):
                self.client.force_login(make_user(role, username=f"viewer-{role}"))
                self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_unknown_receipt_is_404(self):
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("receipt", args=[9999])).status_code, 404)


class BillingRoleAccessTests(TestCase):
    """SXFT-113 J4: only cashiers take payment; only cashiers and the lab manager see receipts."""

    def setUp(self):
        self.order = make_order(["BMP"])
        paid = make_order(["CBC"])
        purchase = Purchase.objects.create(
            order=paid, amount=Decimal("10"), payment_type=Purchase.PaymentType.CASH,
            cashier=make_user(User.Role.CASHIER, username="taker"),
        )
        self.checkout_url = reverse("checkout", args=[self.order.pk])
        self.receipt_url = reverse("receipt", args=[purchase.pk])

    def test_other_roles_cannot_take_payment(self):
        for role in (set(STAFF_ROLES) | {User.Role.PATIENT}) - {User.Role.CASHIER}:
            with self.subTest(role=role):
                self.client.force_login(make_user(role))
                self.assertEqual(self.client.get(self.checkout_url).status_code, 403)
                self.client.post(self.checkout_url, {"amount": "5", "payment_type": "cash"})
        self.assertFalse(Purchase.objects.filter(order=self.order).exists())

    def test_other_roles_cannot_open_receipts(self):
        for role in (set(STAFF_ROLES) | {User.Role.PATIENT}) - {User.Role.CASHIER, User.Role.LAB_MANAGER}:
            with self.subTest(role=role):
                self.client.force_login(make_user(role))
                self.assertEqual(self.client.get(self.receipt_url).status_code, 403)

    def test_logged_out_user_is_sent_to_login(self):
        response = self.client.get(self.checkout_url)
        self.assertRedirects(response, f"{reverse('login')}?next={self.checkout_url}", fetch_redirect_response=False)

    def test_check_out_button_shows_only_to_cashiers(self):
        order_url = reverse("order_detail", args=[self.order.pk])
        self.client.force_login(make_user(User.Role.TECHNICIAN))
        self.assertNotContains(self.client.get(order_url), self.checkout_url)

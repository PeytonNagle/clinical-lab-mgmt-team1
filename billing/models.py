from django.conf import settings
from django.db import models
from django.db.models import Q


class Purchase(models.Model):
    """Payment for one test order, taken by a cashier (spec 6.6). Its id is the receipt number."""

    # How the patient paid. Each entry is (value stored in DB, label shown to people).
    class PaymentType(models.TextChoices):
        CASH = "cash", "Cash"
        DEBIT = "debit", "Debit card"
        CREDIT = "credit", "Credit card"

    # One payment per order. PROTECT: an order with a payment on file can't be hard-deleted.
    order = models.OneToOneField("lab.TestOrder", on_delete=models.PROTECT, related_name="purchase")

    # Amount paid in dollars, entered by the cashier. Must be more than zero.
    amount = models.DecimalField(max_digits=8, decimal_places=2)

    # One of the PaymentType choices above.
    payment_type = models.CharField(max_length=10, choices=PaymentType.choices)

    # Cashier who took the payment. PROTECT keeps that record when an account is removed.
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchases")

    # Set once when the payment is taken (the receipt's date and time).
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="purchase_amount_positive"),
        ]

    def __str__(self):
        return f"Receipt {self.pk}: ${self.amount} for order {self.order_id}"

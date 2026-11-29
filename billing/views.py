from django.contrib import messages
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render

from core.decorators import role_required
from core.models import LabInfo, User
from core.utils import log_event
from lab.models import TestOrder

from .forms import CheckoutForm
from .models import Purchase

# 6.6: cashiers take payment. The lab manager can also open receipts, e.g. to reprint one.
CAN_VIEW_RECEIPTS = (User.Role.CASHIER, User.Role.LAB_MANAGER)


@role_required(User.Role.CASHIER)
def checkout(request, order_id):
    """Take payment for an order, then show its receipt. An order is paid once."""
    order = get_object_or_404(
        TestOrder.objects.select_related("patient").prefetch_related("tests"), pk=order_id
    )
    paid = Purchase.objects.filter(order=order).first()
    if paid:
        messages.info(request, f"Order #{order.pk} is already paid.")
        return redirect("receipt", paid.pk)

    form = CheckoutForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        purchase = form.save(commit=False)
        purchase.order = order
        purchase.cashier = request.user
        try:
            with transaction.atomic():
                purchase.save()
        except IntegrityError:
            # Someone else paid this order between the check above and now, e.g. a double click.
            messages.info(request, f"Order #{order.pk} is already paid.")
            return redirect("receipt", order.purchase.pk)
        log_event(
            request.user,
            "purchase_made",
            patient=order.patient,
            details=f"Receipt #{purchase.pk}: order #{order.pk}, ${purchase.amount}, "
            f"{purchase.get_payment_type_display()}",
        )
        messages.success(request, f"Payment of ${purchase.amount} recorded.")
        return redirect("receipt", purchase.pk)
    return render(request, "billing/checkout.html", {"order": order, "form": form})


@role_required(*CAN_VIEW_RECEIPTS)
def receipt(request, pk):
    """Printable receipt with the lab's details and a signature line."""
    purchase = get_object_or_404(
        Purchase.objects.select_related("order__patient", "cashier").prefetch_related("order__tests"), pk=pk
    )
    return render(request, "billing/receipt.html", {"purchase": purchase, "order": purchase.order, "lab": LabInfo.load()})

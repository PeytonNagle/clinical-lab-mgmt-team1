"""Reorders (SXFT-24)."""

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render

from core.utils import log_event

from .forms import ReceiveLotForm, ReorderForm
from .models import Reorder, StockMovement, SupplyItem
from .stock import on_hand, record_movement
from .views import manager_only


@manager_only
def reorder_create(request, pk):
    """Place a reorder, suggesting enough to refill to full stock."""
    item = get_object_or_404(SupplyItem, pk=pk, is_active=True)
    initial = {}
    if item.full_stock_quantity:
        initial["quantity"] = max(item.full_stock_quantity - on_hand(item), 1)
    form = ReorderForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        reorder = form.save(commit=False)
        reorder.item = item
        reorder.placed_by = request.user
        reorder.save()
        log_event(request.user, "reorder_placed", details=f"{item}: {reorder.quantity} {item.unit}")
        messages.success(request, f"Reorder placed for {reorder.quantity} {item.unit} of {item}.")
        return redirect("reorder_list")
    return render(request, "inventory/form.html", {"form": form, "title": f"Reorder {item}", "item": item})


@manager_only
def reorder_list(request):
    """Open reorders and the latest received ones."""
    reorders = Reorder.objects.select_related("item", "placed_by", "lot__received_by")
    return render(
        request,
        "inventory/reorder_list.html",
        {
            "open_reorders": reorders.filter(lot__isnull=True, item__is_active=True),
            "received_reorders": reorders.filter(lot__isnull=False).order_by("-lot__received_at")[:20],
        },
    )


@manager_only
def reorder_receive(request, pk):
    """Mark a reorder received, which adds a new lot."""
    open_reorders = Reorder.objects.select_related("item").filter(lot__isnull=True, item__is_active=True)
    reorder = get_object_or_404(open_reorders, pk=pk)
    form = ReceiveLotForm(request.POST or None, initial={"quantity": reorder.quantity})
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            # Lock so it can't be received twice.
            reorder = get_object_or_404(open_reorders.select_for_update(of=("self",)), pk=pk)
            item = reorder.item
            lot = form.save(commit=False)
            lot.item = item
            lot.received_by = request.user
            lot.save()
            record_movement(StockMovement.Kind.RECEIVED, item, lot.quantity, lot=lot, user=request.user)
            reorder.lot = lot
            reorder.save(update_fields=["lot"])
            log_event(
                request.user,
                "stock_received",
                details=f"{item}: lot {lot.lot_number}, {lot.quantity} {item.unit}, expires {lot.expiry_date:%Y-%m-%d}",
            )
            log_event(request.user, "reorder_received", details=f"{item}: reorder {reorder.pk}, lot {lot.lot_number}")
        messages.success(request, f"Received {lot.quantity} {item.unit} of {item}.")
        return redirect("item_detail", item.pk)
    return render(
        request,
        "inventory/form.html",
        {"form": form, "title": f"Receive reorder of {reorder.item}", "item": reorder.item},
    )

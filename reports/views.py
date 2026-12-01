from decimal import Decimal

from django.db.models import Count, F, Min, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import render
from django.utils import timezone

from billing.models import Purchase
from core.decorators import role_required
from core.models import User
from inventory.alerts import expiring_lots, low_stock_items, low_stock_percent
from inventory.models import StockMovement, SupplyItem

from .forms import DateRangeForm

# Spec 6.5.2–6.5.4: the manager pulls financial and inventory reports.
REPORTS = [
    ("Financial report", "financial_report", "Purchases and totals by payment type", (User.Role.LAB_MANAGER,)),
    ("Inventory report", "inventory_report", "Stock levels, usage and removals", (User.Role.LAB_MANAGER,)),
]


@role_required(*{role for *_, roles in REPORTS for role in roles})
def report_index(request):
    """The reports this user's role can open."""
    reports = [(title, url, blurb) for title, url, blurb, roles in REPORTS if request.user.role in roles]
    return render(request, "reports/index.html", {"reports": reports})


@role_required(User.Role.LAB_MANAGER)
def financial_report(request):
    """Purchases in the range, with a count and total per payment type."""
    form = DateRangeForm(request.GET)
    context = {"form": form, "title": "Financial report"}
    if form.is_valid():
        start, end = form.bounds()
        purchases = Purchase.objects.filter(created_at__gte=start, created_at__lt=end)
        by_type = {
            row["payment_type"]: row
            for row in purchases.order_by().values("payment_type").annotate(count=Count("pk"), total=Sum("amount"))
        }
        context["summary"] = [
            (label, by_type.get(value, {}).get("count", 0), by_type.get(value, {}).get("total") or Decimal("0"))
            for value, label in Purchase.PaymentType.choices
        ]
        context["grand"] = purchases.aggregate(count=Count("pk"), total=Sum("amount"))
        context["purchases"] = purchases.select_related("order__patient", "cashier")
    return render(request, "reports/financial.html", context)


def _stock_levels():
    """Active items as of today, flagged with the same rules as the inventory alert panel."""
    today = timezone.localdate()
    low = {item.pk for item in low_stock_items(today)}
    expiring = {lot.item_id for lot in expiring_lots(today)}
    items = list(SupplyItem.objects.filter(is_active=True).annotate(
        on_hand=Coalesce(Sum("lots__quantity", filter=Q(lots__quantity__gt=0, lots__expiry_date__gte=today)), 0),
        nearest_expiry=Min("lots__expiry_date", filter=Q(lots__quantity__gt=0)),
    ))
    for item in items:
        item.percent = round(item.on_hand * 100 / item.full_stock_quantity) if item.full_stock_quantity else None
        item.flags = [flag for flag, on in (("Low", item.pk in low), ("Expiring", item.pk in expiring)) if on]
    return items


def _usage(movements):
    """Received, used and adjusted units per item. Removals are listed on their own, so they aren't in net."""
    by_kind = lambda kind: Coalesce(Sum("change", filter=Q(kind=kind)), 0)
    return (
        movements.exclude(kind=StockMovement.Kind.REMOVED)
        .order_by("item__name")
        .values("item_id", "item__name", "item__unit")
        .annotate(
            received=by_kind(StockMovement.Kind.RECEIVED),
            used=by_kind(StockMovement.Kind.USED),
            adjusted=by_kind(StockMovement.Kind.ADJUSTED),
            net=Sum("change"),
        )
    )


@role_required(User.Role.LAB_MANAGER)
def inventory_report(request):
    """Today's stock levels, plus what was received, used, adjusted and removed in the range."""
    form = DateRangeForm(request.GET)
    context = {"form": form, "title": "Inventory report"}
    if form.is_valid():
        start, end = form.bounds()
        movements = StockMovement.objects.filter(created_at__gte=start, created_at__lt=end)
        context.update(
            items=_stock_levels(),
            low_percent=low_stock_percent(),
            usage=_usage(movements),
            removals=movements.filter(kind=StockMovement.Kind.REMOVED)
            .select_related("item", "user")
            .annotate(units=-F("change")),
        )
    return render(request, "reports/inventory.html", context)

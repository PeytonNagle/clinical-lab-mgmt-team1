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
from lab.models import PANEL_MODELS

from .forms import DateRangeForm

# Spec 6.5.2–6.5.4: the manager pulls financial and inventory reports; technicians pull operational ones.
REPORTS = [
    ("Financial report", "financial_report", "Purchases and totals by payment type", (User.Role.LAB_MANAGER,)),
    ("Inventory report", "inventory_report", "Stock levels, usage and removals", (User.Role.LAB_MANAGER,)),
    (
        "Operational report", "operational_report", "Turnaround time and tests run per analyzer and technician",
        (User.Role.TECHNICIAN, User.Role.LAB_MANAGER),
    ),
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


ANALYZER_FOR_TEST = {"BMP": "Chemistry", "LIPID": "Chemistry", "CBC": "Hematology"}


def _results(start, end):
    """(test code, technician, hours from order placed to result saved) per result saved in the range."""
    rows = []
    for code, model in PANEL_MODELS.items():
        results = model.objects.filter(received_at__gte=start, received_at__lt=end).select_related("order", "performed_by")
        for result in results:
            hours = (result.received_at - result.order.created_at).total_seconds() / 3600
            rows.append((code, result.performed_by, hours))
    return rows


def _turnaround(rows):
    table = []
    for code in PANEL_MODELS:
        hours = [h for c, _, h in rows if c == code]
        if hours:
            table.append((code, len(hours), round(sum(hours) / len(hours), 1), round(max(hours), 1)))
        else:
            table.append((code, 0, None, None))
    return table


def _machines(rows):
    """[(analyzer, [(test code, count)], total)], one entry per analyzer."""
    analyzers = {}
    for code in PANEL_MODELS:
        count = sum(1 for c, *_ in rows if c == code)
        analyzers.setdefault(ANALYZER_FOR_TEST[code], []).append((code, count))
    return [(name, tests, sum(n for _, n in tests)) for name, tests in sorted(analyzers.items())]


def _technicians(rows):
    """[(technician name, [count per test code], total)], busiest first. Grouped by account, not name."""
    counts, users = {}, {}
    for code, tech, _ in rows:
        users[tech.pk] = tech
        counts.setdefault(tech.pk, dict.fromkeys(PANEL_MODELS, 0))[code] += 1
    table = [
        (users[pk].get_full_name() or users[pk].username, list(by_code.values()), sum(by_code.values()))
        for pk, by_code in counts.items()
    ]
    return sorted(table, key=lambda row: (-row[2], row[0]))


@role_required(User.Role.TECHNICIAN, User.Role.LAB_MANAGER)
def operational_report(request):
    """Turnaround per test, tests run per analyzer, and tests run per technician, by result-saved date."""
    form = DateRangeForm(request.GET)
    context = {"form": form, "title": "Operational report", "codes": list(PANEL_MODELS)}
    if form.is_valid():
        rows = _results(*form.bounds())
        context.update(
            has_results=bool(rows), turnaround=_turnaround(rows), machines=_machines(rows), technicians=_technicians(rows)
        )
    return render(request, "reports/operational.html", context)

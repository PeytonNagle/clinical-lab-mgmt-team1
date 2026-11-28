"""Low-stock and expiry alerts (SXFT-24)."""

from datetime import timedelta

from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Reorder, StockLot, SupplyItem

LOW_STOCK_PERCENT = 20

EXPIRY_WARNING_DAYS = 30


def low_stock_items(today=None):
    """Active items under 20% of full stock. Expired lots don't count."""
    today = today or timezone.localdate()
    usable = Q(lots__quantity__gt=0, lots__expiry_date__gte=today)
    items = SupplyItem.objects.filter(is_active=True, full_stock_quantity__isnull=False).annotate(
        on_hand=Coalesce(Sum("lots__quantity", filter=usable), 0)
    )
    low = [item for item in items if item.on_hand * 100 < item.full_stock_quantity * LOW_STOCK_PERCENT]

    open_reorders = {}
    for reorder in Reorder.objects.filter(item__in=low, lot__isnull=True).order_by("placed_at"):
        open_reorders.setdefault(reorder.item_id, reorder)
    for item in low:
        item.open_reorder = open_reorders.get(item.pk)
    return sorted(low, key=lambda item: item.on_hand / item.full_stock_quantity)


def expiring_lots(today=None):
    """Lots with units left that expire within 30 days or already expired."""
    today = today or timezone.localdate()
    lots = StockLot.objects.select_related("item").filter(
        item__is_active=True,
        quantity__gt=0,
        expiry_date__lte=today + timedelta(days=EXPIRY_WARNING_DAYS),
    )
    lots = list(lots)
    for lot in lots:
        lot.days_left = (lot.expiry_date - today).days
    return lots


def inventory_alerts(today=None):
    """Data for the alert panel."""
    today = today or timezone.localdate()
    return {
        "low_stock": low_stock_items(today),
        "expiring": expiring_lots(today),
        "low_percent": LOW_STOCK_PERCENT,
        "warning_days": EXPIRY_WARNING_DAYS,
    }

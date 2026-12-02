"""Low-stock and expiry alerts (SXFT-24)."""

from datetime import timedelta

from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from core.models import LabInfo
from core.utils import log_event, notify_lab_managers

from .models import Reorder, StockLot, SupplyItem

DEFAULT_LOW_STOCK_PERCENT = 20

EXPIRY_WARNING_DAYS = 30


def low_stock_percent():
    """The manager's low-stock percent from Lab info, or 20 before Lab info is set."""
    info = LabInfo.load()
    return info.low_stock_percent if info else DEFAULT_LOW_STOCK_PERCENT


def low_stock_items(today=None):
    """Active items under the low-stock percent of full stock. Expired lots don't count."""
    today = today or timezone.localdate()
    percent = low_stock_percent()
    usable = Q(lots__quantity__gt=0, lots__expiry_date__gte=today)
    items = SupplyItem.objects.filter(is_active=True, full_stock_quantity__isnull=False).annotate(
        on_hand=Coalesce(Sum("lots__quantity", filter=usable), 0)
    )
    low = [item for item in items if item.on_hand * 100 < item.full_stock_quantity * percent]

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
        "low_percent": low_stock_percent(),
        "warning_days": EXPIRY_WARNING_DAYS,
    }


def alert_summary(today=None):
    """The alerts as plain text for an email. Empty when there is nothing to report."""
    alerts = inventory_alerts(today)
    lines = []
    if alerts["low_stock"]:
        lines.append(f"Low stock (under {alerts['low_percent']}% of full stock):")
        for item in alerts["low_stock"]:
            line = f"- {item}: {item.on_hand} of {item.full_stock_quantity} {item.unit}"
            if item.open_reorder:
                line += f" (reordered {item.open_reorder.placed_at:%Y-%m-%d})"
            lines.append(line)
    if alerts["expiring"]:
        if lines:
            lines.append("")
        lines.append(f"Expired or expiring within {alerts['warning_days']} days:")
        for lot in alerts["expiring"]:
            if lot.days_left < 0:
                when = "expired"
            elif lot.days_left == 0:
                when = "expires today"
            else:
                when = f"{lot.days_left} day{'s' if lot.days_left != 1 else ''} left"
            lines.append(
                f"- {lot.item} lot {lot.lot_number}: {lot.quantity} {lot.item.unit}, "
                f"expires {lot.expiry_date:%Y-%m-%d} ({when})"
            )
    return "\n".join(lines)


def email_alert_summary(today=None, user=None):
    """Email the alert summary to every lab manager (SXFT-121). Return how many were emailed.

    Sends nothing when there are no alerts. A sent summary goes in the activity log.
    """
    summary = alert_summary(today)
    if not summary:
        return 0
    body = summary + "\n\nOpen the Inventory page in CLMS to reorder.\n"
    sent = notify_lab_managers("CLMS inventory alerts", body)
    if sent:
        alerts = inventory_alerts(today)
        log_event(
            user,
            "alert_summary_emailed",
            details=f"{len(alerts['low_stock'])} low stock, {len(alerts['expiring'])} expiring, to {sent} manager(s)",
        )
    return sent

from django import template

from ..models import FLAG_LABELS, TestOrder

register = template.Library()

# Bootstrap badge color for each order status.
STATUS_COLORS = {
    TestOrder.Status.PENDING: "warning",
    TestOrder.Status.COMPLETED: "info",
    TestOrder.Status.TECH_VALIDATED: "primary",
    TestOrder.Status.VALIDATED: "success",
}


@register.filter
def flag_label(flag):
    """'HH' -> 'Critical high', 'L' -> 'Low', '' -> 'Normal'."""
    return FLAG_LABELS.get(flag, "")


@register.filter
def flag_row_class(flag):
    """Table row color: red for critical, yellow for low or high, none for normal."""
    if flag in ("LL", "HH"):
        return "table-danger"
    if flag:
        return "table-warning"
    return ""


@register.filter
def status_color(status):
    return STATUS_COLORS.get(status, "secondary")

from django import template

from ..alerts import inventory_alerts

register = template.Library()


@register.inclusion_tag("inventory/_alert_panel.html")
def alert_panel():
    return inventory_alerts()

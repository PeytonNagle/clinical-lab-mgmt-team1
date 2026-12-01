from decimal import Decimal

from django.db.models import Count, Sum
from django.shortcuts import render

from billing.models import Purchase
from core.decorators import role_required
from core.models import User

from .forms import DateRangeForm

# Spec 6.5.2–6.5.4: the manager pulls financial and inventory reports.
REPORTS = [
    ("Financial report", "financial_report", "Purchases and totals by payment type", (User.Role.LAB_MANAGER,)),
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

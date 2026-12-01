from django.urls import path

from . import views

urlpatterns = [
    path("reports/", views.report_index, name="report_index"),
    path("reports/financial/", views.financial_report, name="financial_report"),
    path("reports/inventory/", views.inventory_report, name="inventory_report"),
    path("reports/operational/", views.operational_report, name="operational_report"),
]

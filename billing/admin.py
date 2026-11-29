from django.contrib import admin

from .models import Purchase


@admin.register(Purchase)
class PurchaseAdmin(admin.ModelAdmin):
    list_display = ("id", "order", "amount", "payment_type", "cashier", "created_at")
    list_filter = ("payment_type",)
    search_fields = ("order__id", "order__patient__last_name", "order__patient__first_name")
    readonly_fields = ("created_at",)

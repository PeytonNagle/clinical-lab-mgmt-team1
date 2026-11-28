from django import forms
from django.utils import timezone

from lab.forms import add_bootstrap_classes

from .models import Reorder, StockLot, SupplyItem

# Browser date picker; format must be YYYY-MM-DD for it to show the saved value.
DATE_WIDGET = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")


class SupplyItemForm(forms.ModelForm):
    """Add or edit a supply item. is_active is left out: removing an item has its own page."""

    class Meta:
        model = SupplyItem
        fields = ["name", "unit", "kind", "full_stock_quantity"]
        help_texts = {
            "unit": "What one unit of stock is, e.g. tubes or tests.",
            "full_stock_quantity": "Units on a full shelf. Under 20% of this shows a low-stock alert. Leave empty for no alert.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)
        self.fields["kind"].required = False
        self.fields["full_stock_quantity"].widget.attrs["min"] = 1

    def clean_kind(self):
        return self.cleaned_data["kind"] or SupplyItem.Kind.CONSUMABLE

    def clean_full_stock_quantity(self):
        full = self.cleaned_data["full_stock_quantity"]
        if full is not None and full < 1:
            raise forms.ValidationError("Full stock must be at least 1, or left empty.")
        return full

    def clean_name(self):
        # Checked here because the form leaves out is_active, so Django skips the model's unique constraint.
        name = self.cleaned_data["name"].strip()
        taken = SupplyItem.objects.filter(name__iexact=name, is_active=True).exclude(pk=self.instance.pk)
        if taken.exists():
            raise forms.ValidationError("A supply with this name already exists.")
        return name


class SupplyItemRemoveForm(forms.Form):
    """Why a supply item is being removed. Saved in the activity log."""

    # Spaces are trimmed before the length check, so "    " doesn't count as a reason.
    reason = forms.CharField(
        min_length=5,
        max_length=255,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. discontinued"}),
    )


class ReceiveLotForm(forms.ModelForm):
    """Log a delivery: a new lot for one item. The view sets the item and who received it."""

    class Meta:
        model = StockLot
        fields = ["lot_number", "quantity", "expiry_date"]
        widgets = {"expiry_date": DATE_WIDGET}
        labels = {"quantity": "Quantity received"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)
        self.fields["quantity"].widget.attrs["min"] = 1

    def clean_lot_number(self):
        return self.cleaned_data["lot_number"].strip().upper()

    def clean_quantity(self):
        quantity = self.cleaned_data["quantity"]
        if quantity < 1:
            raise forms.ValidationError("A delivery must have at least 1 unit.")
        return quantity

    def clean_expiry_date(self):
        expiry = self.cleaned_data["expiry_date"]
        if expiry < timezone.localdate():
            raise forms.ValidationError("This lot has already expired. Don't add it to stock.")
        return expiry


class StockLotForm(forms.ModelForm):
    """Correct a lot after a stock count, e.g. a broken tube or a typo in the expiry date."""

    class Meta:
        model = StockLot
        fields = ["lot_number", "quantity", "expiry_date"]
        widgets = {"expiry_date": DATE_WIDGET}
        labels = {"quantity": "Quantity left"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)

    def clean_lot_number(self):
        return self.cleaned_data["lot_number"].strip().upper()


class UseStockForm(forms.Form):
    """Take units out of one lot for use outside imported results, e.g. QC, spills or breakage."""

    units_used = forms.IntegerField(min_value=1, label="Units used")
    note = forms.CharField(max_length=200, required=False, label="Note", help_text="Optional, e.g. QC run or spill.")

    def __init__(self, *args, lot, **kwargs):
        super().__init__(*args, **kwargs)
        self.lot = lot
        add_bootstrap_classes(self)

    def clean_units_used(self):
        units = self.cleaned_data["units_used"]
        if units > self.lot.quantity:
            raise forms.ValidationError(f"This lot only has {self.lot.quantity} {self.lot.item.unit} left.")
        return units

    def clean_note(self):
        return self.cleaned_data["note"].strip()


class ReorderForm(forms.ModelForm):
    """Place a reorder. The view sets the item and user."""

    class Meta:
        model = Reorder
        fields = ["quantity"]
        labels = {"quantity": "Units to order"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)
        self.fields["quantity"].widget.attrs["min"] = 1

    def clean_quantity(self):
        quantity = self.cleaned_data["quantity"]
        if quantity < 1:
            raise forms.ValidationError("Order at least 1 unit.")
        return quantity

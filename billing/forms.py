from decimal import Decimal

from django import forms

from lab.forms import add_bootstrap_classes

from .models import Purchase


class CheckoutForm(forms.ModelForm):
    """Take payment for an order. The view sets the order and the cashier."""

    class Meta:
        model = Purchase
        fields = ["amount", "payment_type"]
        widgets = {"payment_type": forms.RadioSelect(attrs={"class": "form-check-input"})}
        labels = {"amount": "Amount ($)"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_bootstrap_classes(self)
        # Radio buttons have no "---------" choice; the model field has no default, so one must be picked.
        self.fields["payment_type"].choices = Purchase.PaymentType.choices
        self.fields["amount"].widget.attrs.update({"min": "0.01", "step": "0.01"})

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount < Decimal("0.01"):
            raise forms.ValidationError("The amount must be more than $0.00.")
        return amount

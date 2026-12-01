from datetime import datetime, time, timedelta

from django import forms
from django.utils import timezone

from lab.forms import add_bootstrap_classes

DEFAULT_DAYS = 30


class DateRangeForm(forms.Form):
    """Report date range, both days included. With no dates given it covers the last 30 days."""

    start = forms.DateField(label="Start date", widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="End date", widget=forms.DateInput(attrs={"type": "date"}))

    def __init__(self, data=None):
        if not data or not ({"start", "end"} & set(data)):
            today = timezone.localdate()
            data = {"start": today - timedelta(days=DEFAULT_DAYS - 1), "end": today}
        super().__init__(data)
        add_bootstrap_classes(self)

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start"), cleaned.get("end")
        if start and end and start > end:
            raise forms.ValidationError("The start date must be on or before the end date.")
        return cleaned

    def bounds(self):
        """(first moment of the start day, first moment after the end day), for created_at__gte / __lt."""
        tz = timezone.get_current_timezone()
        start = datetime.combine(self.cleaned_data["start"], time.min, tz)
        end = datetime.combine(self.cleaned_data["end"] + timedelta(days=1), time.min, tz)
        return start, end

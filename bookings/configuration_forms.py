from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.utils import timezone

from bookings.models import BlockedDate, Booking, Service
from tenants.configuration_forms import ServiceConfigurationForm


class SafeBlockedDateForm(forms.ModelForm):
    class Meta:
        model = BlockedDate
        fields = "__all__"

    def clean(self):
        data = super().clean()
        tenant = data.get("tenant")
        day = data.get("date")

        if not tenant or not day:
            return data

        if self.instance.pk and self.instance.tenant_id != tenant.pk:
            self.add_error(
                "tenant",
                "The business cannot be reassigned.",
            )
            return data

        zone = ZoneInfo(tenant.timezone)

        start = datetime.combine(day, datetime.min.time(), tzinfo=zone)
        end = datetime.combine(
            day + timedelta(days=1),
            datetime.min.time(),
            tzinfo=zone,
        )

        bookings = Booking.objects.filter(
            tenant=tenant,
            status=Booking.Status.CONFIRMED,
            scheduled_start__lt=end,
            scheduled_end__gt=max(start, timezone.now()),
        )

        if bookings.exists():
            self.add_error(
                "date",
                "Confirmed appointments exist. " "Use the emergency closure workflow.",
            )

        return data


class SafeServiceForm(ServiceConfigurationForm):
    class Meta:
        model = Service
        fields = "__all__"

    def clean(self):
        data = super().clean()
        tenant = data.get("tenant")

        if self.instance.pk and tenant and tenant.pk != self.instance.tenant_id:
            self.add_error(
                "tenant",
                "The business cannot be reassigned.",
            )

        return data

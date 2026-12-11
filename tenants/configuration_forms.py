import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from bookings.models import Booking, Service
from integrations.tools.availability import _working_hours_for_date
from tenants.models import Tenant


class TenantConfigurationForm(forms.ModelForm):
    class Meta:
        model = Tenant
        fields = "__all__"

    def clean_timezone(self):
        value = self.cleaned_data["timezone"]
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValidationError("Select a valid IANA timezone.")
        return value

    def clean_working_hours(self):
        value = self.cleaned_data["working_hours"]

        if not isinstance(value, dict):
            raise ValidationError("Working hours must be an object.")

        monday = date(2026, 1, 5)
        valid_keys = set()

        for offset in range(7):
            day = monday + timedelta(days=offset)
            short = day.strftime("%a").lower()
            full = day.strftime("%A").lower()
            valid_keys.update((short, full))

        normalized = {}

        exceptions = value.get("exceptions", {})

        if not isinstance(exceptions, dict):
            raise ValidationError("Exceptions must be an object.")

        for date_key, intervals in exceptions.items():
            try:
                day = date.fromisoformat(date_key)

                if day.isoformat() != date_key:
                    raise ValueError("Invalid date format")

                if not isinstance(intervals, list):
                    raise ValueError("Invalid intervals")

                _working_hours_for_date(
                    {day.strftime("%a").lower(): intervals},
                    day,
                )
            except (ValueError, TypeError, AttributeError):
                raise ValidationError(
                    "Invalid schedule exception: %(day)s",
                    params={"day": date_key},
                )

        for key, hours in value.items():
            if key == "exceptions":
                continue
            key = str(key).lower()

            if key not in valid_keys or key in normalized:
                raise ValidationError("Invalid or duplicate weekday.")

            normalized[key] = hours

        try:
            for offset in range(7):
                day = monday + timedelta(days=offset)
                short = day.strftime("%a").lower()
                full = day.strftime("%A").lower()

                if short in normalized and full in normalized:
                    raise ValueError("Duplicate weekday")

                _working_hours_for_date(normalized, day)

        except (ValueError, TypeError, AttributeError):
            raise ValidationError("Use valid, non-overlapping opening intervals.")

        if exceptions:
            normalized["exceptions"] = exceptions

        return normalized

    def clean(self):
        data = super().clean()

        if not self.instance.pk:
            return data

        hours = data.get("working_hours")
        zone_name = data.get("timezone")

        if hours is None or not zone_name:
            return data

        if hours == self.instance.working_hours and zone_name == self.instance.timezone:
            return data

        zone = ZoneInfo(zone_name)

        from integrations.tools.availability import DEFAULT_WORKING_HOURS

        effective_hours = hours or DEFAULT_WORKING_HOURS
        exceptions = effective_hours.get("exceptions", {})

        affected = []

        bookings = Booking.objects.filter(
            tenant_id=self.instance.pk,
            status=Booking.Status.CONFIRMED,
            scheduled_end__gt=timezone.now(),
        ).order_by("scheduled_start")

        for booking in bookings:
            start = booking.scheduled_start.astimezone(zone)
            end = booking.scheduled_end.astimezone(zone)
            day = start.date()

            if day.isoformat() in exceptions:
                schedule = {day.strftime("%a").lower(): exceptions[day.isoformat()]}
            else:
                schedule = effective_hours

            windows = _working_hours_for_date(schedule, day)

            fits = start.date() == end.date() and any(
                opening <= start.time() and end.time() <= closing
                for opening, closing in windows
            )

            if not fits:
                affected.append(f"#{booking.pk} " f"{start:%Y-%m-%d %H:%M}")

        if affected:
            self.add_error(
                "working_hours",
                "Schedule change affects "
                f"{len(affected)} confirmed appointment(s): "
                + ", ".join(affected[:20])
                + ". Resolve these appointments before saving.",
            )

        return data

    def clean_default_slot_duration_minutes(self):
        value = self.cleaned_data["default_slot_duration_minutes"]

        if value <= 0:
            raise ValidationError("Duration must be positive.")

        return value


class ServiceConfigurationForm(forms.ModelForm):
    class Meta:
        model = Service
        fields = "__all__"

    def clean_duration_minutes(self):
        value = self.cleaned_data["duration_minutes"]

        if value <= 0:
            raise ValidationError("Duration must be positive.")

        return value

    def clean_currency(self):
        value = self.cleaned_data.get("currency", "").strip().upper()

        if value and not re.fullmatch(r"[A-Z]{3}", value):
            raise ValidationError("Use a three-letter currency code.")

        return value

    def clean(self):
        data = super().clean()
        price = data.get("price")
        currency = data.get("currency")

        if price is not None and price < 0:
            self.add_error("price", "Price cannot be negative.")

        if price is not None and not currency:
            self.add_error("currency", "Currency is required with a price.")

        if price is None and currency:
            self.add_error("price", "Price is required with a currency.")

        return data

"""Read-only customer booking lookups. All identity comes from the conversation."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from datetime import time as Time
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.utils import timezone
from django.utils.crypto import salted_hmac

from bookings.models import Booking
from integrations.calendar.base import CalendarProviderError, TimeSlot
from integrations.tools.availability import check_availability


@dataclass(frozen=True)
class Appointment:
    reference: str
    service: str
    start: datetime
    end: datetime
    status: str


@dataclass(frozen=True)
class Lookup:
    outcome: str
    bookings: tuple[Appointment, ...] = ()
    has_more: bool = False


def owned_bookings(*, tenant, end_user):
    if (
        not tenant.pk
        or not end_user.pk
        or end_user.tenant_id != tenant.pk
        or not tenant.is_active
    ):
        raise PermissionDenied
    return (
        Booking.objects.filter(tenant=tenant, end_user=end_user, tenant__is_active=True)
        .select_related("service")
        .order_by("scheduled_start", "pk")
    )


def next_booking(*, tenant, end_user):
    return (
        owned_bookings(tenant=tenant, end_user=end_user)
        .filter(status=Booking.Status.CONFIRMED, scheduled_start__gte=timezone.now())
        .first()
    )


def _appointment(booking, zone):
    key = f"{booking.tenant_id}/{booking.end_user_id}/{booking.pk}"
    service = booking.service
    return Appointment(
        salted_hmac("customer-booking", key, algorithm="sha256").hexdigest()[:24],
        service.name if service and service.tenant_id == booking.tenant_id else "",
        booking.scheduled_start.astimezone(zone),
        booking.scheduled_end.astimezone(zone),
        booking.status,
    )


def _date(value):
    parsed = Date.fromisoformat(value)
    if parsed.isoformat() != value or parsed == Date.max:
        raise ValueError("Invalid local date")
    return parsed


def _range(first, last, zone):
    return TimeSlot(
        datetime.combine(first, Time.min, zone),
        datetime.combine(last + timedelta(days=1), Time.min, zone),
    )


def get_customer_bookings(
    *, tenant, end_user, date=None, end_date=None, status=None, upcoming=False, page=1
):
    try:
        rows = owned_bookings(tenant=tenant, end_user=end_user)
        zone = ZoneInfo(tenant.timezone)
        if type(page) is not int or not 1 <= page <= 1000:
            return Lookup("invalid")
        if end_date and not date:
            return Lookup("invalid")
        if date:
            first, last = _date(date), _date(end_date or date)
            if not 0 <= (last - first).days <= 365:
                return Lookup("invalid")
            bounds = _range(first, last, zone)
            rows = rows.filter(
                scheduled_start__gte=bounds.start, scheduled_start__lt=bounds.end
            )
        if status:
            if status not in Booking.Status.values:
                return Lookup("invalid")
            rows = rows.filter(status=status)
        if upcoming:
            rows = rows.filter(
                status=Booking.Status.CONFIRMED, scheduled_start__gte=timezone.now()
            )
        offset = (page - 1) * 20
        rows = list(rows[offset : offset + 21])
        return Lookup(
            "found" if rows else "not_found",
            tuple(_appointment(b, zone) for b in rows[:20]),
            len(rows) > 20,
        )
    except (TypeError, ValueError, OverflowError):
        return Lookup("invalid")
    except DatabaseError:
        return Lookup("unavailable")


def get_booking_status(*, tenant, end_user, date=None, time=None, status=None):
    if time is None:
        result = get_customer_bookings(
            tenant=tenant, end_user=end_user, date=date, status=status
        )
        if len(result.bookings) > 1:
            return Lookup("ambiguous", result.bookings)
        return result
    try:
        rows = owned_bookings(tenant=tenant, end_user=end_user)
        zone = ZoneInfo(tenant.timezone)
        day, clock = _date(date), Time.fromisoformat(time)
        if clock.isoformat(timespec="minutes") != time or clock.tzinfo:
            return Lookup("invalid")
        local = datetime.combine(day, clock, zone)
        if local.utcoffset() != local.replace(fold=1).utcoffset():
            return Lookup("invalid")
        rows = rows.filter(scheduled_start=local)
        if status and status not in Booking.Status.values:
            return Lookup("invalid")
        rows = rows.filter(status=status) if status else rows
        matches = tuple(_appointment(b, zone) for b in rows[:20])
        confirmed = tuple(b for b in matches if b.status == Booking.Status.CONFIRMED)
        if confirmed:
            return Lookup("owned_confirmed", confirmed)
        if matches:
            return Lookup("ambiguous" if len(matches) > 1 else "found", matches)
        if status:
            return Lookup("not_found")
        slots = check_availability(tenant, _range(day, day, zone))
        available = any(
            slot.start.astimezone(UTC) == local.astimezone(UTC) for slot in slots
        )
        return Lookup("available" if available else "unavailable")
    except (ValueError, TypeError, OverflowError):
        return Lookup("invalid")
    except (DatabaseError, CalendarProviderError):
        return Lookup("lookup_failed")

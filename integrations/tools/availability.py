"""Availability tools for the conversational booking pipeline."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from bookings.models import BlockedDate, Booking, EmergencyClosure
from integrations.calendar.base import CalendarProviderError, TimeSlot
from integrations.calendar.registry import get_calendar_provider
from integrations.models import CalendarConnection

DEFAULT_WORKING_HOURS = {
    "mon": ["09:00", "17:00"],
    "tue": ["09:00", "17:00"],
    "wed": ["09:00", "17:00"],
    "thu": ["09:00", "17:00"],
    "fri": ["09:00", "17:00"],
}


def _to_tenant_timezone(value: datetime, tenant_timezone: ZoneInfo) -> datetime:
    """Return a datetime expressed in the tenant's timezone."""
    if value.tzinfo is None:
        return value.replace(tzinfo=tenant_timezone)

    return value.astimezone(tenant_timezone)


def _parse_working_time(value: str) -> time:
    """Parse a working-hours value such as '09:00'."""
    return datetime.strptime(value, "%H:%M").time()


def _working_hours_for_date(working_hours: dict, day: date):
    """Return the configured opening/closing pair for a local date."""
    normalized = {str(key).lower(): value for key, value in working_hours.items()}

    short_name = day.strftime("%a").lower()
    full_name = day.strftime("%A").lower()

    hours = normalized.get(short_name, normalized.get(full_name))

    if not hours:
        return []

    if (
        isinstance(hours, (list, tuple))
        and len(hours) == 2
        and all(isinstance(value, str) for value in hours)
    ):
        hours = [hours]

    if not isinstance(hours, (list, tuple)):
        raise ValueError("Invalid working hours")

    intervals = []

    for interval in hours:
        if not isinstance(interval, (list, tuple)) or len(interval) != 2:
            raise ValueError("Invalid working interval")

        opening = _parse_working_time(interval[0])
        closing = _parse_working_time(interval[1])

        if opening >= closing:
            raise ValueError("Invalid opening or closing time")

        intervals.append((opening, closing))

    intervals.sort()

    for previous, current in zip(intervals, intervals[1:]):
        if previous[1] > current[0]:
            raise ValueError("Overlapping working intervals")

    return intervals


def _merge_intervals(intervals):
    """Merge overlapping busy intervals into non-overlapping ranges."""
    if not intervals:
        return []

    intervals = sorted(intervals, key=lambda interval: interval[0])
    merged = [intervals[0]]

    for start, end in intervals[1:]:
        previous_start, previous_end = merged[-1]

        if start <= previous_end:
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))

    return merged


def external_busy(tenant, date_range):
    if tenant.calendar_provider == "internal":
        return []
    buffer = timedelta(minutes=tenant.booking_buffer_minutes)
    connection = (
        CalendarConnection.objects.filter(tenant=tenant)
        .select_related("tenant")
        .first()
    )
    if connection is None:
        if tenant.calendar_provider != "internal":
            raise CalendarProviderError(
                "Configured external calendar is not connected."
            )
        return []
    if (
        tenant.calendar_provider != "internal"
        and connection.provider != tenant.calendar_provider
    ):
        raise CalendarProviderError(
            "Configured external calendar provider does not match."
        )
    provider = get_calendar_provider(connection)
    if provider is None:
        if tenant.calendar_provider != "internal":
            raise CalendarProviderError(
                "Configured external calendar provider is unsupported."
            )
        return []
    return provider.get_busy_intervals(
        connection,
        TimeSlot(start=date_range.start - buffer, end=date_range.end + buffer),
    )


def compute_available_slots(
    tenant,
    service,
    date_range,
    not_before=None,
    *,
    exclude_booking_id=None,
    external_intervals=None,
) -> list[TimeSlot]:
    """Compute real appointment availability for a tenant and date range.

    The requested range is treated as half-open: [start, end).
    All calculations are performed in the tenant's configured timezone.
    """
    if date_range is None:
        raise ValueError("date_range is required")

    tenant_timezone = ZoneInfo(tenant.timezone)

    range_start = _to_tenant_timezone(date_range.start, tenant_timezone)
    range_end = _to_tenant_timezone(date_range.end, tenant_timezone)

    if range_end <= range_start:
        return []

    duration_minutes = (
        getattr(service, "duration_minutes", None)
        or tenant.default_slot_duration_minutes
    )
    duration = timedelta(minutes=duration_minutes)
    buffer = timedelta(minutes=tenant.booking_buffer_minutes)

    first_date = range_start.date()
    last_date = (range_end - timedelta(microseconds=1)).date()

    blocked_dates = set(
        BlockedDate.objects.filter(
            tenant=tenant,
            date__range=(first_date, last_date),
        ).values_list("date", flat=True)
    )

    bookings = Booking.objects.filter(
        tenant=tenant,
        status=Booking.Status.CONFIRMED,
        scheduled_start__lt=range_end + buffer,
        scheduled_end__gt=range_start - buffer,
    )
    if exclude_booking_id is not None:
        bookings = bookings.exclude(pk=exclude_booking_id)
    confirmed_bookings = list(bookings.order_by("scheduled_start"))

    external_busy_intervals = (
        external_busy(tenant, TimeSlot(range_start, range_end))
        if external_intervals is None
        else external_intervals
    )

    emergency_intervals = list(
        EmergencyClosure.objects.filter(
            tenant=tenant,
            reopened_at__isnull=True,
            interval_start__lt=range_end,
            interval_end__gt=range_start,
        ).values_list("interval_start", "interval_end")
    )
    available_slots = []
    working_hours = tenant.working_hours or DEFAULT_WORKING_HOURS
    current_date = first_date

    while current_date <= last_date:
        if current_date in blocked_dates:
            current_date += timedelta(days=1)
            continue

        exceptions = working_hours.get("exceptions", {})

        if current_date.isoformat() in exceptions:

            day_hours = exceptions[current_date.isoformat()]

            hours = _working_hours_for_date(
                {current_date.strftime("%a").lower(): day_hours},
                current_date,
            )

        else:

            hours = _working_hours_for_date(working_hours, current_date)

        for opening_time, closing_time in hours:
            window_start = datetime.combine(
                current_date,
                opening_time,
                tzinfo=tenant_timezone,
            )
            window_end = datetime.combine(
                current_date,
                closing_time,
                tzinfo=tenant_timezone,
            )

            if window_end <= window_start:
                continue

            window_start = max(window_start, range_start)
            window_end = min(window_end, range_end)

            if window_start >= window_end:
                continue

            busy_intervals = [
                (max(window_start, a), min(window_end, b))
                for a, b in emergency_intervals
                if a < window_end and b > window_start
            ]

            for booking in confirmed_bookings:
                booking_start = _to_tenant_timezone(
                    booking.scheduled_start,
                    tenant_timezone,
                )
                booking_end = _to_tenant_timezone(
                    booking.scheduled_end,
                    tenant_timezone,
                )

                busy_start = booking_start - buffer
                busy_end = booking_end + buffer

                if busy_start < window_end and busy_end > window_start:
                    busy_intervals.append(
                        (
                            max(busy_start, window_start),
                            min(busy_end, window_end),
                        )
                    )

            for external_interval in external_busy_intervals:
                external_start = _to_tenant_timezone(
                    external_interval.start,
                    tenant_timezone,
                )
                external_end = _to_tenant_timezone(
                    external_interval.end,
                    tenant_timezone,
                )

                busy_start = external_start - buffer
                busy_end = external_end + buffer

                if busy_start < window_end and busy_end > window_start:
                    busy_intervals.append(
                        (
                            max(busy_start, window_start),
                            min(busy_end, window_end),
                        )
                    )

            busy_intervals = _merge_intervals(busy_intervals)

            free_intervals = []
            free_start = window_start

            for busy_start, busy_end in busy_intervals:
                if free_start < busy_start:
                    free_intervals.append((free_start, busy_start))

                free_start = max(free_start, busy_end)

            if free_start < window_end:
                free_intervals.append((free_start, window_end))

            for interval_start, interval_end in free_intervals:
                slot_start = interval_start

                while slot_start + duration <= interval_end:
                    slot_end = slot_start + duration

                    available_slots.append(
                        TimeSlot(
                            start=slot_start,
                            end=slot_end,
                        )
                    )

                    slot_start = slot_end + buffer

        current_date += timedelta(days=1)
    if not_before is not None:
        minimum_start = _to_tenant_timezone(not_before, tenant_timezone)
        minimum_start += timedelta(
            minutes=getattr(tenant, "minimum_booking_notice_minutes", 0)
        )

        today = timezone.now().astimezone(tenant_timezone).date()

        allow_same_day = getattr(tenant, "allow_same_day_booking", True)
        horizon = getattr(tenant, "maximum_booking_horizon_days", 0)

        available_slots = [
            slot
            for slot in available_slots
            if slot.start >= minimum_start
            and (allow_same_day or slot.start.date() > today)
            and (not horizon or slot.start.date() <= today + timedelta(days=horizon))
        ]

    return available_slots


def check_availability(tenant, date_range, service=None) -> list[TimeSlot]:
    """Return future slots; propagate calendar lookup failures."""
    now = timezone.now()

    if date_range is None:
        tenant_timezone = ZoneInfo(tenant.timezone)
        local_now = now.astimezone(tenant_timezone)
        range_start = datetime.combine(
            local_now.date(),
            time.min,
            tzinfo=tenant_timezone,
        )
        date_range = TimeSlot(
            start=range_start,
            end=range_start + timedelta(days=7),
        )

    return compute_available_slots(
        tenant=tenant,
        service=service,
        date_range=date_range,
        not_before=now,
    )

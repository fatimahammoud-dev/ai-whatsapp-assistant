"""Booking creation tool used by the conversational agent pipeline."""

import logging

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from bookings.models import Booking
from integrations.calendar.registry import get_calendar_provider
from integrations.models import CalendarConnection
from integrations.tools.availability import compute_available_slots

logger = logging.getLogger(__name__)

SLOT_CONFLICT_CONSTRAINTS = {
    "exclude_overlapping_confirmed_bookings",
    "unique_confirmed_booking_start_per_tenant",
}

DEADLOCK_DETECTED_SQLSTATE = "40P01"


class SlotUnavailableError(Exception):
    """Raised when the requested booking slot is no longer available."""


def _constraint_name(exc: IntegrityError) -> str | None:
    """Return the database constraint responsible for an integrity error."""
    cause = exc.__cause__
    diagnostics = getattr(cause, "diag", None)
    return getattr(diagnostics, "constraint_name", None)


def _is_deadlock(exc: OperationalError) -> bool:
    """Return whether PostgreSQL aborted the operation because of a deadlock."""
    cause = exc.__cause__
    return getattr(cause, "sqlstate", None) == DEADLOCK_DETECTED_SQLSTATE


def _sync_external_calendar(booking, tenant, slot, service) -> None:
    """Add the confirmed internal booking to an external calendar when configured."""
    connection = (
        CalendarConnection.objects.filter(tenant=tenant)
        .select_related("tenant")
        .first()
    )

    if connection is None:
        return

    provider = get_calendar_provider(connection)

    if provider is None:
        return

    summary = service.name if service is not None else "Appointment"

    try:
        from integrations.calendar.google import GoogleCalendarProvider
        from integrations.calendar.outlook import OutlookCalendarProvider

        if isinstance(provider, (GoogleCalendarProvider, OutlookCalendarProvider)):
            external_event_id = provider.create_event(
                connection,
                slot,
                summary,
                idempotency_key=f"booking-{booking.pk}",
            )
        else:
            external_event_id = provider.create_event(
                connection,
                slot,
                summary,
            )
    except Exception:
        logger.error(
            "External calendar event creation failed " "booking_id=%s tenant_id=%s",
            booking.pk,
            tenant.pk,
        )
        return

    booking.external_event_id = external_event_id
    booking.save(update_fields=["external_event_id"])


def create_booking(tenant, end_user, slot, service) -> Booking:
    """Create and return a confirmed booking for the requested slot."""
    start_naive = timezone.is_naive(slot.start)
    end_naive = timezone.is_naive(slot.end)

    if start_naive != end_naive:
        raise ValueError("Booking slot timestamps must be timezone-aware.")

    if slot.end <= slot.start:
        raise ValueError("A booking slot must end after it starts.")

    if start_naive or end_naive:
        raise ValueError("Booking slot timestamps must be timezone-aware.")

    if end_user.tenant_id != tenant.pk:
        raise ValueError("End user does not belong to the tenant.")

    if service is not None and service.tenant_id != tenant.pk:
        raise ValueError("Service does not belong to the tenant.")

    if service is not None and not service.is_active:
        raise ValueError("Service is not active.")

    deadlock_retried = False

    while True:
        try:
            with transaction.atomic():
                locked_tenant = (
                    type(tenant).objects.select_for_update().get(pk=tenant.pk)
                )

                available_slots = compute_available_slots(
                    tenant=locked_tenant,
                    service=service,
                    date_range=slot,
                    not_before=timezone.now(),
                )

                if not any(
                    candidate.start == slot.start and candidate.end == slot.end
                    for candidate in available_slots
                ):
                    raise SlotUnavailableError(
                        "The requested booking slot is no longer available."
                    )

                booking = Booking.objects.create(
                    tenant=tenant,
                    end_user=end_user,
                    service=service,
                    scheduled_start=slot.start,
                    scheduled_end=slot.end,
                    status=Booking.Status.CONFIRMED,
                )

            break

        except IntegrityError as exc:
            if _constraint_name(exc) in SLOT_CONFLICT_CONSTRAINTS:
                raise SlotUnavailableError(
                    "The requested booking slot is no longer available."
                ) from exc

            raise

        except OperationalError as exc:
            if not deadlock_retried and _is_deadlock(exc):
                deadlock_retried = True
                continue

            raise

    def sync_after_commit():
        try:
            _sync_external_calendar(
                booking=booking,
                tenant=tenant,
                slot=slot,
                service=service,
            )
        except Exception:
            logger.error(
                "External calendar synchronization failed "
                "booking_id=%s tenant_id=%s",
                booking.pk,
                tenant.pk,
            )

    transaction.on_commit(sync_after_commit)

    return booking

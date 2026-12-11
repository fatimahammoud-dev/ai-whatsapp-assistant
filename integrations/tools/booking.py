"""Booking creation tool used by the conversational agent pipeline."""

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from bookings.models import Booking, Service
from integrations.tools.availability import compute_available_slots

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

                if not locked_tenant.is_active:
                    raise SlotUnavailableError("Business is inactive.")

                if service is not None:
                    service = (
                        Service.objects.select_for_update()
                        .filter(
                            pk=service.pk,
                            tenant=locked_tenant,
                            is_active=True,
                        )
                        .first()
                    )

                    if service is None:
                        raise SlotUnavailableError("Service is unavailable.")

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
                    service_name_at_booking=service.name if service else "",
                    price_at_booking=service.price if service else None,
                    currency_at_booking=service.currency if service else "",
                )

                # Legacy trusted callers use the same durable outbox as proposals.
                # No external event is created in this transaction or via an
                # ephemeral post-commit callback.
                from bookings.lifecycle import _snapshot
                from bookings.models import BookingChange, BookingOperation
                from integrations.calendar_sync import sync_binding

                after = _snapshot(booking)
                sync = (
                    "internal"
                    if locked_tenant.calendar_provider == "internal"
                    else "pending"
                )
                op = BookingOperation.objects.create(
                    tenant=locked_tenant,
                    end_user=end_user,
                    kind="create",
                    idempotency_key=f"legacy-create:{booking.pk}",
                    target=booking,
                    status="succeeded",
                    expires_at=timezone.now(),
                    payload={},
                    result={
                        "outcome": "created",
                        "booking_id": booking.pk,
                        **after,
                        "sync": sync,
                    },
                )
                BookingChange.objects.create(
                    operation=op,
                    booking=booking,
                    before={},
                    after=after,
                    provider=locked_tenant.calendar_provider,
                    sync_status=sync,
                    sync_available_at=timezone.now(),
                    **sync_binding(locked_tenant),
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

    return booking

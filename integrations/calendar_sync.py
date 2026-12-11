"""Durable, conservative calendar outbox backed by BookingChange.

The local booking is authoritative. A provider request is never sent until a
claim is persisted. Uncertain creation is never retried with a new identity.
"""

import hashlib
import logging
from datetime import datetime, timedelta
from urllib.error import HTTPError
from uuid import uuid4

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from bookings.models import Booking, BookingChange
from integrations.calendar.base import CalendarProviderError, TimeSlot
from integrations.calendar.registry import get_calendar_provider
from integrations.models import CalendarConnection
from tenants.models import Tenant

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=5)
DONE = ("internal", "succeeded", "superseded")


def sync_binding(tenant):
    """Capture the actual connection when the local operation is committed."""
    if tenant.calendar_provider == Tenant.CalendarProvider.INTERNAL:
        return {}
    connection = (
        CalendarConnection.objects.filter(
            tenant=tenant, provider=tenant.calendar_provider
        )
        .values("pk", "external_calendar_id")
        .first()
    )
    if connection is None:
        return {}
    return {
        "sync_connection_id": connection["pk"],
        "sync_calendar_id": connection["external_calendar_id"],
    }


def _finish(job, status, error="", *, event_id=None, delay=None):
    job.sync_status = status
    job.sync_error = error
    job.sync_claim = None
    job.sync_available_at = timezone.now() + delay if delay is not None else None
    fields = ["sync_status", "sync_error", "sync_claim", "sync_available_at"]
    if event_id is not None:
        job.sync_event_id = event_id
        fields.append("sync_event_id")
    job.save(update_fields=fields)
    return status


def _prior(job):
    return BookingChange.objects.filter(booking_id=job.booking_id, pk__lt=job.pk)


def _connection(job, booking):
    if (
        job.operation.tenant_id != booking.tenant_id
        or job.operation.end_user_id != booking.end_user_id
        or booking.end_user.tenant_id != booking.tenant_id
        or job.provider != booking.tenant.calendar_provider
        or not booking.tenant.is_active
        or not job.sync_connection_id
        or not job.sync_calendar_id
    ):
        return None
    return (
        CalendarConnection.objects.select_for_update()
        .filter(
            pk=job.sync_connection_id,
            tenant_id=booking.tenant_id,
            provider=job.provider,
            external_calendar_id=job.sync_calendar_id,
        )
        .first()
    )


def has_bound_event(booking, tenant):
    binding = sync_binding(tenant)
    return bool(
        binding
        and booking.external_event_id
        and BookingChange.objects.filter(
            booking=booking,
            provider=tenant.calendar_provider,
            sync_status="succeeded",
            sync_event_id=booking.external_event_id,
            **binding,
        ).exists()
    )


def _known_id(job, booking):
    """Only reuse an event whose original calendar is proven by the audit trail."""
    if not booking.external_event_id:
        return None
    if (
        _prior(job)
        .filter(
            sync_status="succeeded",
            sync_event_id=booking.external_event_id,
            provider=job.provider,
            sync_connection_id=job.sync_connection_id,
            sync_calendar_id=job.sync_calendar_id,
        )
        .exists()
    ):
        return booking.external_event_id
    return None


def _never_sent_create(job):
    if _prior(job).filter(sync_status="succeeded").exclude(sync_event_id="").exists():
        return False
    return any(
        not row.before and row.sync_attempts == 0
        for row in _prior(job).filter(
            sync_status="superseded",
            provider=job.provider,
            sync_connection_id=job.sync_connection_id,
            sync_calendar_id=job.sync_calendar_id,
        )
    )


@transaction.atomic
def claim(job_id):
    """Commit the send marker before HTTP. An abandoned marker is uncertain."""
    booking_id = (
        BookingChange.objects.filter(pk=job_id)
        .values_list("booking_id", flat=True)
        .first()
    )
    if booking_id is None:
        return None
    booking = Booking.objects.select_for_update().get(pk=booking_id)
    job = BookingChange.objects.select_for_update().get(pk=job_id)
    now = timezone.now()
    if job.sync_status not in ("pending", "retry", "sending", "unknown"):
        return None
    if job.sync_available_at is None or job.sync_available_at > now:
        return None
    if _prior(job).exclude(sync_status__in=DONE).exists():
        return None
    if job.sync_status == "sending":
        # A process may have died after sending, but before recording a result.
        _finish(job, "unknown", "abandoned_send", delay=timedelta(0))
        job.refresh_from_db()
    if job.sync_attempts >= MAX_ATTEMPTS:
        _finish(
            job,
            "unknown" if job.sync_status == "unknown" else "permanent_failed",
            "attempt_limit",
        )
        return None
    if (
        job.sync_status == "pending"
        and not job.sync_attempts
        and job.after.get("revision") != booking.revision
    ):
        # Only an operation definitely never submitted can be superseded here.
        if BookingChange.objects.filter(
            booking=booking, pk__gt=job.pk, after__revision=booking.revision
        ).exists():
            _finish(job, "superseded", "newer_revision")
        else:
            _finish(job, "permanent_failed", "untracked_revision")
        return None
    mode = "lookup" if job.sync_status == "unknown" else "send"
    token = uuid4()
    job.sync_status = "sending"
    job.sync_claim = token
    job.sync_attempts += 1
    job.sync_available_at = now + LEASE
    job.save(
        update_fields=[
            "sync_status",
            "sync_claim",
            "sync_attempts",
            "sync_available_at",
        ]
    )
    return token, mode


def _http_code(error):
    current = error
    for _ in range(6):
        if isinstance(current, HTTPError):
            return current.code
        current = getattr(current, "__cause__", None)
        if current is None:
            break
    return None


def _delay(job, error=None):
    seconds = min(900, 30 * 2 ** min(job.sync_attempts - 1, 5))
    cause = getattr(error, "__cause__", None)
    if isinstance(cause, HTTPError) and cause.headers:
        try:
            seconds = max(
                seconds, min(3600, int(cause.headers.get("Retry-After", "0")))
            )
        except (TypeError, ValueError):
            pass
    return timedelta(seconds=seconds)


def _error(job, exc, mode):
    code = _http_code(exc)
    if code in (401, 403):
        return _finish(job, "permanent_failed", "reconnect_required")
    if code == 429:
        if job.sync_attempts >= MAX_ATTEMPTS:
            return _finish(
                job, "unknown" if mode == "lookup" else "permanent_failed", "rate_limit"
            )
        return _finish(
            job,
            "unknown" if mode == "lookup" else "retry",
            "rate_limit",
            delay=_delay(job, exc),
        )
    if code == 404:
        # A missing calendar and a missing event are not equivalent. Do not
        # claim deletion or create a replacement without trustworthy evidence.
        return _finish(job, "unknown", "event_or_calendar_missing")
    if code is not None and 400 <= code < 500 and code != 409:
        return _finish(job, "permanent_failed", "provider_rejected")
    return _finish(
        job,
        "unknown",
        "uncertain_provider_result",
        delay=_delay(job) if job.sync_attempts < MAX_ATTEMPTS else None,
    )


def _create(provider, connection, slot, summary, key):
    try:
        return provider.create_event(
            connection, slot, summary, idempotency_key=key, retry_safe=False
        )
    except CalendarProviderError as exc:
        if _http_code(exc) != 401:
            raise
    provider.refresh_access_token(connection)
    return provider.create_event(
        connection, slot, summary, idempotency_key=key, retry_safe=False
    )


def _record_event(job, booking, connection, event_id):
    if not isinstance(event_id, str) or not event_id or len(event_id) > 255:
        raise CalendarProviderError("Invalid external event identity")
    booking.external_event_id = event_id
    booking.save(update_fields=["external_event_id"])
    CalendarConnection.objects.filter(pk=connection.pk).update(
        last_synced_at=timezone.now()
    )
    return _finish(job, "succeeded", event_id=event_id)


def _google_matches(event, slot, summary):
    try:
        start = datetime.fromisoformat(
            event["start"]["dateTime"].replace("Z", "+00:00")
        )
        end = datetime.fromisoformat(event["end"]["dateTime"].replace("Z", "+00:00"))
        return (
            event.get("status") != "cancelled"
            and event.get("summary") == summary
            and start == slot.start
            and end == slot.end
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


@transaction.atomic
def _execute(job_id, token, mode):
    booking_id = BookingChange.objects.values_list("booking_id", flat=True).get(
        pk=job_id
    )
    booking = Booking.objects.select_for_update().get(pk=booking_id)
    job = BookingChange.objects.select_for_update().get(pk=job_id)
    if (
        job.sync_status != "sending"
        or job.sync_claim != token
        or job.sync_available_at <= timezone.now()
    ):
        return None
    connection = _connection(job, booking)
    if connection is None:
        return _finish(job, "permanent_failed", "calendar_binding_requires_review")
    provider = get_calendar_provider(connection)
    if provider is None:
        return _finish(job, "permanent_failed", "unsupported_provider")
    # Do not apply a stale write. Unknown earlier operations must first be
    # reconciled; newer revisions remain queued until then.
    if mode == "send" and job.after.get("revision") != booking.revision:
        if not BookingChange.objects.filter(
            booking=booking, pk__gt=job.pk, after__revision=booking.revision
        ).exists():
            return _finish(job, "permanent_failed", "untracked_revision")
        if job.sync_attempts == 1:
            # The first claim never reached HTTP.
            job.sync_attempts = 0
            job.save(update_fields=["sync_attempts"])
        return _finish(job, "superseded", "newer_revision")
    cancelled = job.after.get("status") == Booking.Status.CANCELLED
    known = _known_id(job, booking)
    if booking.external_event_id and not known:
        return _finish(job, "unknown", "legacy_event_binding_requires_review")
    originated_here = not job.before or _never_sent_create(job)
    if not known and not originated_here:
        return _finish(job, "unknown", "event_identity_requires_review")
    key = f"booking-{booking.pk}"
    slot = TimeSlot(
        start=datetime.fromisoformat(job.after["start"]),
        end=datetime.fromisoformat(job.after["end"]),
    )
    # A generic summary avoids sending sensitive service names, customer
    # identities, medical notes or private closure reasons.
    summary = "Appointment"
    try:
        if mode == "lookup":
            if known:
                # Update/delete of a known ID is safe to retry only if it is
                # still the desired revision. An uncertain delete is not
                # declared complete on a 404.
                provider.get_event(connection, known)
                if job.after.get("revision") != booking.revision:
                    return _finish(job, "superseded", "newer_revision")
                return _finish(job, "retry", "known_event_verified", delay=timedelta(0))
            if cancelled or job.provider != Tenant.CalendarProvider.GOOGLE:
                return _finish(job, "unknown", "provider_identity_review_required")
            expected_id = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
            event = provider.get_event(connection, expected_id)
            if event.get("id") != expected_id or not _google_matches(
                event, slot, summary
            ):
                return _finish(job, "unknown", "event_identity_mismatch")
            return _record_event(job, booking, connection, expected_id)
        if cancelled:
            if known:
                provider.delete_event(connection, known)
                CalendarConnection.objects.filter(pk=connection.pk).update(
                    last_synced_at=timezone.now()
                )
            return _finish(job, "succeeded", event_id=known or "")
        if known:
            event_id = provider.update_event(connection, known, slot, summary)
            if event_id != known:
                raise CalendarProviderError("External event identity changed")
        else:
            event_id = _create(provider, connection, slot, summary, key)
        return _record_event(job, booking, connection, event_id)
    except CalendarProviderError as exc:
        return _error(job, exc, mode)


def process_change(job_id):
    claimed = claim(job_id)
    if claimed is None:
        return None
    return _execute(job_id, *claimed)


def reconcile_calendar_changes(limit=50):
    """Periodic polling recovers work even if Celery dispatch was unavailable."""
    earlier = BookingChange.objects.filter(
        booking_id=OuterRef("booking_id"), pk__lt=OuterRef("pk")
    ).exclude(sync_status__in=DONE)
    ids = list(
        BookingChange.objects.filter(
            sync_status__in=("pending", "retry", "sending", "unknown"),
            sync_available_at__lte=timezone.now(),
        )
        .annotate(blocked=Exists(earlier))
        .filter(blocked=False)
        .order_by("sync_available_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    for job_id in ids:
        try:
            process_change(job_id)
        except Exception:
            # The durable send marker survives unexpected worker failure.
            logger.error("Calendar synchronization interrupted change_id=%s", job_id)

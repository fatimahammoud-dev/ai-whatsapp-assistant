"""Lifecycle outbox tests; provider HTTP is mocked in every external case."""

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
from django.utils import timezone

from bookings.lifecycle import confirm_operation, propose_operation
from bookings.models import Booking, BookingChange, Service
from conversations.models import Conversation, EndUser
from integrations.calendar.base import CalendarProviderError
from integrations.calendar_sync import claim, process_change, reconcile_calendar_changes
from integrations.models import CalendarConnection
from tenants.models import Tenant


@pytest.fixture
def scenario(db, monkeypatch):
    now = datetime(2032, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    tenant = Tenant.objects.create(
        business_name="Sync test",
        vertical="other",
        timezone="UTC",
        working_hours={
            "mon": ["09:00", "17:00"],
            "tue": ["09:00", "17:00"],
            "wed": ["09:00", "17:00"],
            "thu": ["09:00", "17:00"],
            "fri": ["09:00", "17:00"],
            "sat": ["09:00", "17:00"],
            "sun": ["09:00", "17:00"],
        },
        calendar_provider="google",
    )
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000001")
    conversation = Conversation.objects.create(tenant=tenant, end_user=user)
    service = Service.objects.create(tenant=tenant, name="Session", duration_minutes=30)
    connection = CalendarConnection.objects.create(
        tenant=tenant,
        provider="google",
        external_calendar_id="test-calendar",
        access_token=b"fake-access",
        refresh_token=b"fake-refresh",
        token_expires_at=now + timedelta(hours=1),
    )
    provider = Mock()
    provider.create_event.return_value = "external-event"
    provider.update_event.return_value = "external-event"
    monkeypatch.setattr("bookings.lifecycle.external_busy", lambda *a, **k: [])
    monkeypatch.setattr(
        "integrations.calendar_sync.get_calendar_provider", lambda c: provider
    )
    return conversation, service, connection, provider


def create(scenario, key="create"):
    conversation, service, _, _ = scenario
    op = propose_operation(
        conversation,
        "create",
        key=key,
        service=service,
        start=datetime(2032, 1, 5, 9, tzinfo=UTC),
    )
    result = confirm_operation(conversation, op.pk)
    assert result["outcome"] == "created"
    return Booking.objects.get(pk=result["booking_id"]), BookingChange.objects.get(
        operation=op
    )


def cancel(scenario, booking):
    conversation = scenario[0]
    op = propose_operation(conversation, "cancel", key="cancel", target=booking)
    assert confirm_operation(conversation, op.pk)["outcome"] == "cancelled"
    return BookingChange.objects.get(operation=op)


def error(code):
    exc = CalendarProviderError("redacted provider failure")
    exc.__cause__ = HTTPError("https://example.invalid", code, "failure", {}, None)
    return exc


def test_creation_is_durable_and_replay_safe(scenario):
    _, _, connection, provider = scenario
    booking, job = create(scenario)
    assert job.sync_status == "pending"
    assert job.sync_connection_id == connection.pk
    assert job.sync_calendar_id == connection.external_calendar_id
    provider.create_event.assert_not_called()
    assert process_change(job.pk) == "succeeded"
    assert process_change(job.pk) is None
    booking.refresh_from_db()
    assert booking.external_event_id == "external-event"
    provider.create_event.assert_called_once()
    assert (
        provider.create_event.call_args.kwargs["idempotency_key"]
        == f"booking-{booking.pk}"
    )


@pytest.mark.parametrize("provider_name", ["google", "outlook"])
def test_move_and_cancel_use_same_external_identity(scenario, provider_name):
    conversation, _, connection, provider = scenario
    conversation.tenant.calendar_provider = provider_name
    conversation.tenant.save(update_fields=["calendar_provider"])
    connection.provider = provider_name
    connection.save(update_fields=["provider"])
    booking, job = create(scenario)
    assert process_change(job.pk) == "succeeded"
    booking.refresh_from_db()
    start = booking.scheduled_start + timedelta(hours=1)
    op = propose_operation(
        conversation, "move", target=booking, start=start, key="move"
    )
    assert confirm_operation(conversation, op.pk)["outcome"] == "moved"
    moved = BookingChange.objects.get(operation=op)
    assert process_change(moved.pk) == "succeeded"
    provider.update_event.assert_called_once()
    assert provider.update_event.call_args.args[1] == "external-event"
    booking.refresh_from_db()
    assert booking.scheduled_start == start
    cancelled = cancel(scenario, booking)
    assert process_change(cancelled.pk) == "succeeded"
    provider.delete_event.assert_called_once()
    assert provider.delete_event.call_args.args[1] == "external-event"
    provider.create_event.assert_called_once()
    assert Booking.objects.filter(pk=booking.pk, status="cancelled").exists()


def test_cancel_before_create_does_not_send_stale_event(scenario):
    provider = scenario[3]
    booking, original = create(scenario)
    cancelled = cancel(scenario, booking)
    assert process_change(cancelled.pk) is None
    process_change(original.pk)
    original.refresh_from_db()
    assert original.sync_status == "superseded"
    assert process_change(cancelled.pk) == "succeeded"
    provider.create_event.assert_not_called()
    provider.delete_event.assert_not_called()


@pytest.mark.parametrize(
    "code,expected",
    [
        (401, "permanent_failed"),
        (403, "permanent_failed"),
        (429, "retry"),
        (500, "unknown"),
    ],
)
def test_error_classification_preserves_local_booking(scenario, code, expected):
    provider = scenario[3]
    booking, job = create(scenario)
    provider.create_event.side_effect = error(code)
    assert process_change(job.pk) == expected
    job.refresh_from_db()
    assert job.sync_status == expected
    assert Booking.objects.filter(pk=booking.pk, status="confirmed").exists()
    if code == 401:
        provider.refresh_access_token.assert_called_once()
        assert provider.create_event.call_count == 2
    else:
        provider.create_event.assert_called_once()


def test_google_unknown_creation_reconciles_without_duplicate(scenario):
    provider = scenario[3]
    booking, job = create(scenario)
    provider.create_event.side_effect = error(500)
    assert process_change(job.pk) == "unknown"
    event_id = hashlib.sha256(f"booking-{booking.pk}".encode()).hexdigest()[:32]
    provider.get_event.return_value = {
        "id": event_id,
        "summary": "Appointment",
        "start": {"dateTime": booking.scheduled_start.isoformat()},
        "end": {"dateTime": booking.scheduled_end.isoformat()},
    }
    BookingChange.objects.filter(pk=job.pk).update(sync_available_at=timezone.now())
    assert process_change(job.pk) == "succeeded"
    booking.refresh_from_db()
    assert booking.external_event_id == event_id
    provider.create_event.assert_called_once()
    provider.get_event.assert_called_once()


def test_abandoned_outlook_send_requires_manual_reconciliation(scenario):
    conversation, _, connection, provider = scenario
    conversation.tenant.calendar_provider = "outlook"
    conversation.tenant.save(update_fields=["calendar_provider"])
    connection.provider = "outlook"
    connection.save(update_fields=["provider"])
    booking, job = create(scenario)
    assert claim(job.pk) is not None
    BookingChange.objects.filter(pk=job.pk).update(sync_available_at=timezone.now())
    assert process_change(job.pk) == "unknown"
    job.refresh_from_db()
    assert job.sync_available_at is None
    provider.create_event.assert_not_called()
    assert Booking.objects.filter(pk=booking.pk, status="confirmed").exists()


def test_changed_calendar_blocks_external_write(scenario):
    _, _, connection, provider = scenario
    _, job = create(scenario)
    connection.external_calendar_id = "different-calendar"
    connection.save(update_fields=["external_calendar_id"])
    assert process_change(job.pk) == "permanent_failed"
    provider.create_event.assert_not_called()


def test_reconciliation_poll_runs_pending_work(scenario):
    _, job = create(scenario)
    reconcile_calendar_changes()
    job.refresh_from_db()
    assert job.sync_status == "succeeded"


def test_unknown_delete_does_not_claim_success_on_404(scenario):
    provider = scenario[3]
    booking, job = create(scenario)
    assert process_change(job.pk) == "succeeded"
    booking.refresh_from_db()
    cancelled = cancel(scenario, booking)
    provider.delete_event.side_effect = error(404)
    assert process_change(cancelled.pk) == "unknown"
    cancelled.refresh_from_db()
    assert cancelled.sync_available_at is None
    assert Booking.objects.filter(pk=booking.pk, status="cancelled").exists()


def test_internal_lifecycle_never_uses_provider(scenario):
    conversation, _, _, provider = scenario
    conversation.tenant.calendar_provider = "internal"
    conversation.tenant.save(update_fields=["calendar_provider"])
    _, job = create(scenario)
    assert job.sync_status == "internal"
    assert process_change(job.pk) is None
    provider.create_event.assert_not_called()


def test_emergency_closure_enqueues_existing_external_event(scenario):
    from uuid import uuid4

    from accounts.models import StaffUser
    from bookings.schedule_management import (
        confirm_emergency_closure,
        preview_emergency_closure,
    )

    conversation, _, _, provider = scenario
    booking, original = create(scenario)
    assert process_change(original.pk) == "succeeded"
    owner = StaffUser.objects.create_user(
        username="sync-owner",
        password="test-password",
        tenant=conversation.tenant,
        role=StaffUser.Role.OWNER,
    )
    day = booking.scheduled_start.date()
    preview = preview_emergency_closure(owner, day, day)
    assert preview["count"] == 1
    confirm_emergency_closure(
        owner,
        day,
        day,
        fingerprint=preview["fingerprint"],
        request_id=uuid4(),
        confirmed=True,
    )
    change = BookingChange.objects.filter(booking=booking).latest("pk")
    assert change.pk != original.pk and change.sync_status == "pending"
    assert process_change(change.pk) == "succeeded"
    provider.delete_event.assert_called_once()
    assert Booking.objects.filter(pk=booking.pk, status="cancelled").exists()


def test_missing_external_connection_does_not_mean_free_calendar(scenario):
    from integrations.calendar.base import TimeSlot
    from integrations.tools.availability import external_busy

    conversation, _, connection, _ = scenario
    connection.delete()
    start = datetime(2032, 1, 5, 9, tzinfo=UTC)
    with pytest.raises(CalendarProviderError):
        external_busy(conversation.tenant, TimeSlot(start, start + timedelta(hours=1)))


def test_pending_calendar_status_is_not_external_success(scenario):
    from integrations.booking_proposals import render_operation

    conversation, service, _, provider = scenario
    op = propose_operation(
        conversation,
        "create",
        key="pending-message",
        service=service,
        start=datetime(2032, 1, 5, 9, tzinfo=UTC),
    )
    result = confirm_operation(conversation, op.pk)
    assert result["sync"] == "pending"
    assert "synchronization has been queued" in render_operation(
        result, conversation.tenant
    )
    provider.create_event.assert_not_called()

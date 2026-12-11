from datetime import UTC, datetime, timedelta

import pytest

from bookings.lifecycle import confirm_operation, propose_operation
from bookings.models import Booking, BookingOperation, Service
from conversations.models import Conversation, EndUser
from tenants.models import Tenant


@pytest.fixture
def scenario(db, monkeypatch):
    now = datetime(2032, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    tenant = Tenant.objects.create(
        business_name="Studio", vertical="other", timezone="UTC"
    )
    user = EndUser.objects.create(tenant=tenant, phone_number="X")
    conversation = Conversation.objects.create(tenant=tenant, end_user=user)
    service = Service.objects.create(tenant=tenant, name="Session", duration_minutes=30)
    start = datetime(2032, 1, 5, 9, tzinfo=UTC)
    booking = Booking.objects.create(
        tenant=tenant,
        end_user=user,
        service=service,
        scheduled_start=start,
        scheduled_end=start + timedelta(minutes=30),
    )
    return conversation, booking


def test_move_cancel_and_replay(scenario):
    conversation, booking = scenario
    start = booking.scheduled_start + timedelta(hours=1)
    op = propose_operation(conversation, "move", target=booking, start=start, key="m1")
    assert Booking.objects.get(pk=booking.pk).scheduled_start != start
    result = confirm_operation(conversation, op.pk)
    assert result["outcome"] == "moved"
    assert confirm_operation(conversation, op.pk) == result
    booking.refresh_from_db()
    assert booking.scheduled_start == start
    assert Booking.objects.count() == 1
    cancel = propose_operation(conversation, "cancel", target=booking, key="m3")
    assert confirm_operation(conversation, cancel.pk)["outcome"] == "cancelled"
    assert confirm_operation(conversation, cancel.pk)["outcome"] == "cancelled"
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CANCELLED
    assert BookingOperation.objects.filter(status="succeeded").count() == 2


def test_new_conflict_preserves_original(scenario):
    conversation, booking = scenario
    start = booking.scheduled_start + timedelta(hours=1)
    op = propose_operation(conversation, "move", target=booking, start=start, key="m1")
    Booking.objects.create(
        tenant=booking.tenant,
        end_user=booking.end_user,
        service=booking.service,
        scheduled_start=start,
        scheduled_end=start + timedelta(minutes=30),
    )
    assert confirm_operation(conversation, op.pk)["outcome"] == "unavailable"
    assert Booking.objects.get(pk=booking.pk).scheduled_start == booking.scheduled_start


@pytest.mark.parametrize(
    "reason", ["disabled", "notice", "config", "expiry", "superseded"]
)
def test_proposal_invalidated_without_writing(reason, scenario):
    conversation, booking = scenario
    tenant = conversation.tenant
    if reason == "disabled":
        tenant.allow_customer_cancellation = False
        tenant.save()
    if reason == "notice":
        tenant.cancellation_notice_minutes = 20000
        tenant.save()
    op = propose_operation(conversation, "cancel", target=booking, key="first")
    if reason == "config":
        tenant.booking_buffer_minutes += 5
        tenant.save()
        # The fixture freezes wall time. Explicitly simulate a later edit.
        Tenant.objects.filter(pk=tenant.pk).update(
            updated_at=tenant.updated_at + timedelta(seconds=1)
        )
    if reason == "expiry":
        BookingOperation.objects.filter(pk=op.pk).update(
            expires_at=datetime(2031, 1, 1, tzinfo=UTC)
        )
    if reason == "superseded":
        propose_operation(conversation, "cancel", target=booking, key="second")
    result = confirm_operation(conversation, op.pk)
    assert result["outcome"] in {"policy", "stale", "expired", "superseded"}
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CONFIRMED
    assert not booking.bookingchange_set.exists()


def test_another_customer_cannot_confirm(scenario):
    conversation, booking = scenario
    op = propose_operation(conversation, "cancel", target=booking, key="first")
    stranger = EndUser.objects.create(tenant=booking.tenant, phone_number="Y")
    other = Conversation.objects.create(tenant=booking.tenant, end_user=stranger)
    with pytest.raises(BookingOperation.DoesNotExist):
        confirm_operation(other, op.pk)
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CONFIRMED

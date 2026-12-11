import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError

from bookings.models import (
    BlockedDate,
    Booking,
    BookingChange,
    BookingOperation,
)
from bookings.schedule_management import (
    confirm_emergency_closure,
    preview_emergency_closure,
    set_monthly_schedule,
)
from conversations.models import Conversation, EndUser
from integrations.models import OutboundDelivery
from integrations.test_business_configuration import business as business
from integrations.test_business_configuration import (
    day_range,
    slots,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def setup(business):
    tenant, service = business

    owner = get_user_model().objects.create_user(
        username="schedule_owner",
        tenant=tenant,
        role="owner",
    )

    staff = get_user_model().objects.create_user(
        username="schedule_staff",
        tenant=tenant,
        role="staff",
    )

    customer = EndUser.objects.create(
        tenant=tenant,
        phone_number="+96170123456",
    )

    conversation = Conversation.objects.create(
        tenant=tenant,
        end_user=customer,
    )

    day = day_range(3).start.date()

    start = datetime.combine(
        day,
        datetime.min.time(),
        tzinfo=ZoneInfo(tenant.timezone),
    ) + timedelta(hours=10)

    booking = Booking.objects.create(
        tenant=tenant,
        end_user=customer,
        conversation=conversation,
        service=service,
        scheduled_start=start,
        scheduled_end=start + timedelta(minutes=30),
        status=Booking.Status.CONFIRMED,
    )

    return tenant, service, owner, staff, booking, day


def execute(setup, request_id=None):
    tenant, service, owner, staff, booking, day = setup

    preview = preview_emergency_closure(owner, day, day)

    return confirm_emergency_closure(
        owner,
        day,
        day,
        fingerprint=preview["fingerprint"],
        request_id=request_id or uuid.uuid4(),
        confirmed=True,
    )


def test_emergency_preview_does_not_mutate(setup):
    tenant, service, owner, staff, booking, day = setup

    result = preview_emergency_closure(owner, day, day)

    assert result["count"] == 1
    assert result["bookings"][0]["id"] == booking.pk

    booking.refresh_from_db()

    assert booking.status == Booking.Status.CONFIRMED
    assert not BlockedDate.objects.filter(tenant=tenant).exists()


def test_staff_cannot_close_business(setup):
    tenant, service, owner, staff, booking, day = setup

    with pytest.raises(PermissionDenied):
        preview_emergency_closure(staff, day, day)


def test_explicit_confirmation_required(setup):
    tenant, service, owner, staff, booking, day = setup

    preview = preview_emergency_closure(owner, day, day)

    with pytest.raises(ValidationError):
        confirm_emergency_closure(
            owner,
            day,
            day,
            fingerprint=preview["fingerprint"],
            request_id=uuid.uuid4(),
            confirmed=False,
        )

    booking.refresh_from_db()

    assert booking.status == Booking.Status.CONFIRMED


def test_emergency_cancels_and_records_notification(setup):
    tenant, service, owner, staff, booking, day = setup

    result = execute(setup)

    assert result["outcome"] == "closed"
    assert result["cancelled"] == 1
    assert result["notifications_queued"] == 1

    booking.refresh_from_db()

    assert booking.status == Booking.Status.CANCELLED
    assert BlockedDate.objects.filter(tenant=tenant, date=day).exists()

    change = BookingChange.objects.get(booking=booking)

    assert change.before["status"] == "confirmed"
    assert change.after["status"] == "cancelled"
    assert change.operation.actor_id == owner.pk

    delivery = OutboundDelivery.objects.get(logical_key=change.operation_id)

    assert delivery.status == "pending"
    assert delivery.conversation.end_user_id == booking.end_user_id


def test_emergency_rejects_stale_preview(setup):
    tenant, service, owner, staff, booking, day = setup

    preview = preview_emergency_closure(owner, day, day)

    booking.revision += 1
    booking.save(update_fields=["revision"])

    with pytest.raises(ValidationError, match="Preview again"):
        confirm_emergency_closure(
            owner,
            day,
            day,
            fingerprint=preview["fingerprint"],
            request_id=uuid.uuid4(),
            confirmed=True,
        )

    assert not BlockedDate.objects.filter(tenant=tenant).exists()


def test_emergency_idempotency(setup):
    tenant, service, owner, staff, booking, day = setup

    request_id = uuid.uuid4()

    preview = preview_emergency_closure(owner, day, day)

    arguments = {
        "fingerprint": preview["fingerprint"],
        "request_id": request_id,
        "confirmed": True,
    }

    confirm_emergency_closure(owner, day, day, **arguments)
    result = confirm_emergency_closure(owner, day, day, **arguments)

    assert result["outcome"] == "already_applied"
    assert BookingChange.objects.filter(booking=booking).count() == 1
    assert BookingOperation.objects.filter(target=booking).count() == 1


def test_closed_period_has_no_available_slots(setup):
    tenant, service, owner, staff, booking, day = setup

    execute(setup)

    tenant.refresh_from_db()

    assert slots(tenant, service, 3) == []


def test_monthly_schedule_protects_existing_booking(setup):
    tenant, service, owner, staff, booking, day = setup

    original = tenant.working_hours

    result = set_monthly_schedule(owner, day.year, day.month, {})

    assert result["outcome"] == "conflict"
    assert booking.pk in result["affected_booking_ids"]

    tenant.refresh_from_db()

    assert tenant.working_hours == original


def test_monthly_schedule_accepts_compatible_hours(setup):
    tenant, service, owner, staff, booking, day = setup

    result = set_monthly_schedule(
        owner,
        day.year,
        day.month,
        {
            weekday: [["08:00", "18:00"]]
            for weekday in (
                "mon",
                "tue",
                "wed",
                "thu",
                "fri",
                "sat",
                "sun",
            )
        },
    )

    assert result["outcome"] == "updated"

    tenant.refresh_from_db()

    assert tenant.working_hours["exceptions"][day.isoformat()] == [["08:00", "18:00"]]

    booking.refresh_from_db()

    assert booking.status == Booking.Status.CONFIRMED


def test_emergency_is_atomic_on_notification_failure(setup, monkeypatch):
    tenant, service, owner, staff, booking, day = setup

    def fail(*args, **kwargs):
        raise RuntimeError("Simulated outbox failure")

    monkeypatch.setattr(
        OutboundDelivery.objects,
        "get_or_create",
        fail,
    )

    with pytest.raises(RuntimeError):
        execute(setup)

    booking.refresh_from_db()

    assert booking.status == Booking.Status.CONFIRMED
    assert not BlockedDate.objects.filter(tenant=tenant).exists()
    assert not BookingChange.objects.filter(booking=booking).exists()

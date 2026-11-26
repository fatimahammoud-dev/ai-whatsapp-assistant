from datetime import UTC, datetime, timedelta

import pytest
from django.db import IntegrityError
from django.utils import timezone

from bookings.models import BlockedDate, Booking, Service
from conversations.models import EndUser
from integrations.tools.availability import TimeSlot
from integrations.tools.booking import SlotUnavailableError, create_booking
from tenants.models import Tenant


@pytest.fixture
def booking_data(db, monkeypatch):
    tenant = Tenant.objects.create(
        business_name="Test Clinic",
        vertical=Tenant.Vertical.DOCTOR,
        timezone="UTC",
        working_hours={"mon": ["09:00", "17:00"]},
        booking_buffer_minutes=0,
    )
    end_user = EndUser.objects.create(
        tenant=tenant,
        phone_number="+96170123456",
    )
    service = Service.objects.create(
        tenant=tenant,
        name="Consultation",
        duration_minutes=30,
    )

    start = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: start - timedelta(hours=1))
    slot = TimeSlot(
        start=start,
        end=start + timedelta(minutes=30),
    )

    return tenant, end_user, service, slot


def test_create_booking_creates_confirmed_booking(booking_data):
    tenant, end_user, service, slot = booking_data

    booking = create_booking(
        tenant=tenant,
        end_user=end_user,
        slot=slot,
        service=service,
    )

    booking.refresh_from_db()

    assert booking.tenant == tenant
    assert booking.end_user == end_user
    assert booking.service == service
    assert booking.scheduled_start == slot.start
    assert booking.scheduled_end == slot.end
    assert booking.status == Booking.Status.CONFIRMED


def test_create_booking_raises_slot_unavailable_when_slot_is_taken(booking_data):
    tenant, end_user, service, slot = booking_data

    create_booking(
        tenant=tenant,
        end_user=end_user,
        slot=slot,
        service=service,
    )

    with pytest.raises(
        SlotUnavailableError,
        match="no longer available",
    ):
        create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=slot,
            service=service,
        )

    assert Booking.objects.count() == 1


def test_create_booking_rejects_invalid_slot(booking_data):
    tenant, end_user, service, slot = booking_data

    invalid_slot = TimeSlot(
        start=slot.start,
        end=slot.start,
    )

    with pytest.raises(ValueError, match="must end after it starts"):
        create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=invalid_slot,
            service=service,
        )

    assert Booking.objects.count() == 0


def test_create_booking_propagates_unrelated_integrity_error(booking_data, monkeypatch):
    tenant, end_user, service, slot = booking_data

    def fail(**kwargs):
        raise IntegrityError("unrelated integrity error")

    monkeypatch.setattr(Booking.objects, "create", fail)

    with pytest.raises(IntegrityError, match="unrelated integrity error"):
        create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=slot,
            service=service,
        )


@pytest.mark.parametrize(
    "case",
    ["past", "outside_hours", "blocked_date", "wrong_duration"],
)
def test_create_booking_rejects_unavailable_slot(booking_data, case):
    tenant, end_user, service, slot = booking_data

    if case == "past":
        slot = TimeSlot(
            start=slot.start - timedelta(days=7),
            end=slot.end - timedelta(days=7),
        )

    elif case == "outside_hours":
        slot = TimeSlot(
            start=slot.start + timedelta(hours=8),
            end=slot.end + timedelta(hours=8),
        )

    elif case == "blocked_date":
        BlockedDate.objects.create(
            tenant=tenant,
            date=slot.start.date(),
        )

    elif case == "wrong_duration":
        slot = TimeSlot(
            start=slot.start,
            end=slot.end + timedelta(minutes=15),
        )

    with pytest.raises(SlotUnavailableError):
        create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=slot,
            service=service,
        )

    assert not Booking.objects.filter(tenant=tenant).exists()


def test_create_booking_rejects_mixed_timezone_awareness(booking_data):
    tenant, end_user, service, slot = booking_data

    invalid_slot = TimeSlot(
        start=slot.start.replace(tzinfo=None),
        end=slot.end,
    )

    with pytest.raises(ValueError, match="timezone-aware"):
        create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=invalid_slot,
            service=service,
        )

    assert not Booking.objects.filter(tenant=tenant).exists()

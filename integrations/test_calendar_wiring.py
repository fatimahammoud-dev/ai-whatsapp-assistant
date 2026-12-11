from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import transaction
from django.utils import timezone

from bookings.models import Booking, BookingChange, Service
from conversations.models import EndUser
from integrations.calendar.base import CalendarProviderError, TimeSlot
from integrations.calendar_sync import reconcile_calendar_changes
from integrations.models import CalendarConnection
from integrations.tools.availability import compute_available_slots
from integrations.tools.booking import create_booking
from tenants.models import Tenant


def _calendar_connection(tenant):
    tenant.calendar_provider = Tenant.CalendarProvider.GOOGLE
    tenant.save(update_fields=["calendar_provider"])
    return CalendarConnection.objects.create(
        tenant=tenant,
        provider=Tenant.CalendarProvider.GOOGLE,
        external_calendar_id="calendar@example.com",
        access_token=b"access-token",
        refresh_token=b"refresh-token",
        token_expires_at=timezone.now() + timedelta(hours=1),
        scopes=["calendar"],
    )


@pytest.mark.django_db
def test_availability_unions_internal_and_external_busy_intervals(monkeypatch):
    tenant = Tenant.objects.create(
        business_name="Calendar Clinic",
        vertical=Tenant.Vertical.DOCTOR,
        timezone="Asia/Beirut",
        working_hours={"thu": ["09:00", "13:00"]},
        default_slot_duration_minutes=60,
    )
    service = Service.objects.create(
        tenant=tenant,
        name="Consultation",
        duration_minutes=60,
    )
    end_user = EndUser.objects.create(
        tenant=tenant,
        phone_number="+96170333333",
    )
    connection = _calendar_connection(tenant)

    tenant_timezone = ZoneInfo("Asia/Beirut")

    Booking.objects.create(
        tenant=tenant,
        end_user=end_user,
        service=service,
        scheduled_start=datetime(
            2026,
            10,
            1,
            10,
            0,
            tzinfo=tenant_timezone,
        ),
        scheduled_end=datetime(
            2026,
            10,
            1,
            11,
            0,
            tzinfo=tenant_timezone,
        ),
        status=Booking.Status.CONFIRMED,
    )

    class FakeProvider:
        def get_busy_intervals(self, received_connection, date_range):
            assert received_connection.pk == connection.pk
            assert date_range.start.tzinfo is not None
            assert date_range.end.tzinfo is not None

            return [
                TimeSlot(
                    start=datetime(
                        2026,
                        10,
                        1,
                        11,
                        0,
                        tzinfo=tenant_timezone,
                    ),
                    end=datetime(
                        2026,
                        10,
                        1,
                        12,
                        0,
                        tzinfo=tenant_timezone,
                    ),
                )
            ]

    monkeypatch.setattr(
        "integrations.tools.availability.get_calendar_provider",
        lambda received_connection: FakeProvider(),
    )

    slots = compute_available_slots(
        tenant=tenant,
        service=service,
        date_range=TimeSlot(
            start=datetime(
                2026,
                10,
                1,
                0,
                0,
                tzinfo=tenant_timezone,
            ),
            end=datetime(
                2026,
                10,
                2,
                0,
                0,
                tzinfo=tenant_timezone,
            ),
        ),
    )

    assert slots == [
        TimeSlot(
            start=datetime(
                2026,
                10,
                1,
                9,
                0,
                tzinfo=tenant_timezone,
            ),
            end=datetime(
                2026,
                10,
                1,
                10,
                0,
                tzinfo=tenant_timezone,
            ),
        ),
        TimeSlot(
            start=datetime(
                2026,
                10,
                1,
                12,
                0,
                tzinfo=tenant_timezone,
            ),
            end=datetime(
                2026,
                10,
                1,
                13,
                0,
                tzinfo=tenant_timezone,
            ),
        ),
    ]


@pytest.mark.django_db
def test_create_booking_saves_external_event_id(
    monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr(
        timezone,
        "now",
        lambda: datetime(2026, 9, 30, tzinfo=ZoneInfo("Asia/Beirut")),
    )
    monkeypatch.setattr(
        "integrations.tools.availability.get_calendar_provider",
        lambda connection: type(
            "FreeCalendar",
            (),
            {"get_busy_intervals": lambda self, connection, date_range: []},
        )(),
    )
    tenant = Tenant.objects.create(
        business_name="Calendar Clinic",
        vertical=Tenant.Vertical.DOCTOR,
    )
    service = Service.objects.create(
        tenant=tenant,
        name="Consultation",
        duration_minutes=30,
    )
    end_user = EndUser.objects.create(
        tenant=tenant,
        phone_number="+96170444444",
    )
    _calendar_connection(tenant)

    tenant_timezone = ZoneInfo("Asia/Beirut")
    slot = TimeSlot(
        start=datetime(
            2026,
            10,
            1,
            9,
            0,
            tzinfo=tenant_timezone,
        ),
        end=datetime(
            2026,
            10,
            1,
            9,
            30,
            tzinfo=tenant_timezone,
        ),
    )

    class FakeProvider:
        def create_event(
            self, connection, received_slot, summary, *, idempotency_key, retry_safe
        ):
            assert connection.tenant_id == tenant.pk
            assert received_slot == slot
            assert summary == "Appointment"
            assert idempotency_key.startswith("booking-")
            assert retry_safe is False
            return "external-event-123"

    monkeypatch.setattr(
        "integrations.calendar_sync.get_calendar_provider",
        lambda connection: FakeProvider(),
    )

    with django_capture_on_commit_callbacks(execute=True):
        booking = create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=slot,
            service=service,
        )

    booking.refresh_from_db()
    assert booking.external_event_id == ""
    assert BookingChange.objects.get(booking=booking).sync_status == "pending"
    reconcile_calendar_changes()
    booking.refresh_from_db()
    assert BookingChange.objects.get(booking=booking).sync_status == "succeeded"
    assert booking.external_event_id == "external-event-123"


@pytest.mark.django_db
def test_external_calendar_failure_keeps_internal_booking(
    monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr(
        timezone,
        "now",
        lambda: datetime(2026, 9, 30, tzinfo=ZoneInfo("Asia/Beirut")),
    )
    monkeypatch.setattr(
        "integrations.tools.availability.get_calendar_provider",
        lambda connection: type(
            "FreeCalendar",
            (),
            {"get_busy_intervals": lambda self, connection, date_range: []},
        )(),
    )
    tenant = Tenant.objects.create(
        business_name="Calendar Clinic",
        vertical=Tenant.Vertical.DOCTOR,
    )
    service = Service.objects.create(
        tenant=tenant,
        name="Consultation",
        duration_minutes=30,
    )
    end_user = EndUser.objects.create(
        tenant=tenant,
        phone_number="+96170555555",
    )
    _calendar_connection(tenant)

    tenant_timezone = ZoneInfo("Asia/Beirut")
    slot = TimeSlot(
        start=datetime(
            2026,
            10,
            1,
            10,
            0,
            tzinfo=tenant_timezone,
        ),
        end=datetime(
            2026,
            10,
            1,
            10,
            30,
            tzinfo=tenant_timezone,
        ),
    )

    class FailingProvider:
        def create_event(
            self, connection, received_slot, summary, *, idempotency_key, retry_safe
        ):
            raise CalendarProviderError("provider unavailable")

    monkeypatch.setattr(
        "integrations.calendar_sync.get_calendar_provider",
        lambda connection: FailingProvider(),
    )

    with django_capture_on_commit_callbacks(execute=True):
        booking = create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=slot,
            service=service,
        )

    booking.refresh_from_db()
    assert BookingChange.objects.get(booking=booking).sync_status == "pending"
    reconcile_calendar_changes()
    booking.refresh_from_db()
    assert BookingChange.objects.get(booking=booking).sync_status == "unknown"
    assert Booking.objects.filter(pk=booking.pk).exists()
    assert booking.status == Booking.Status.CONFIRMED
    assert booking.external_event_id == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "scenario",
    ["rollback", "unexpected_error", "availability_error", "success"],
)
def test_calendar_transaction_safety(monkeypatch, caplog, scenario):
    tz = ZoneInfo("Asia/Beirut")

    monkeypatch.setattr(
        timezone,
        "now",
        lambda: datetime(2026, 9, 30, tzinfo=tz),
    )

    tenant = Tenant.objects.create(
        business_name="Transaction Clinic",
        vertical=Tenant.Vertical.DOCTOR,
        timezone="Asia/Beirut",
        working_hours={"thu": ["09:00", "17:00"]},
        booking_buffer_minutes=0,
    )

    service = Service.objects.create(
        tenant=tenant,
        name="Consultation",
        duration_minutes=30,
    )

    end_user = EndUser.objects.create(
        tenant=tenant,
        phone_number="+96170666666",
    )

    _calendar_connection(tenant)

    slot = TimeSlot(
        start=datetime(2026, 10, 1, 9, tzinfo=tz),
        end=datetime(2026, 10, 1, 9, 30, tzinfo=tz),
    )

    calls = []

    class FakeProvider:
        def get_busy_intervals(self, connection, date_range):
            if scenario == "availability_error":
                raise CalendarProviderError("lookup failed")
            return []

        def create_event(
            self, connection, received_slot, summary, *, idempotency_key, retry_safe
        ):
            assert (
                BookingChange.objects.filter(
                    booking__tenant=tenant, sync_status="sending"
                ).count()
                == 1
            )
            assert retry_safe is False
            assert Booking.objects.filter(
                tenant=tenant,
                status=Booking.Status.CONFIRMED,
            ).exists()

            calls.append(received_slot)

            if scenario == "unexpected_error":
                raise RuntimeError("sensitive-test-marker")

            return "external-event-verified"

    provider = FakeProvider()

    monkeypatch.setattr(
        "integrations.tools.availability.get_calendar_provider",
        lambda connection: provider,
    )

    monkeypatch.setattr(
        "integrations.calendar_sync.get_calendar_provider",
        lambda connection: provider,
    )

    def book():
        return create_booking(tenant, end_user, slot, service)

    if scenario == "rollback":
        with pytest.raises(RuntimeError, match="rollback requested"):
            with transaction.atomic():
                book()
                assert calls == []
                raise RuntimeError("rollback requested")

        assert calls == []
        assert not Booking.objects.filter(tenant=tenant).exists()
        assert not BookingChange.objects.filter(booking__tenant=tenant).exists()

    elif scenario == "availability_error":
        with pytest.raises(CalendarProviderError):
            book()

        assert calls == []
        assert not Booking.objects.filter(tenant=tenant).exists()

    else:
        with transaction.atomic():
            booking = book()
            assert calls == []

        assert calls == []
        assert BookingChange.objects.get(booking=booking).sync_status == "pending"
        reconcile_calendar_changes()
        booking.refresh_from_db()

        assert calls == [slot]
        assert booking.status == Booking.Status.CONFIRMED

        if scenario == "unexpected_error":
            assert booking.external_event_id == ""
            assert "sensitive-test-marker" not in caplog.text
        else:
            assert booking.external_event_id == "external-event-verified"

"""Customer lookup regressions using synthetic tenants, identities and intervals."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.db import OperationalError

from bookings.models import Booking, Service
from bookings.selectors import get_booking_status, get_customer_bookings, next_booking
from conversations.models import EndUser
from tenants.models import Tenant


@pytest.fixture
def records(db):
    start = datetime(2032, 1, 5, 8, tzinfo=UTC)
    clock = patch(
        "django.utils.timezone.now", return_value=datetime(2032, 1, 1, tzinfo=UTC)
    )
    clock.start()
    tenants = [
        Tenant.objects.create(
            business_name=name, vertical="other", timezone="Asia/Beirut"
        )
        for name in ("Studio", "Office")
    ]
    customers = [
        EndUser.objects.create(tenant=tenant, phone_number=identity)
        for tenant, identity in [
            (tenants[0], "X"),
            (tenants[0], "Y"),
            (tenants[1], "X"),
        ]
    ]
    for customer, offset in zip(
        [customers[0], customers[1], customers[2], customers[0]], [0, 1, 0, 2]
    ):
        instant = start + timedelta(hours=offset)
        Booking.objects.create(
            tenant=customer.tenant,
            end_user=customer,
            service=Service.objects.create(
                tenant=customer.tenant, name="Session", duration_minutes=30
            ),
            scheduled_start=instant,
            scheduled_end=instant + timedelta(minutes=30),
        )
    try:
        yield tenants, customers
    finally:
        clock.stop()


def test_private_lookup_and_exact_slot(records):
    tenants, customers = records
    context = dict(tenant=tenants[0], end_user=customers[0])
    result = get_customer_bookings(**context)
    assert result.outcome == "found"
    assert [row.start.hour for row in result.bookings] == [10, 12]
    assert get_booking_status(**context, date="2032-01-05").outcome == "ambiguous"
    assert (
        get_booking_status(**context, date="2032-01-05", time="10:00").outcome
        == "owned_confirmed"
    )
    assert (
        get_booking_status(**context, date="2032-01-05", time="11:00").outcome
        == "unavailable"
    )
    assert (
        get_booking_status(**context, date="2032-01-05", time="13:00").outcome
        == "available"
    )
    assert get_customer_bookings(**context, date="2032-01-06").outcome == "not_found"
    assert Booking.objects.count() == 4


def test_denied_context_and_database_failure(records):
    tenants, customers = records
    with pytest.raises(PermissionDenied):
        get_customer_bookings(tenant=tenants[1], end_user=customers[0])
    tenants[0].is_active = False
    tenants[0].save(update_fields=["is_active"])
    with pytest.raises(PermissionDenied):
        get_customer_bookings(tenant=tenants[0], end_user=customers[0])
    with patch("bookings.selectors.owned_bookings", side_effect=OperationalError):
        context = dict(tenant=tenants[1], end_user=customers[2])
        assert get_customer_bookings(**context).outcome == "unavailable"
        assert (
            get_booking_status(**context, date="2032-01-05", time="10:00").outcome
            == "lookup_failed"
        )


def test_next_appointment_excludes_history_and_cancelled(records):
    tenants, customers = records
    context = dict(tenant=tenants[0], end_user=customers[0])
    later = Booking.objects.filter(**context).last()
    later.status = Booking.Status.CANCELLED
    later.save(update_fields=["status"])
    assert (
        get_customer_bookings(**context, status="cancelled").bookings[0].start.hour
        == 12
    )
    with patch(
        "django.utils.timezone.now", return_value=datetime(2032, 1, 5, 9, tzinfo=UTC)
    ):
        assert next_booking(**context) is None

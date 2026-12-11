import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from bookings.lifecycle import (
    confirm_operation,
    propose_operation,
)
from bookings.models import Booking
from bookings.schedule_management import (
    confirm_emergency_closure,
    preview_emergency_closure,
    set_monthly_schedule,
)
from bookings.test_schedule_management import setup as setup
from integrations.test_business_configuration import business as _qa_fixture_business

business = _qa_fixture_business

pytestmark = pytest.mark.django_db


def propose(setup, start):
    tenant, service, owner, staff, booking, day = setup

    return propose_operation(
        booking.conversation,
        "create",
        key=str(uuid.uuid4()),
        start=start,
        service=service,
    )


def assert_no_new_booking(setup, operation):
    tenant, service, owner, staff, booking, day = setup

    before = set(Booking.objects.filter(tenant=tenant).values_list("pk", flat=True))

    result = confirm_operation(
        booking.conversation,
        operation.pk,
    )

    after = set(Booking.objects.filter(tenant=tenant).values_list("pk", flat=True))

    assert before == after, result


def test_confirmation_after_emergency_closure(setup):
    tenant, service, owner, staff, booking, day = setup

    operation = propose(
        setup,
        booking.scheduled_start + timedelta(hours=1),
    )

    preview = preview_emergency_closure(owner, day, day)

    confirm_emergency_closure(
        owner,
        day,
        day,
        fingerprint=preview["fingerprint"],
        request_id=uuid.uuid4(),
        confirmed=True,
    )

    assert_no_new_booking(setup, operation)


def test_confirmation_after_monthly_schedule_change(setup):
    tenant, service, owner, staff, booking, day = setup

    operation = propose(
        setup,
        booking.scheduled_start + timedelta(hours=1),
    )

    result = set_monthly_schedule(
        owner,
        day.year,
        day.month,
        {
            weekday: [["09:00", "10:30"]]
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

    assert_no_new_booking(setup, operation)


def test_confirmation_enforces_minimum_notice(setup):
    tenant, service, owner, staff, booking, day = setup

    operation = propose(
        setup,
        booking.scheduled_start + timedelta(hours=1),
    )

    # Bypass configuration-version invalidation to
    # verify the booking policy itself at confirmation.
    type(tenant).objects.filter(pk=tenant.pk).update(
        minimum_booking_notice_minutes=10080,
    )

    assert_no_new_booking(setup, operation)


def test_confirmation_enforces_maximum_horizon(setup):
    tenant, service, owner, staff, booking, day = setup

    operation = propose(
        setup,
        booking.scheduled_start + timedelta(hours=1),
    )

    type(tenant).objects.filter(pk=tenant.pk).update(
        maximum_booking_horizon_days=1,
    )

    assert_no_new_booking(setup, operation)


def test_confirmation_enforces_same_day_policy(setup):
    tenant, service, owner, staff, booking, day = setup

    from zoneinfo import ZoneInfo

    zone = ZoneInfo(tenant.timezone)
    now = timezone.now().astimezone(zone)

    start = now.replace(hour=23, minute=0, second=0, microsecond=0)

    if start <= now:
        pytest.skip("No remaining test window today")

    hours = {
        weekday: [["00:00", "23:59"]]
        for weekday in (
            "mon",
            "tue",
            "wed",
            "thu",
            "fri",
            "sat",
            "sun",
        )
    }

    tenant.working_hours = hours
    tenant.save()

    operation = propose(setup, start)

    type(tenant).objects.filter(pk=tenant.pk).update(
        allow_same_day_booking=False,
    )

    assert_no_new_booking(setup, operation)


def test_valid_confirmation_still_creates_booking(setup):
    tenant, service, owner, staff, booking, day = setup

    start = booking.scheduled_start + timedelta(hours=1)

    operation = propose(setup, start)

    before = Booking.objects.filter(tenant=tenant).count()

    result = confirm_operation(
        booking.conversation,
        operation.pk,
    )

    assert Booking.objects.filter(tenant=tenant).count() == before + 1, result

    assert Booking.objects.filter(
        tenant=tenant,
        scheduled_start=start,
        status=Booking.Status.CONFIRMED,
    ).exists()

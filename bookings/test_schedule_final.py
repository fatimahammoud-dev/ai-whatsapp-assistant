import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction

from bookings.configuration_forms import SafeBlockedDateForm
from bookings.models import (
    BlockedDate,
    Booking,
    EmergencyClosure,
)
from bookings.schedule_management import (
    confirm_emergency_closure,
    preview_emergency_closure,
)
from bookings.test_schedule_management import execute
from bookings.test_schedule_management import setup as setup
from integrations.test_business_configuration import business as business
from integrations.test_business_configuration import (
    slots,
)
from tenants.models import Tenant

pytestmark = pytest.mark.django_db


def test_empty_closure_has_independent_history(setup):
    tenant, service, owner, staff, booking, day = setup
    empty_day = day + timedelta(days=1)

    preview = preview_emergency_closure(owner, empty_day, empty_day)

    request_id = uuid.uuid4()

    args = {
        "fingerprint": preview["fingerprint"],
        "request_id": request_id,
        "confirmed": True,
    }

    first = confirm_emergency_closure(owner, empty_day, empty_day, **args)
    second = confirm_emergency_closure(owner, empty_day, empty_day, **args)

    assert first["cancelled"] == 0
    assert second["outcome"] == "already_applied"
    assert second["cancelled"] == 0

    record = EmergencyClosure.objects.get(tenant=tenant, request_id=request_id)

    assert record.actor_id == owner.pk
    assert record.result["cancelled"] == 0


def test_closure_identifier_cannot_be_reused(setup):
    tenant, service, owner, staff, booking, day = setup

    request_id = uuid.uuid4()
    preview = preview_emergency_closure(owner, day, day)

    confirm_emergency_closure(
        owner,
        day,
        day,
        fingerprint=preview["fingerprint"],
        request_id=request_id,
        confirmed=True,
    )

    with pytest.raises(ValidationError):
        confirm_emergency_closure(
            owner,
            day,
            day + timedelta(days=1),
            fingerprint=preview["fingerprint"],
            request_id=request_id,
            confirmed=True,
        )


def test_emergency_audit_contains_result(setup):
    tenant, service, owner, staff, booking, day = setup

    execute(setup)

    record = EmergencyClosure.objects.get(tenant=tenant)

    assert record.result["cancelled"] == 1
    assert record.result["notifications_queued"] == 1


def test_admin_cannot_block_confirmed_appointment(setup):
    tenant, service, owner, staff, booking, day = setup

    form = SafeBlockedDateForm(
        data={
            "tenant": tenant.pk,
            "date": day.isoformat(),
            "reason": "Holiday",
        }
    )

    assert not form.is_valid()
    assert "date" in form.errors


def test_admin_can_block_empty_day(setup):
    tenant, service, owner, staff, booking, day = setup

    form = SafeBlockedDateForm(
        data={
            "tenant": tenant.pk,
            "date": (day + timedelta(days=1)).isoformat(),
            "reason": "Holiday",
        }
    )

    assert form.is_valid(), form.errors


def test_old_available_slot_disappears_after_closure(setup):
    tenant, service, owner, staff, booking, day = setup

    before = slots(tenant, service, 3)
    assert before

    execute(setup)

    tenant.refresh_from_db()
    assert slots(tenant, service, 3) == []


@pytest.mark.django_db(transaction=True)
def test_closure_serializes_with_tenant_booking_lock(setup):
    tenant, service, owner, staff, booking, day = setup

    preview = preview_emergency_closure(owner, day, day)

    acquired = Event()
    release = Event()
    started = Event()
    completed = Event()

    def booking_transaction():
        close_old_connections()

        try:
            with transaction.atomic():
                Tenant.objects.select_for_update().get(pk=tenant.pk)
                acquired.set()

                if not release.wait(10):
                    raise RuntimeError("Lock test timed out")

                Booking.objects.filter(pk=booking.pk).update(
                    revision=booking.revision + 1
                )
        finally:
            close_old_connections()

    def closure_transaction():
        close_old_connections()

        try:
            started.set()

            with pytest.raises(
                ValidationError,
                match="Preview again",
            ):
                confirm_emergency_closure(
                    owner,
                    day,
                    day,
                    fingerprint=preview["fingerprint"],
                    request_id=uuid.uuid4(),
                    confirmed=True,
                )
        finally:
            completed.set()
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(booking_transaction)

        try:
            assert acquired.wait(5)

            second = pool.submit(closure_transaction)

            assert started.wait(5)
            assert not completed.wait(0.3)

        finally:
            release.set()

        first.result(timeout=15)
        second.result(timeout=15)

    booking.refresh_from_db()

    assert booking.status == Booking.Status.CONFIRMED
    assert not EmergencyClosure.objects.filter(tenant=tenant).exists()
    assert not BlockedDate.objects.filter(tenant=tenant).exists()


def test_booking_notice_removes_early_slots(business):
    tenant, service = business

    tenant.minimum_booking_notice_minutes = 2880
    tenant.save()

    assert slots(tenant, service, 1) == []


def test_booking_horizon_removes_late_slots(business):
    tenant, service = business

    tenant.maximum_booking_horizon_days = 2
    tenant.save()

    assert slots(tenant, service, 3) == []


def test_same_day_policy_removes_today_slots(business):
    tenant, service = business

    tenant.allow_same_day_booking = False
    tenant.save()

    assert slots(tenant, service, 0) == []

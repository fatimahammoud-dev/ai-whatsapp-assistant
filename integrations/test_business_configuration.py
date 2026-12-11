from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from bookings.models import BlockedDate, Service
from integrations.calendar.base import TimeSlot
from integrations.tools.availability import compute_available_slots
from tenants.models import Tenant

pytestmark = pytest.mark.django_db

ZONE = ZoneInfo("Asia/Beirut")


@pytest.fixture
def business():
    tenant = Tenant.objects.create(
        business_name="Configuration QA",
        vertical=Tenant.Vertical.DENTAL,
        timezone=ZONE.key,
        working_hours={
            day: [["09:00", "12:00"], ["14:00", "17:00"]]
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        },
    )
    service = Service.objects.create(
        tenant=tenant,
        name="Consultation",
        duration_minutes=30,
        price=Decimal("25.00"),
        currency="USD",
    )
    return tenant, service


def day_range(offset):
    day = timezone.now().astimezone(ZONE).date()
    day += timedelta(days=offset)
    start = datetime.combine(day, datetime.min.time(), tzinfo=ZONE)
    return TimeSlot(start, start + timedelta(days=1))


def test_public_catalog_reflects_changes_and_omits_private_records(business):
    from integrations.tools.business import public_profile

    tenant, service = business
    Service.objects.create(
        tenant=tenant, name="Hidden", is_active=False, duration_minutes=10
    )
    other = Tenant.objects.create(business_name="Other", vertical="other")
    Service.objects.create(tenant=other, name="Private", duration_minutes=10)
    profile = public_profile(tenant)
    assert [row["name"] for row in profile["services"]] == [service.name]
    assert "phone_number_id" not in profile and "whatsapp_access_token" not in profile
    service.price = Decimal("37.25")
    service.save()
    assert public_profile(tenant)["services"][0]["price"] == service.price


def test_exact_time_precedes_offer_limit(business):
    from integrations.booking_flow import select_offered_slots

    tenant, service = business
    requested_day = day_range(1)
    available = compute_available_slots(
        tenant, service, requested_day, not_before=timezone.now(), external_intervals=[]
    )
    offered, _ = select_offered_slots(available, tenant, exact_time="11:00")
    assert [slot.start.astimezone(ZONE).strftime("%H:%M") for slot in offered] == [
        "11:00"
    ]


def slots(tenant, service, offset):
    return compute_available_slots(
        tenant,
        service,
        day_range(offset),
        not_before=timezone.now(),
        external_intervals=[],
    )


def test_multiple_working_shifts(business):
    tenant, service = business
    result = slots(tenant, service, 2)
    assert len(result) == 12
    assert result[0].start.hour == 9
    assert result[-1].end.hour == 17
    assert all(slot.end.hour <= 12 or slot.start.hour >= 14 for slot in result)


def test_full_day_closure(business):
    tenant, service = business
    BlockedDate.objects.create(
        tenant=tenant,
        date=day_range(2).start.date(),
        reason="QA holiday",
    )
    assert slots(tenant, service, 2) == []


def test_same_day_booking_disabled(business):
    tenant, service = business
    tenant.allow_same_day_booking = False
    tenant.save()
    assert slots(tenant, service, 0) == []
    assert slots(tenant, service, 1)


def test_minimum_booking_notice(business):
    tenant, service = business
    tenant.minimum_booking_notice_minutes = 2880
    tenant.save()
    assert slots(tenant, service, 1) == []
    assert slots(tenant, service, 3)


def test_maximum_booking_horizon(business):
    tenant, service = business
    tenant.maximum_booking_horizon_days = 3
    tenant.save()
    assert slots(tenant, service, 3)
    assert slots(tenant, service, 4) == []


def test_service_price_and_currency(business):
    tenant, service = business
    service.refresh_from_db()
    assert service.tenant_id == tenant.pk
    assert service.price == Decimal("25.00")
    assert service.currency == "USD"
    assert service.duration_minutes == 30

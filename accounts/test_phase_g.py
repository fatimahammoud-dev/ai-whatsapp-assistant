"""Workspace integration checks against actual tenant-scoped database state."""

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.admin.models import LogEntry
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import StaffUser
from bookings.models import Booking, BookingChange, Service
from conversations.handoff import request_handoff
from conversations.models import Conversation, EndUser, Message
from tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def workspace(client):
    tenant = Tenant.objects.create(business_name="Workspace Alpha", vertical="salon")
    other = Tenant.objects.create(business_name="Workspace Beta", vertical="lawyer")
    owner = StaffUser.objects.create_user(
        username="pg-owner", password="test-only", tenant=tenant, role="owner"
    )
    staff = StaffUser.objects.create_user(
        username="pg-staff", password="test-only", tenant=tenant, role="staff"
    )
    outsider = StaffUser.objects.create_user(
        username="pg-outsider", password="test-only", tenant=other, role="owner"
    )
    customer = EndUser.objects.create(
        tenant=tenant, phone_number="96170000001", display_name="Alpha customer"
    )
    foreign = EndUser.objects.create(
        tenant=other, phone_number="96170000002", display_name="Foreign secret customer"
    )
    service = Service.objects.create(
        tenant=tenant, name="Alpha service", duration_minutes=30
    )
    other_service = Service.objects.create(
        tenant=other, name="Foreign secret service", duration_minutes=30
    )
    c = Conversation.objects.create(tenant=tenant, end_user=customer)
    oc = Conversation.objects.create(tenant=other, end_user=foreign)
    start = (timezone.now() + timedelta(days=10)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    b = Booking.objects.create(
        tenant=tenant,
        end_user=customer,
        service=service,
        scheduled_start=start,
        scheduled_end=start + timedelta(minutes=30),
    )
    ob = Booking.objects.create(
        tenant=other,
        end_user=foreign,
        service=other_service,
        scheduled_start=start,
        scheduled_end=start + timedelta(minutes=30),
    )
    client.force_login(owner)
    return dict(
        client=client,
        tenant=tenant,
        other=other,
        owner=owner,
        staff=staff,
        outsider=outsider,
        service=service,
        other_service=other_service,
        c=c,
        oc=oc,
        b=b,
        ob=ob,
    )


@pytest.mark.parametrize(
    "route,args",
    [
        ("phase-g-home", []),
        ("phase-g-services", []),
        ("phase-g-service-new", []),
        ("phase-g-settings", ["business"]),
        ("phase-g-settings", ["policies"]),
        ("phase-g-schedule", []),
        ("phase-g-closures", []),
        ("phase-g-bookings", []),
        ("phase-g-inbox", []),
        ("phase-g-integrations", []),
        ("phase-g-staff", []),
        ("phase-g-calendar", []),
    ],
)
def test_workspace_pages_render(workspace, route, args):
    response = workspace["client"].get(reverse(route, args=args))
    assert response.status_code == 200
    assert b"Workspace Alpha" in response.content
    assert b"Foreign secret" not in response.content
    assert b"test-only" not in response.content


def test_unauthenticated_and_cross_tenant(workspace):
    c = workspace["client"]
    for route, obj in [
        ("phase-g-booking", "ob"),
        ("phase-g-conversation", "oc"),
        ("phase-g-service-edit", "other_service"),
    ]:
        url = reverse(route, args=[workspace[obj].pk])
        assert c.get(url).status_code == 404
        assert c.post(url, {}).status_code == 404
    c.logout()
    assert c.get(reverse("phase-g-home")).status_code == 302


def test_staff_cannot_mutate_owner_settings(workspace):
    c = workspace["client"]
    c.force_login(workspace["staff"])
    assert c.get(reverse("phase-g-home")).status_code == 200
    for route, args in [
        ("phase-g-settings", ["business"]),
        ("phase-g-settings", ["policies"]),
        ("phase-g-service-new", []),
        ("phase-g-schedule", []),
        ("phase-g-closures", []),
        ("phase-g-staff", []),
    ]:
        assert c.get(reverse(route, args=args)).status_code == 403
        assert c.post(reverse(route, args=args), {}).status_code == 403
    assert (
        c.post(
            reverse("phase-g-booking", args=[workspace["b"].pk]),
            {"preview": "1", "kind": "cancel"},
        ).status_code
        == 403
    )


def test_csrf_protects_mutations(workspace):
    c = Client(enforce_csrf_checks=True)
    c.force_login(workspace["owner"])
    assert (
        c.post(reverse("phase-g-service-new"), {"name": "forbidden"}).status_code == 403
    )
    assert not Service.objects.filter(name="forbidden").exists()


def test_service_edit_keeps_history_and_rejects_bad_price(workspace):
    c = workspace["client"]
    s = workspace["service"]
    b = workspace["b"]
    url = reverse("phase-g-service-edit", args=[s.pk])
    original = (b.scheduled_start, b.scheduled_end, b.status)
    data = dict(
        name="Updated service",
        description="test",
        duration_minutes=45,
        price="-1",
        currency="USD",
        is_active="on",
    )
    assert c.post(url, data).status_code == 200
    s.refresh_from_db()
    assert s.duration_minutes == 30
    data["price"] = "12.50"
    assert c.post(url, data).status_code == 302
    s.refresh_from_db()
    b.refresh_from_db()
    assert s.duration_minutes == 45
    assert str(s.price) == "12.50"
    assert (b.scheduled_start, b.scheduled_end, b.status) == original
    assert LogEntry.objects.filter(
        user_id=workspace["owner"].pk,
        object_id=str(s.pk),
        change_message="Workspace service saved",
    ).exists()


def test_cancellation_requires_preview_and_explicit_confirmation(workspace):
    c = workspace["client"]
    b = workspace["b"]
    url = reverse("phase-g-booking", args=[b.pk])
    response = c.post(url, {"preview": "1", "kind": "cancel"})
    assert response.status_code == 200
    op = response.context["proposal"]
    assert op is not None
    b.refresh_from_db()
    assert b.status == "confirmed"
    assert c.post(url, {"confirm": "1", "operation": str(op.pk)}).status_code == 200
    b.refresh_from_db()
    assert b.status == "confirmed"
    assert (
        c.post(
            url, {"confirm": "1", "operation": str(op.pk), "approve": "yes"}
        ).status_code
        == 302
    )
    b.refresh_from_db()
    assert b.status == "cancelled"
    assert BookingChange.objects.filter(booking=b, sync_status="internal").exists()


def test_message_escape_and_handoff_flow(workspace):
    c = workspace["client"]
    conv = workspace["c"]
    url = reverse("phase-g-conversation", args=[conv.pk])
    Message.objects.create(
        conversation=conv,
        direction="inbound",
        message_type="text",
        content="<script>alert(123)</script>",
    )
    request_handoff(conv, "human_requested", "en")
    c.force_login(workspace["staff"])
    response = c.get(url)
    assert response.status_code == 200
    assert b"&lt;script&gt;alert(123)&lt;/script&gt;" in response.content
    assert b"<script>alert(123)</script>" not in response.content
    assert c.post(url, {"action": "claim"}).status_code == 302
    assert c.post(url, {"action": "resolve"}).status_code == 302
    assert c.post(url, {"action": "resume"}).status_code == 302
    conv.refresh_from_db()
    assert conv.status == "active"


def test_ordinary_closure_never_cancels_existing_booking(workspace):
    c = workspace["client"]
    b = workspace["b"]
    day = (
        timezone.localtime(
            b.scheduled_start, timezone=ZoneInfo(workspace["tenant"].timezone)
        )
        .date()
        .isoformat()
    )
    url = reverse("phase-g-closures")
    response = c.post(
        url,
        {"preview": "1", "first": day, "last": day, "mode": "ordinary", "hours": ""},
    )
    assert response.status_code == 200
    token = response.context["token"]
    assert token
    response = c.post(url, {"confirm": "1", "token": token, "approve": "yes"})
    assert response.status_code == 200
    b.refresh_from_db()
    assert b.status == "confirmed"
    assert b"Existing confirmed appointments" in response.content


def test_tampered_closure_preview_is_rejected(workspace):
    c = workspace["client"]
    url = reverse("phase-g-closures")
    response = c.post(url, {"confirm": "1", "token": "not-signed", "approve": "yes"})
    assert response.status_code == 200
    assert b"Invalid or expired preview" in response.content


def test_emergency_closure_preview_then_approval(workspace):
    c = workspace["client"]
    b = workspace["b"]
    day = (
        timezone.localtime(
            b.scheduled_start, timezone=ZoneInfo(workspace["tenant"].timezone)
        )
        .date()
        .isoformat()
    )
    url = reverse("phase-g-closures")
    response = c.post(
        url,
        {"preview": "1", "first": day, "last": day, "mode": "emergency", "hours": ""},
    )
    assert response.status_code == 200
    token = response.context["token"]
    assert token
    b.refresh_from_db()
    assert b.status == "confirmed"
    response = c.post(
        url, {"confirm": "1", "token": token, "approve": "yes", "password": "test-only"}
    )
    assert response.status_code == 302
    b.refresh_from_db()
    assert b.status == "cancelled"
    assert BookingChange.objects.filter(booking=b, sync_status="internal").exists()


def test_owner_can_disable_staff_but_not_owner(workspace):
    c = workspace["client"]
    staff = workspace["staff"]
    owner = workspace["owner"]
    outsider = workspace["outsider"]
    assert (
        c.post(
            reverse("phase-g-staff-state", args=[owner.pk]),
            {"approve": "yes", "active": "no"},
        ).status_code
        == 404
    )
    assert (
        c.post(
            reverse("phase-g-staff-state", args=[outsider.pk]),
            {"approve": "yes", "active": "no"},
        ).status_code
        == 404
    )
    assert (
        c.post(
            reverse("phase-g-staff-state", args=[staff.pk]),
            {"approve": "yes", "active": "no"},
        ).status_code
        == 302
    )
    staff.refresh_from_db()
    assert not staff.is_active
    assert (
        c.post(
            reverse("phase-g-staff-state", args=[staff.pk]),
            {"approve": "yes", "active": "yes"},
        ).status_code
        == 302
    )
    staff.refresh_from_db()
    assert staff.is_active


def test_profile_validation_and_secret_fields_not_editable(workspace):
    c = workspace["client"]
    tenant = workspace["tenant"]
    url = reverse("phase-g-settings", args=["business"])
    data = dict(
        business_name="New name",
        vertical="salon",
        timezone="Not/AZone",
        language_defaults=["en", "ar"],
        memory_enabled="on",
        public_phone="01234567",
        public_email="info@example.org",
        whatsapp_access_token="not-a-credential",
    )
    assert c.post(url, data).status_code == 200
    tenant.refresh_from_db()
    assert tenant.business_name == "Workspace Alpha"
    data["timezone"] = tenant.timezone
    assert c.post(url, data).status_code == 302
    tenant.refresh_from_db()
    assert tenant.business_name == "New name"
    assert tenant.public_phone == "01234567"
    assert tenant.whatsapp_access_token is None


def test_monthly_schedule_conflict_is_not_saved(workspace):
    c = workspace["client"]
    b = workspace["b"]
    tenant = workspace["tenant"]
    day = timezone.localtime(
        b.scheduled_start, timezone=ZoneInfo(tenant.timezone)
    ).date()
    before = tenant.working_hours.copy()
    response = c.post(
        reverse("phase-g-schedule"), {"month": day.strftime("%Y-%m"), "confirm": "on"}
    )
    assert response.status_code == 200
    assert b"Existing confirmed appointments" in response.content
    tenant.refresh_from_db()
    b.refresh_from_db()
    assert tenant.working_hours == before
    assert b.status == "confirmed"

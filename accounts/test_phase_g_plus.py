from datetime import timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from accounts.test_phase_g import workspace as workspace
from bookings.models import Booking, BookingChange, BookingOperation, EmergencyClosure
from conversations.models import Message
from integrations.delivery import deliver, emergency_text_allowed
from integrations.models import OutboundDelivery
from integrations.tools.availability import TimeSlot, compute_available_slots

pytestmark = pytest.mark.django_db


def preview(w, partial=False):
    b = w["b"]
    start = b.scheduled_start.astimezone(ZoneInfo(w["tenant"].timezone))
    day = start.date().isoformat()
    data = {"preview": "1", "first": day, "last": day, "mode": "emergency", "hours": ""}
    if partial:
        data.update(
            start_time=start.strftime("%H:%M"),
            end_time=(start + timedelta(minutes=30)).strftime("%H:%M"),
        )
    r = w["client"].post(reverse("phase-g-closures"), data)
    assert r.status_code == 200 and r.context["token"]
    assert b"Alpha customer" in r.content
    assert b"Foreign secret" not in r.content
    return r.context["token"]


def confirm(w, token, password=None):
    data = {"confirm": "1", "approve": "yes", "token": token}
    if password is not None:
        data["password"] = password
    return w["client"].post(reverse("phase-g-closures"), data)


@pytest.mark.parametrize("password", [None, "wrong"])
def test_password_failure_no_mutations(workspace, password):
    cache.delete("phase-g-plus-password:" + str(workspace["owner"].pk))
    token = preview(workspace)
    assert confirm(workspace, token, password).status_code == 200
    b = workspace["b"]
    b.refresh_from_db()
    assert b.status == "confirmed"
    assert not EmergencyClosure.objects.filter(tenant=workspace["tenant"]).exists()
    assert not BookingOperation.objects.filter(tenant=workspace["tenant"]).exists()
    assert not OutboundDelivery.objects.filter(
        conversation__tenant=workspace["tenant"]
    ).exists()


def test_partial_closure_reopen_and_replay(workspace):
    w = workspace
    cache.delete("phase-g-plus-password:" + str(w["owner"].pk))
    b = w["b"]
    tenant = w["tenant"]
    other = Booking.objects.create(
        tenant=tenant,
        end_user=b.end_user,
        service=w["service"],
        scheduled_start=b.scheduled_start + timedelta(hours=2),
        scheduled_end=b.scheduled_end + timedelta(hours=2),
    )
    token = preview(w, True)
    assert confirm(w, token, "test-only").status_code == 302
    b.refresh_from_db()
    other.refresh_from_db()
    assert b.status == "cancelled"
    assert other.status == "confirmed"
    item = EmergencyClosure.objects.get(tenant=tenant)
    assert (
        item.interval_start == b.scheduled_start
        and item.interval_end == b.scheduled_end
    )
    assert confirm(w, token, "test-only").status_code == 302
    assert EmergencyClosure.objects.filter(tenant=tenant).count() == 1
    assert BookingChange.objects.filter(booking=b).count() == 1
    assert OutboundDelivery.objects.filter(conversation__tenant=tenant).count() == 1
    # Month schedule changes must not remove the independent emergency interval.
    tenant.refresh_from_db()
    tenant.working_hours = {
        day: ["00:00", "23:59"]
        for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    }
    tenant.save(update_fields=["working_hours"])
    slots = compute_available_slots(
        tenant,
        w["service"],
        TimeSlot(b.scheduled_start, b.scheduled_end),
        external_intervals=[],
    )
    assert slots == []
    assert (
        w["client"]
        .post(
            reverse("phase-g-reopen", args=[item.pk]),
            {"approve": "yes", "password": "test-only"},
        )
        .status_code
        == 302
    )
    item.refresh_from_db()
    b.refresh_from_db()
    assert item.reopened_at and b.status == "cancelled"
    tenant.refresh_from_db()
    assert compute_available_slots(
        tenant,
        w["service"],
        TimeSlot(b.scheduled_start, b.scheduled_end),
        external_intervals=[],
    )


def test_notification_without_verified_window_is_blocked(workspace):
    w = workspace
    cache.delete("phase-g-plus-password:" + str(w["owner"].pk))
    token = preview(w)
    assert confirm(w, token, "test-only").status_code == 302
    job = OutboundDelivery.objects.get(conversation__tenant=w["tenant"])
    with patch("integrations.delivery.submit_text") as send:
        deliver(job.pk)
        send.assert_not_called()
    job.refresh_from_db()
    w["b"].refresh_from_db()
    assert job.status == "failed"
    assert job.last_error == "approved_template_required"
    assert w["b"].status == "cancelled"


def test_stale_preview_rejected(workspace):
    w = workspace
    cache.delete("phase-g-plus-password:" + str(w["owner"].pk))
    token = preview(w)
    b = w["b"]
    b.revision += 1
    b.save(update_fields=["revision"])
    assert confirm(w, token, "test-only").status_code == 200
    b.refresh_from_db()
    assert b.status == "confirmed"
    assert not EmergencyClosure.objects.filter(tenant=w["tenant"]).exists()


def test_verified_provider_timestamp_window(workspace):
    now = timezone.now()
    c = workspace["c"]
    msg = Message.objects.create(
        conversation=c,
        direction="inbound",
        message_type="text",
        content="Hello",
        whatsapp_message_id="wamid.gplus.window",
        raw_payload={
            "id": "wamid.gplus.window",
            "timestamp": str(int((now - timedelta(hours=1)).timestamp())),
        },
    )
    assert emergency_text_allowed(c, now)
    Message.objects.filter(pk=msg.pk).update(
        raw_payload={
            "id": "wamid.gplus.window",
            "timestamp": str(int((now - timedelta(hours=25)).timestamp())),
        }
    )
    assert not emergency_text_allowed(c, now)


def test_customer_directory_and_settings(workspace):
    w = workspace
    for route, args in [
        ("phase-g-customers", []),
        ("phase-g-customer", [w["b"].end_user_id]),
        ("phase-g-settings-index", []),
        ("phase-g-password", []),
    ]:
        r = w["client"].get(reverse(route, args=args))
        assert r.status_code == 200
        assert b"Foreign secret" not in r.content
    assert (
        w["client"]
        .get(reverse("phase-g-customer", args=[w["ob"].end_user_id]))
        .status_code
        == 404
    )

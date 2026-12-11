from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from bookings.models import Booking, BookingOperation, Service
from conversations.models import Conversation, EndUser, Message
from integrations.agent.base import AgentResponse
from integrations.booking_flow import (
    customer_clock,
    local_prompt_state,
    reconcile_selected_slot,
)
from integrations.calendar.base import TimeSlot
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


@pytest.mark.parametrize(
    "text,clock",
    [
        ("٩:٣٠", "09:30"),
        ("۱۱:۳۰", "11:30"),
        ("09:30 or 11:30", None),
        ("7:30", "07:30"),
    ],
)
def test_numeric_clock_is_validation_only(text, clock):
    assert customer_clock(text) == clock


@pytest.mark.parametrize("requested,wrong", [("09:30", "11:30"), ("11:30", "13:30")])
@pytest.mark.django_db
def test_wrong_model_offset_cannot_shift_customer_selection(
    monkeypatch, settings, requested, wrong
):
    tz = ZoneInfo("Asia/Beirut")
    now = datetime(2032, 1, 1, 8, tzinfo=tz)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    tenant = Tenant.objects.create(
        business_name="R6 synthetic",
        vertical="other",
        timezone="Asia/Beirut",
        working_hours={"wed": ["09:00", "17:00"]},
        language_defaults=["ar"],
    )
    service = Service.objects.create(tenant=tenant, name="General", duration_minutes=30)
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000081")
    c = Conversation.objects.create(tenant=tenant, end_user=user)
    agent = Mock()
    send = Mock()
    settings.AGENT_BACKEND = "openrouter"
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    monkeypatch.setattr("integrations.tasks.send_text_message", send)

    def turn(text, response=None):
        if response is not None:
            agent.respond.return_value = response
        m = Message.objects.create(
            conversation=c, direction="inbound", message_type="text", content=text
        )
        process_buffered_messages(tenant.pk, user.pk, [m])
        c.refresh_from_db()

    turn(
        "شو عندكن الأربعاء؟",
        AgentResponse(
            action="tool_call",
            tool="check_availability",
            tool_args={
                "date": "2032-01-07",
                "service_name": service.name,
                "time_preference": "any",
            },
        ),
    )
    assert len(c.pending_intent_state["offered_slots"]) == 16
    wanted = datetime.fromisoformat("2032-01-07T" + requested).replace(tzinfo=tz)
    incorrect = datetime.fromisoformat("2032-01-07T" + wrong).replace(tzinfo=tz)
    args = {
        "service_name": service.name,
        "slot_start": incorrect.isoformat(),
        "slot_end": (incorrect + timedelta(minutes=30)).isoformat(),
    }
    turn(
        "بدي الساعة " + requested,
        AgentResponse(action="tool_call", tool="create_booking", tool_args=args),
    )
    op = BookingOperation.objects.get(pk=c.pending_intent_state["operation_id"])
    assert datetime.fromisoformat(op.payload["start"]) == wanted
    assert datetime.fromisoformat(c.pending_intent_state["slot_start"]) == wanted
    assert requested in send.call_args.args[1] and not Booking.objects.exists()
    turn(
        "توكلنا على الله",
        AgentResponse(
            action="tool_call",
            tool="update_booking_request",
            tool_args={"decision": "approve", "proposal_ref": str(op.pk)},
        ),
    )
    assert Booking.objects.get().scheduled_start == wanted
    agent.confirms_presented_proposal.assert_not_called()


@pytest.mark.django_db
def test_availability_read_bypasses_misclassifying_draft_guard(monkeypatch, settings):
    tz = ZoneInfo("Asia/Beirut")
    monkeypatch.setattr(
        "django.utils.timezone.now", lambda: datetime(2032, 1, 1, 8, tzinfo=tz)
    )
    tenant = Tenant.objects.create(
        business_name="R6 read",
        vertical="other",
        timezone="Asia/Beirut",
        working_hours={"wed": ["09:00", "17:00"]},
    )
    service = Service.objects.create(tenant=tenant, name="General", duration_minutes=30)
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000082")
    c = Conversation.objects.create(
        tenant=tenant,
        end_user=user,
        pending_intent_state={
            "intent": "booking",
            "service_name": "General",
            "date": "2032-01-07",
        },
    )
    agent = Mock()
    send = Mock()
    settings.AGENT_BACKEND = "openrouter"
    agent.classify_draft_turn.return_value = {"action": "DEFER", "slot_index": None}
    agent.respond.return_value = AgentResponse(
        action="tool_call",
        tool="check_availability",
        tool_args={"date": "2032-01-07", "service_name": service.name, "time": "07:30"},
    )
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    monkeypatch.setattr("integrations.tasks.send_text_message", send)
    m = Message.objects.create(
        conversation=c,
        direction="inbound",
        message_type="text",
        content="معقول فيني إجي عالسبعة ونص الصبح؟",
    )
    process_buffered_messages(tenant.pk, user.pk, [m])
    c.refresh_from_db()
    assert "07:30" in send.call_args.args[1]
    assert not agent.classify_draft_turn.called
    assert not Booking.objects.exists() and not BookingOperation.objects.exists()


def test_model_state_is_local_without_mutating_canonical_data():
    state = {
        "offered_slots": [
            {"start": "2026-12-07T09:30:00+00:00", "end": "2026-12-07T10:00:00+00:00"}
        ]
    }
    presented = local_prompt_state(state, SimpleNamespace(timezone="Asia/Beirut"))
    assert presented["offered_slots"][0]["start"] == "2026-12-07T11:30:00+02:00"
    assert state["offered_slots"][0]["start"] == "2026-12-07T09:30:00+00:00"


def test_conflicting_deferred_time_is_not_overwritten():
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    service = SimpleNamespace(name="General")
    start = datetime.fromisoformat("2026-12-07T13:30:00+02:00")
    state = {
        "deferred": True,
        "service_name": "General",
        "slot_start": "2026-12-07T11:30:00+02:00",
    }
    slot, clock = reconcile_selected_slot(
        tenant,
        "توكلنا على الله",
        state,
        service,
        TimeSlot(start, start + timedelta(minutes=30)),
    )
    assert slot is None and clock == "11:30"

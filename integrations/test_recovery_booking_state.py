from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from bookings.models import Booking, BookingOperation, Service
from conversations.models import Conversation, EndUser, Message
from integrations.agent.base import AgentResponse
from integrations.agent.openrouter import OpenRouterAgent
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


@pytest.mark.django_db
def test_defer_resume_exact_slot_once(monkeypatch, settings):
    tz = ZoneInfo("Asia/Beirut")
    now = datetime(2032, 1, 1, 8, tzinfo=tz)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    tenant = Tenant.objects.create(
        business_name="Recovery QA",
        vertical="other",
        timezone="Asia/Beirut",
        working_hours={"wed": ["09:00", "17:00"]},
        language_defaults=["ar"],
    )
    service = Service.objects.create(tenant=tenant, name="General", duration_minutes=30)
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000009")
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
    offers = c.pending_intent_state["offered_slots"]
    assert len(offers) == 16
    turn(
        "طيب ٩:٣٠ مناسب، بس ما تحجز هلأ، بدي اتأكد من شغلة.",
        AgentResponse(
            action="tool_call",
            tool="update_booking_request",
            tool_args={"decision": "defer"},
        ),
    )
    assert c.pending_intent_state["slot_start"] == offers[1]["start"]
    assert c.pending_intent_state["offered_slots"] == offers
    assert not Booking.objects.exists() and not BookingOperation.objects.exists()
    turn("قديش السعر؟", AgentResponse(action="reply", text="10 dollars"))
    assert c.pending_intent_state["slot_start"] == offers[1]["start"]
    args = {
        "service_name": service.name,
        "slot_start": offers[1]["start"],
        "slot_end": offers[1]["end"],
    }
    turn(
        "إي منيح، توكلنا على الله، احجزلي.",
        AgentResponse(action="tool_call", tool="create_booking", tool_args=args),
    )
    assert c.pending_intent_state.get("operation_id") and not Booking.objects.exists()
    turn(
        "توكلنا على الله",
        AgentResponse(
            action="tool_call",
            tool="update_booking_request",
            tool_args={
                "decision": "approve",
                "proposal_ref": c.pending_intent_state["operation_id"],
            },
        ),
    )
    row = Booking.objects.get()
    assert row.scheduled_start == datetime.fromisoformat(offers[1]["start"])
    assert row.service == service and row.end_user == user
    turn("أكيد", AgentResponse(action="reply", text="تمام"))
    assert Booking.objects.count() == 1
    agent.classify_draft_turn.assert_not_called()
    agent.confirms_presented_proposal.assert_not_called()


def test_semantic_draft_classifier_uses_current_turn_only(settings):
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        Mock(message=Mock(content='{"action":"DEFER","slot_index":1}'))
    ]
    result = OpenRouterAgent(client=client).classify_draft_turn(
        "not just yet, I need to check",
        {"offered_slots": [], "private_memory": "DO NOT SEND"},
    )
    assert result == {"action": "DEFER", "slot_index": 1}
    assert "DO NOT SEND" not in str(client.chat.completions.create.call_args)

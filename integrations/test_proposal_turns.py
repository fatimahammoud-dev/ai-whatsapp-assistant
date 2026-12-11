from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from bookings.models import Booking, BookingChange, BookingOperation, Service
from conversations.models import Conversation, EndUser, Message
from integrations.agent.base import AgentResponse
from integrations.booking_proposals import local_instant
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


@pytest.mark.parametrize(
    "date,offset", [("2032-01-07", "+02:00"), ("2032-07-07", "+03:00")]
)
def test_local_tool_timestamp_contract(date, offset):
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    wall = date + "T14:15"
    assert local_instant(tenant, wall) == local_instant(tenant, wall + offset)
    with pytest.raises(ValueError):
        local_instant(tenant, wall + "Z")


@pytest.mark.django_db
def test_interruption_defer_resume_and_authorize_once(settings, monkeypatch):
    zone = ZoneInfo("Asia/Beirut")
    monkeypatch.setattr(
        "django.utils.timezone.now", lambda: datetime(2032, 1, 1, 8, tzinfo=zone)
    )
    tenant = Tenant.objects.create(
        business_name="QA",
        vertical="other",
        timezone=zone.key,
        working_hours={"wed": ["09:00", "17:00"]},
    )
    service = Service.objects.create(tenant=tenant, name="Review", duration_minutes=30)
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000087")
    conversation = Conversation.objects.create(tenant=tenant, end_user=user)
    agent, send = Mock(), Mock()
    settings.AGENT_BACKEND = "openrouter"
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    monkeypatch.setattr("integrations.tasks.send_text_message", send)

    def turn(text, tool, **args):
        agent.respond.return_value = AgentResponse(
            action="tool_call", tool=tool, tool_args=args
        )
        inbound = Message.objects.create(
            conversation=conversation,
            direction="inbound",
            message_type="text",
            content=text,
        )
        process_buffered_messages(tenant.pk, user.pk, [inbound])
        conversation.refresh_from_db()
        return send.call_args.args[1]

    slot = dict(
        service_name=service.name,
        slot_start="2032-01-07T14:00:00+02:00",
        slot_end="2032-01-07T14:30:00+02:00",
    )
    assert "14:00" in turn("I want the 14:00 review", "create_booking", **slot)
    old = conversation.pending_intent_state["operation_id"]
    assert service.name in turn("What services do you offer?", "list_services")
    assert conversation.pending_intent_state["operation_id"] == old
    turn(
        "I need to think", "update_booking_request", decision="defer", proposal_ref=old
    )
    assert conversation.pending_intent_state["deferred"]
    assert BookingOperation.objects.get(pk=old).status == "superseded"
    turn("Go ahead", "update_booking_request", decision="approve", proposal_ref=old)
    assert not Booking.objects.exists() and not BookingChange.objects.exists()
    assert "14:00" in turn("Back to that review", "create_booking", **slot)
    current = conversation.pending_intent_state["operation_id"]
    assert current != old
    reply = turn(
        "Please reserve it",
        "update_booking_request",
        decision="approve",
        proposal_ref=current,
    )
    assert "14:00" in reply
    booking = Booking.objects.get(tenant=tenant, end_user=user, service=service)
    assert booking.scheduled_start == datetime(2032, 1, 7, 12, tzinfo=UTC)
    turn("Again", "update_booking_request", decision="approve", proposal_ref=current)
    assert Booking.objects.count() == BookingChange.objects.count() == 1
    assert not conversation.pending_intent_state
    agent.confirms_presented_proposal.assert_not_called()
    agent.classify_draft_turn.assert_not_called()

    for old_clock, new_clock, utc_hour in [
        ("14:00", "10:00", 8),
        ("10:00", "16:00", 14),
    ]:
        turn(
            "Move my review",
            "reschedule_booking",
            date="2032-01-07",
            time=old_clock,
            new_start=f"2032-01-07T{new_clock}:00+02:00",
        )
        reference = conversation.pending_intent_state["operation_id"]
        prior = booking.scheduled_start
        booking.refresh_from_db()
        assert booking.scheduled_start == prior
        assert new_clock in turn(
            "Please move it",
            "update_booking_request",
            decision="approve",
            proposal_ref=reference,
        )
        booking.refresh_from_db()
        assert booking.scheduled_start == datetime(2032, 1, 7, utc_hour, tzinfo=UTC)
        assert Booking.objects.count() == 1
        assert new_clock in turn("When is my visit?", "get_customer_bookings")
    turn("Cancel the review", "cancel_booking", date="2032-01-07", time="16:00")
    reference = conversation.pending_intent_state["operation_id"]
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CONFIRMED
    turn(
        "Cancel it please",
        "update_booking_request",
        decision="approve",
        proposal_ref=reference,
    )
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CANCELLED
    assert BookingChange.objects.filter(booking=booking).count() == 4
    assert not conversation.pending_intent_state

"""Independent synthetic journey through the OpenRouter adapter with a scripted provider."""  # noqa: E501

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bookings.models import Booking, BookingChange, Service
from conversations.models import Conversation, EndUser, Message
from integrations.agent.openrouter import OpenRouterAgent
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


@pytest.mark.django_db
def test_unsolicited_model_approval_without_request_is_rejected():
    tenant = Tenant.objects.create(business_name="Synthetic Lab", vertical="other")
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000090")
    chat = Conversation.objects.create(tenant=tenant, end_user=user)
    inbound = Message.objects.create(
        conversation=chat,
        direction="inbound",
        message_type="text",
        content="Merci, à quelle heure ouvrez-vous ?",
    )
    sdk = Mock()
    call = SimpleNamespace(
        function=SimpleNamespace(
            name="update_booking_request",
            arguments=json.dumps({"decision": "approve", "proposal_ref": "guessed"}),
        )
    )
    sdk.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))
    ]
    with pytest.raises(ValueError, match="unavailable"):
        OpenRouterAgent(client=sdk).respond(chat, [inbound])
    advertised = sdk.chat.completions.create.call_args.kwargs["tools"]
    assert all(
        tool["function"]["name"] != "update_booking_request" for tool in advertised
    )
    assert not Booking.objects.exists() and not BookingChange.objects.exists()


@pytest.mark.django_db
def test_informational_assent_then_scoped_authorization(monkeypatch, settings):
    monkeypatch.setattr(
        "django.utils.timezone.now", lambda: datetime(2033, 4, 1, tzinfo=UTC)
    )
    tenant = Tenant.objects.create(
        business_name="Synthetic Studio",
        vertical="other",
        timezone="Asia/Beirut",
        working_hours={"mon": ["10:00", "18:00"]},
    )
    service = Service.objects.create(
        tenant=tenant, name="Consultation", duration_minutes=30
    )
    customer = EndUser.objects.create(tenant=tenant, phone_number="96170000089")
    chat = Conversation.objects.create(tenant=tenant, end_user=customer)
    sdk = Mock()
    agent = OpenRouterAgent(client=sdk)
    settings.AGENT_BACKEND = "openrouter"
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)

    def capture(conversation, text):
        Message.objects.create(
            conversation=conversation,
            direction="outbound",
            message_type="text",
            content=text,
        )

    monkeypatch.setattr("integrations.tasks.send_text_message", capture)

    def turn(text, tool, args):
        call = SimpleNamespace(
            function=SimpleNamespace(name=tool, arguments=json.dumps(args))
        )
        sdk.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))
        ]
        inbound = Message.objects.create(
            conversation=chat, direction="inbound", message_type="text", content=text
        )
        process_buffered_messages(tenant.pk, customer.pk, [inbound])
        chat.refresh_from_db()
        return (
            Message.objects.filter(conversation=chat, direction="outbound")
            .latest("pk")
            .content
        )

    choice = dict(
        service_name=service.name,
        slot_start="2033-04-04T15:30:00+03:00",
        slot_end="2033-04-04T16:00:00+03:00",
    )
    assert "15:30" in turn(
        "Je choisis la consultation lundi à 15:30.", "create_booking", choice
    )
    ref = chat.pending_intent_state["operation_id"]
    assert not Booking.objects.exists()
    assert service.name in turn("eh, juste le catalogue", "list_services", {})
    assert chat.pending_intent_state["operation_id"] == ref
    turn(
        "eh",
        "update_booking_request",
        {"decision": "approve", "proposal_ref": "obsolete"},
    )
    assert not BookingChange.objects.exists() and not Booking.objects.exists()
    reply = turn(
        "eh, réserve la consultation de lundi",
        "update_booking_request",
        {"decision": "approve", "proposal_ref": ref},
    )
    assert "15:30" in reply
    messages = sdk.chat.completions.create.call_args.kwargs["messages"]
    assert any(
        ref in msg["content"] and "presented_proposal" in msg["content"]
        for msg in messages
    )
    booking = Booking.objects.get(tenant=tenant, end_user=customer, service=service)
    assert booking.scheduled_start == datetime(2033, 4, 4, 12, 30, tzinfo=UTC)
    assert BookingChange.objects.filter(booking=booking).count() == 1
    assert not chat.pending_intent_state

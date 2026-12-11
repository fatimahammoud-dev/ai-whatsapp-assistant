from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from conversations.models import Conversation, EndUser, Message
from integrations.agent.base import AgentResponse
from integrations.agent.openrouter import OpenRouterAgent, build_system_prompt
from integrations.customer_replies import language_for
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Bokra fathen?", "arabizi"),
        ("Tyb feke taatene more info", "arabizi"),
        ("Et vous êtes ouverts le dimanche ?", "fr"),
        ("بدي احكي in English", "en"),
        ("شو عندكن؟", "ar"),
    ],
)
def test_language_fallback(text, expected):
    c = SimpleNamespace(
        tenant=SimpleNamespace(language_defaults=["English"]),
        end_user=SimpleNamespace(preferred_language=""),
    )
    assert language_for(text, c) == expected


@pytest.mark.parametrize(
    "customer_text,reply,recall,read_expected",
    [
        (
            "بتتذكر شو حكينا عن موعدي وموعد مريم؟",
            "كنا عم نحكي عن استشارتين بعد الساعة 11، كطلب بعده غير مؤكد.",
            True,
            False,
        ),
        ("شو موعدي؟", "موعدك مؤكد", True, True),
        ("شو موعدي؟", "خليني خبرك", False, True),
        ("وين العيادة؟", "Your appointment is confirmed", True, True),
    ],
)
@pytest.mark.django_db
def test_recall_read_guard(
    monkeypatch, settings, customer_text, reply, recall, read_expected
):
    tenant = Tenant.objects.create(
        business_name="Conversation Recovery QA",
        vertical="other",
        language_defaults=["ar"],
    )
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000097")
    c = Conversation.objects.create(tenant=tenant, end_user=user)
    agent = Mock()
    agent.respond.return_value = AgentResponse(action="reply", text=reply)
    agent.classify_booking_read_guard.return_value = recall
    send = Mock()
    read = Mock(return_value="verified result")
    settings.AGENT_BACKEND = "openrouter"
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    monkeypatch.setattr("integrations.tasks.send_text_message", send)
    monkeypatch.setattr("integrations.tasks.run_tool", read)
    m = Message.objects.create(
        conversation=c, direction="inbound", message_type="text", content=customer_text
    )
    process_buffered_messages(tenant.pk, user.pk, [m])
    assert read.called == read_expected
    assert send.call_args.args[1] == ("verified result" if read_expected else reply)


@pytest.mark.parametrize(
    "value,expected",
    [("RECALL", True), ("READ", False), ("RECALL and READ", False), (None, False)],
)
def test_classifier_uncertainty_is_read(value, expected):
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        Mock(message=Mock(content=value))
    ]
    assert (
        OpenRouterAgent(client=client).classify_booking_read_guard(
            "What did we discuss?", "A draft"
        )
        is expected
    )


def test_prompt_distinguishes_discussion_and_bookings():
    tenant = Tenant(business_name="QA", vertical="other", timezone="Asia/Beirut")
    prompt = build_system_prompt(tenant)
    assert "discussion recall" in prompt
    assert "Do not append a booking invitation" in prompt
    assert "Current local time:" in prompt
    assert "descriptions are missing" in prompt

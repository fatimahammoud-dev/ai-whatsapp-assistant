from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from integrations.agent.base import AgentResponse
from integrations.tasks import process_buffered_messages
from integrations.tools.availability import TimeSlot


def _ef_pipeline_namespace(*args, **kwargs):
    """Model the Conversation refresh contract in isolated pipeline unit tests."""
    from unittest.mock import Mock

    value = SimpleNamespace(*args, **kwargs)
    if all(hasattr(value, field) for field in ("tenant_id", "end_user_id", "status")):
        if not hasattr(value, "refresh_from_db"):
            value.refresh_from_db = Mock(name="refresh_from_db")
        # Legacy fixtures did not need language settings before localized fallback.
        tenant = getattr(value, "tenant", None)
        customer = getattr(value, "end_user", None)
        if tenant is not None and not hasattr(tenant, "language_defaults"):
            tenant.language_defaults = []
        if customer is not None and not hasattr(customer, "preferred_language"):
            customer.preferred_language = ""
    return value


def _fake_conversation():
    return _ef_pipeline_namespace(
        pk=303,
        tenant_id=101,
        end_user_id=202,
        tenant=_ef_pipeline_namespace(pk=101, timezone="UTC"),
        end_user=_ef_pipeline_namespace(
            pk=202,
            phone_number="96170123456",
        ),
        status="active",
        pending_intent_state={},
        save=Mock(),
    )


def _message(conversation, content):
    return _ef_pipeline_namespace(
        content=content,
        conversation=conversation,
        conversation_id=conversation.pk,
    )


def _mock_conversation_query(monkeypatch, conversation):
    queryset = Mock()
    queryset.filter.return_value = queryset
    queryset.order_by.return_value = queryset
    queryset.first.return_value = conversation

    manager = Mock()
    manager.select_related.return_value = queryset

    monkeypatch.setattr(
        "integrations.tasks.Conversation.objects",
        manager,
    )


def test_process_buffered_messages_sends_plain_agent_reply(
    monkeypatch,
    settings,
):
    settings.AGENT_BACKEND = "mock"
    conversation = _fake_conversation()
    _mock_conversation_query(monkeypatch, conversation)

    respond_mock = Mock(
        return_value=AgentResponse(
            action="reply",
            text="Thanks for your message. How can I help?",
        )
    )
    send_mock = Mock()

    monkeypatch.setattr(
        "integrations.tasks.MockAgent.respond",
        respond_mock,
    )
    monkeypatch.setattr(
        "integrations.tasks.send_text_message",
        send_mock,
    )

    process_buffered_messages(
        tenant_id=101,
        end_user_id=202,
        messages=[
            _message(conversation, "Hello"),
            _message(conversation, "How are you?"),
        ],
    )

    respond_mock.assert_called_once()

    _, kwargs = respond_mock.call_args
    assert kwargs["conversation"] is conversation
    assert [message.content for message in kwargs["messages"]] == [
        "Hello",
        "How are you?",
    ]

    send_mock.assert_called_once_with(
        conversation,
        "Thanks for your message. How can I help?",
    )


def test_process_buffered_messages_recognizes_tool_call(
    monkeypatch,
    settings,
):
    settings.AGENT_BACKEND = "mock"
    conversation = _fake_conversation()
    _mock_conversation_query(monkeypatch, conversation)

    respond_mock = Mock(
        return_value=AgentResponse(
            action="tool_call",
            tool="check_availability",
            tool_args={},
        )
    )

    slots = [
        TimeSlot(
            start=datetime(2026, 1, 15, 9, 0),
            end=datetime(2026, 1, 15, 9, 30),
        ),
        TimeSlot(
            start=datetime(2026, 1, 15, 11, 0),
            end=datetime(2026, 1, 15, 11, 30),
        ),
        TimeSlot(
            start=datetime(2026, 1, 15, 14, 0),
            end=datetime(2026, 1, 15, 14, 30),
        ),
    ]

    dispatch_mock = Mock(return_value=slots)
    send_mock = Mock()

    monkeypatch.setattr(
        "integrations.tasks.MockAgent.respond",
        respond_mock,
    )
    monkeypatch.setattr(
        "integrations.tasks.dispatch_tool",
        dispatch_mock,
    )
    monkeypatch.setattr(
        "integrations.tasks.send_text_message",
        send_mock,
    )

    process_buffered_messages(
        tenant_id=101,
        end_user_id=202,
        messages=[_message(conversation, "I want to book an appointment")],
    )

    respond_mock.assert_called_once()

    dispatch_mock.assert_called_once_with(
        "check_availability",
        tenant=conversation.tenant,
        date_range=None,
    )

    send_mock.assert_called_once_with(
        conversation,
        "Available appointment times: "
        "2026-01-15 09:00, "
        "2026-01-15 11:00, "
        "2026-01-15 14:00",
    )


def test_process_buffered_messages_stops_without_active_conversation(
    monkeypatch,
):
    _mock_conversation_query(monkeypatch, None)

    respond_mock = Mock()
    send_mock = Mock()

    monkeypatch.setattr(
        "integrations.tasks.MockAgent.respond",
        respond_mock,
    )
    monkeypatch.setattr(
        "integrations.tasks.send_text_message",
        send_mock,
    )

    process_buffered_messages(
        tenant_id=101,
        end_user_id=202,
        messages=[],
    )

    respond_mock.assert_not_called()
    send_mock.assert_not_called()


def test_process_buffered_messages_uses_openrouter_when_configured(
    monkeypatch,
    settings,
):
    conversation = _fake_conversation()
    _mock_conversation_query(monkeypatch, conversation)

    settings.AGENT_BACKEND = "openrouter"
    settings.OPENROUTER_API_KEY = "test-api-key"
    settings.OPENROUTER_MODEL = "test/model"

    respond_mock = Mock(
        return_value=AgentResponse(
            action="reply",
            text="Reply from LLM.",
        )
    )
    send_mock = Mock()

    monkeypatch.setattr(
        "integrations.tasks.OpenRouterAgent.respond",
        respond_mock,
    )
    monkeypatch.setattr(
        "integrations.tasks.send_text_message",
        send_mock,
    )

    process_buffered_messages(
        tenant_id=101,
        end_user_id=202,
        messages=[_message(conversation, "Hello Claude")],
    )

    respond_mock.assert_called_once()

    send_mock.assert_called_once_with(
        conversation,
        "Reply from LLM.",
    )


def test_multiline_message_preserves_original_object(monkeypatch, settings):
    settings.AGENT_BACKEND = "mock"
    conversation = _fake_conversation()

    original = _message(conversation, "Hello\nI need an appointment")
    original.pk = 777
    original.message_type = "text"

    respond_mock = Mock(return_value=AgentResponse(action="reply", text="Hello"))
    send_mock = Mock()

    monkeypatch.setattr(
        "integrations.tasks.MockAgent.respond",
        respond_mock,
    )
    monkeypatch.setattr(
        "integrations.tasks.send_text_message",
        send_mock,
    )

    process_buffered_messages(
        tenant_id=101,
        end_user_id=202,
        messages=[original],
    )

    actual = respond_mock.call_args.kwargs["messages"]
    assert len(actual) == 1
    assert actual[0] is original
    assert actual[0].content == "Hello\nI need an appointment"
    assert actual[0].pk == 777
    send_mock.assert_called_once_with(conversation, "Hello")

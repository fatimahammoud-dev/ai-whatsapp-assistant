from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integrations import tasks
from integrations.calendar.base import CalendarProviderError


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

        if type(tenant) is object:
            tenant = SimpleNamespace(language_defaults=[])
            value.tenant = tenant

        if type(customer) is object:
            customer = SimpleNamespace(preferred_language="")
            value.end_user = customer

        if tenant is not None and not hasattr(tenant, "language_defaults"):
            tenant.language_defaults = []

        if customer is not None and not hasattr(customer, "preferred_language"):
            customer.preferred_language = ""
    return value


def _conversation():
    return _ef_pipeline_namespace(
        pk=303,
        tenant_id=101,
        end_user_id=202,
        status="active",
        tenant=object(),
        end_user=object(),
        pending_intent_state={},
        save=Mock(),
    )


def _message(conversation):
    return _ef_pipeline_namespace(
        conversation=conversation,
        conversation_id=conversation.pk,
        content="I want an appointment",
    )


@pytest.mark.parametrize("failure_source", ["agent", "tool"])
def test_processing_failure_sends_fallback(monkeypatch, failure_source):
    conversation = _conversation()
    message = _message(conversation)
    send = Mock()

    monkeypatch.setattr(tasks, "send_text_message", send)

    if failure_source == "agent":
        agent = Mock()
        agent.respond.side_effect = RuntimeError("agent failed")
        monkeypatch.setattr(tasks, "MockAgent", Mock(return_value=agent))
    else:
        agent = Mock()
        agent.respond.return_value = _ef_pipeline_namespace(
            action="tool_call",
            tool="check_availability",
            tool_args={},
        )
        monkeypatch.setattr(tasks, "MockAgent", Mock(return_value=agent))
        tool = Mock(side_effect=RuntimeError("tool failed"))
        monkeypatch.setattr(tasks, "dispatch_tool", tool)

    tasks.process_buffered_messages(101, 202, [message])

    if failure_source == "tool":
        tool.assert_called_once_with(
            "check_availability",
            tenant=conversation.tenant,
            date_range=None,
        )

    send.assert_called_once_with(conversation, tasks.FALLBACK_REPLY)


@pytest.mark.parametrize("action", ["unknown", None])
def test_unknown_agent_action_sends_fallback(monkeypatch, action):
    conversation = _conversation()
    message = _message(conversation)
    agent = Mock()
    agent.respond.return_value = _ef_pipeline_namespace(action=action)
    send = Mock()

    monkeypatch.setattr(tasks, "MockAgent", Mock(return_value=agent))
    monkeypatch.setattr(tasks, "send_text_message", send)

    tasks.process_buffered_messages(101, 202, [message])

    send.assert_called_once_with(conversation, tasks.FALLBACK_REPLY)


def test_unknown_tool_sends_fallback(monkeypatch):
    conversation = _conversation()
    message = _message(conversation)
    agent = Mock()
    agent.respond.return_value = _ef_pipeline_namespace(
        action="tool_call",
        tool="unknown_tool",
        tool_args={},
    )
    send = Mock()

    monkeypatch.setattr(tasks, "MockAgent", Mock(return_value=agent))
    monkeypatch.setattr(tasks, "send_text_message", send)

    tasks.process_buffered_messages(101, 202, [message])

    send.assert_called_once_with(conversation, tasks.FALLBACK_REPLY)


def test_calendar_lookup_failure_sends_fallback(monkeypatch):
    conversation = _conversation()
    message = _message(conversation)

    agent = Mock()
    agent.respond.return_value = _ef_pipeline_namespace(
        action="tool_call",
        tool="check_availability",
        tool_args={},
    )

    send = Mock()
    dispatch = Mock(side_effect=CalendarProviderError("calendar lookup failed"))

    monkeypatch.setattr(tasks, "MockAgent", Mock(return_value=agent))
    monkeypatch.setattr(tasks, "send_text_message", send)
    monkeypatch.setattr(
        "integrations.tasks.dispatch_tool",
        dispatch,
    )

    tasks.process_buffered_messages(101, 202, [message])

    dispatch.assert_called_once_with(
        "check_availability",
        tenant=conversation.tenant,
        date_range=None,
    )

    send.assert_called_once_with(conversation, tasks.FALLBACK_REPLY)

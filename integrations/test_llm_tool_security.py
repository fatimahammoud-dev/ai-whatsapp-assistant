from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integrations.agent.openrouter import (
    OpenRouterAgent,
    validate_tool_arguments,
)


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("unknown_tool", {}),
        ("check_availability", {"tenant": 999}),
        ("create_booking", {"end_user": 999}),
        ("create_booking", {}),
        ("ask_clarification", {"text": ""}),
        ("ask_clarification", {"text": ["invalid"]}),
        ("check_availability", {"time_preference": "invalid"}),
        ("check_availability", {"date": None}),
        ("check_availability", []),
    ],
)
def test_invalid_tool_arguments_are_rejected(name, arguments):
    with pytest.raises(ValueError):
        validate_tool_arguments(name, arguments)


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("check_availability", {}),
        (
            "check_availability",
            {"date": "2027-01-15", "time_preference": "morning"},
        ),
        ("ask_clarification", {"text": "Which day?"}),
        (
            "create_booking",
            {
                "service_name": "Consultation",
                "slot_start": "2027-01-15T10:00:00+02:00",
                "slot_end": "2027-01-15T10:30:00+02:00",
            },
        ),
    ],
)
def test_valid_tool_arguments_are_accepted(name, arguments):
    validate_tool_arguments(name, arguments)


@pytest.mark.parametrize(
    ("second", "count", "accepted"),
    [
        ("get_customer_bookings", 2, True),
        ("create_booking", 2, False),
        ("check_availability", 5, False),
        ("unknown", 2, False),
    ],
)
def test_only_bounded_read_batches_are_accepted(monkeypatch, second, count, accepted):
    client = Mock()

    tool_call = SimpleNamespace(
        function=SimpleNamespace(
            name="check_availability",
            arguments="{}",
        )
    )

    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    tool_calls=[tool_call] * (count - 1)
                    + [
                        SimpleNamespace(
                            function=SimpleNamespace(name=second, arguments="{}")
                        )
                    ],
                    content=None,
                )
            )
        ]
    )

    agent = OpenRouterAgent(client=client)

    monkeypatch.setattr(
        agent,
        "_build_messages",
        lambda **kwargs: [],
    )

    monkeypatch.setattr(
        "integrations.agent.openrouter.build_system_prompt",
        lambda *args, **kwargs: "Test prompt",
    )

    conversation = SimpleNamespace(
        tenant=object(),
        pending_intent_state={},
    )

    if accepted:
        result = agent.respond(conversation, [])
        assert [call.tool for call in result.calls] == ["check_availability", second]
    else:
        with pytest.raises(ValueError):
            agent.respond(conversation, [])


@pytest.mark.parametrize("value", [True, False])
def test_pagination_accepts_boolean(value):
    validate_tool_arguments(
        "check_availability",
        {"next_options": value},
    )


@pytest.mark.parametrize("value", ["true", 1, None])
def test_pagination_rejects_non_boolean(value):
    with pytest.raises(ValueError):
        validate_tool_arguments(
            "check_availability",
            {"next_options": value},
        )

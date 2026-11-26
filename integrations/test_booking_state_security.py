from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integrations.booking_flow import merge_pending_state


@pytest.mark.parametrize(
    "updates",
    [
        {"service_name": "New service"},
        {"date": "2027-01-02"},
        {"time_preference": "evening"},
    ],
)
def test_changed_preferences_invalidate_old_offers(updates):
    conversation = SimpleNamespace(
        pending_intent_state={
            "intent": "booking",
            "service_name": "Consultation",
            "date": "2027-01-01",
            "time_preference": "morning",
            "offered_slots": [{"start": "old", "end": "old"}],
            "slot_start": "old",
            "slot_end": "old",
        },
        save=Mock(),
    )

    state = merge_pending_state(conversation, updates)

    assert "offered_slots" not in state
    assert "slot_start" not in state
    assert "slot_end" not in state
    assert state["intent"] == "booking"


def test_unchanged_preferences_preserve_offers():
    offers = [{"start": "existing", "end": "existing"}]

    conversation = SimpleNamespace(
        pending_intent_state={
            "service_name": "Consultation",
            "offered_slots": offers,
        },
        save=Mock(),
    )

    state = merge_pending_state(
        conversation,
        {"service_name": "Consultation"},
    )

    assert state["offered_slots"] == offers

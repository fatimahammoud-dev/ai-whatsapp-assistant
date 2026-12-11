from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from integrations.booking_proposals import render_operation
from integrations.transaction_replies import message, proposal_reply


@pytest.mark.parametrize(
    "language, expected",
    [
        ("en", "Your appointment has been cancelled."),
        ("ar", "تم إلغاء موعدك."),
        ("fr", "Votre rendez-vous a été annulé."),
        ("arabizi", "Tam elgha2 maw3adak."),
    ],
)
def test_localized_authoritative_cancellation(language, expected):
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    assert (
        render_operation({"outcome": "cancelled"}, tenant, language=language)
        == expected
    )


@pytest.mark.parametrize("language", ["en", "ar", "fr", "arabizi"])
def test_localized_move_includes_verified_time_and_pending_sync(language):
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    result = {
        "outcome": "moved",
        "start": datetime(2030, 1, 15, 9, tzinfo=UTC).isoformat(),
        "sync": "pending",
    }
    reply = render_operation(result, tenant, language=language)
    assert "2030-01-15 11:00" in reply
    assert reply.endswith(message("sync", language))
    assert render_operation(
        {"outcome": "lookup_failed"}, tenant, language=language
    ) == message("lookup_failed", language)


@pytest.mark.parametrize("language", ["ar", "fr", "arabizi"])
def test_localized_proposal_retains_exact_verified_service_and_times(language):
    reply = proposal_reply(
        "move",
        "Service A",
        ["2030-01-15 09:00", "2030-01-15 11:00"],
        ZoneInfo("Asia/Beirut"),
        language,
    )
    assert "Service A, 2030-01-15 09:00 → 2030-01-15 11:00 (Asia/Beirut)." in reply
    assert not reply.startswith("Please confirm:")

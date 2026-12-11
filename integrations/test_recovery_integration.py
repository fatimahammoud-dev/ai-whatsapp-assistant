from types import SimpleNamespace

import pytest

from bookings.group_booking import msg
from integrations.booking_proposals import render_operation


@pytest.mark.parametrize("language", ["en", "ar", "fr", "arabizi"])
def test_group_result_uses_current_language_without_mutation(language):
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    result = {"group": True, "outcome": "unavailable", "language": "en"}
    assert render_operation(result, tenant, language=language) == msg(
        "unavailable", language
    )
    assert result["language"] == "en"


def test_group_result_preserves_stored_language_when_no_override():
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    result = {"group": True, "outcome": "unavailable", "language": "fr"}
    assert render_operation(result, tenant) == msg("unavailable", "fr")

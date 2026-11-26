from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from integrations.tools import booking
from integrations.tools.dispatcher import format_booking


@pytest.mark.parametrize(
    "user_tenant, service_tenant, active, expected",
    [
        (2, 1, True, "End user does not belong"),
        (1, 2, True, "Service does not belong"),
        (1, 1, False, "Service is not active"),
    ],
)
def test_invalid_booking_context_rejected_before_database(
    monkeypatch,
    user_tenant,
    service_tenant,
    active,
    expected,
):
    tenant = SimpleNamespace(pk=1)
    end_user = SimpleNamespace(tenant_id=user_tenant)
    service = SimpleNamespace(
        tenant_id=service_tenant,
        is_active=active,
    )

    start = datetime.now(timezone.utc) + timedelta(days=1)

    slot = SimpleNamespace(
        start=start,
        end=start + timedelta(minutes=30),
    )

    atomic = Mock(side_effect=AssertionError("Database must not be reached"))

    monkeypatch.setattr(booking.transaction, "atomic", atomic)

    with pytest.raises(ValueError, match=expected):
        booking.create_booking(
            tenant=tenant,
            end_user=end_user,
            slot=slot,
            service=service,
        )

    atomic.assert_not_called()


def test_booking_confirmation_uses_tenant_timezone():
    confirmed = SimpleNamespace(
        scheduled_start=datetime(2027, 1, 15, 8, 0, tzinfo=timezone.utc),
        tenant=SimpleNamespace(timezone="Asia/Beirut"),
    )

    assert format_booking(confirmed) == (
        "Your appointment has been booked successfully for " "2027-01-15 10:00."
    )

import json
from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from bookings.lifecycle import propose_operation
from bookings.models import Booking, Service
from conversations.models import Conversation, EndUser
from integrations.agent.openrouter import OpenRouterAgent
from integrations.booking_proposals import (
    confirmation_context,
    handle_pending,
    present_operation,
)
from tenants.models import Tenant


@pytest.mark.parametrize(
    "label,expected",
    [
        ("APPROVE", True),
        (" APPROVE\n", True),
        ("OTHER", False),
        (None, False),
        ("APPROVE OTHER", False),
    ],
)
def test_contextual_consent_strict_label_and_no_history(label, expected):
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        Mock(message=Mock(content=label))
    ]
    agent = OpenRouterAgent(client=client)
    proposal = {
        "kind": "create",
        "start_local": "2032-01-07T11:30:00+02:00",
        "timezone": "Asia/Beirut",
    }
    assert agent.confirms_presented_proposal("أي", proposal=proposal) is expected
    messages = client.chat.completions.create.call_args.kwargs["messages"]
    assert json.loads(messages[1]["content"]) == {
        "presented_proposal": proposal,
        "current_turn": "أي",
    }


@pytest.mark.django_db
def test_confirmation_context_scoped_to_exact_operation(monkeypatch):
    zone = ZoneInfo("Asia/Beirut")
    monkeypatch.setattr(
        "django.utils.timezone.now", lambda: datetime(2032, 1, 1, 8, tzinfo=zone)
    )
    tenant = Tenant.objects.create(
        business_name="Consent QA",
        vertical="other",
        timezone="Asia/Beirut",
        working_hours={"wed": ["09:00", "17:00"]},
    )
    svc = Service.objects.create(tenant=tenant, name="General", duration_minutes=30)
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000085")
    c = Conversation.objects.create(tenant=tenant, end_user=user)
    start = datetime.fromisoformat("2032-01-07T09:30:00+00:00")
    op = propose_operation(c, "create", key="consent-scope", start=start, service=svc)
    present_operation(c, op, language="ar")
    context = confirmation_context(c, op.pk)
    assert context["start_local"] == "2032-01-07T11:30:00+02:00"
    other = EndUser.objects.create(tenant=tenant, phone_number="96170000086")
    other_c = Conversation.objects.create(tenant=tenant, end_user=other)
    assert confirmation_context(other_c, op.pk) is None
    assert not Booking.objects.exists()
    handle_pending(c, "أي", lambda turn: False)
    assert not Booking.objects.exists()
    assert confirmation_context(c, op.pk) is None

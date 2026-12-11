from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from conversations.models import Conversation, EndUser, Message
from integrations.agent.openrouter import OpenRouterAgent
from integrations.memory_privacy import safe_memory_text
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


@pytest.mark.parametrize(
    "value",
    [
        "password: not-a-real-secret",
        "Bearer fake-token",
        "mot de passe exemple",
        "كلمة المرور مثال",
        "diagnosis example",
    ],
)
def test_sensitive_memory_is_discarded(value):
    assert safe_memory_text(value) == ""
    assert (
        safe_memory_text("Prefers afternoon appointments")
        == "Prefers afternoon appointments"
    )


@pytest.mark.django_db
def test_stale_conversation_object_cannot_bypass_handoff():
    tenant = Tenant.objects.create(business_name="Stale conversation", vertical="other")
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000031")
    c = Conversation.objects.create(tenant=tenant, end_user=user)
    m = Message.objects.create(
        conversation=c, direction="inbound", message_type="text", content="Hello"
    )
    Conversation.objects.filter(pk=c.pk).update(status="escalated")
    assert c.status == "active"
    m.conversation = c
    with (
        patch("integrations.tasks._get_agent") as agent,
        patch("integrations.tasks.send_text_message") as send,
    ):
        process_buffered_messages(tenant.pk, user.pk, [m])
        agent.assert_not_called()
        send.assert_not_called()
    assert c.status == "escalated"


@pytest.mark.django_db
def test_summary_credentials_are_not_repeated_or_persisted():
    from types import SimpleNamespace

    tenant = Tenant.objects.create(
        business_name="Memory",
        vertical="other",
        memory_enabled=True,
        memory_max_messages=2,
    )
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000032")
    c = Conversation.objects.create(
        tenant=tenant, end_user=user, memory_summary="password: previous-private-marker"
    )
    for text in ("password: old-private-marker", "recent one", "recent two"):
        Message.objects.create(
            conversation=c, direction="inbound", message_type="text", content=text
        )
    client = Mock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="API key: generated-private-marker")
            )
        ]
    )
    history = OpenRouterAgent(client=client)._build_messages(c, [])
    request = str(client.chat.completions.create.call_args.kwargs)
    assert "old-private-marker" not in request
    assert "previous-private-marker" not in request
    assert "recent two" in str(history)
    assert "generated-private-marker" not in str(history)
    c.refresh_from_db()
    assert c.memory_summary == ""
    assert c.memory_last_summarized_message_id is not None


@pytest.mark.django_db
def test_internal_calendar_ignores_stale_external_connection():
    from integrations.calendar.base import TimeSlot
    from integrations.models import CalendarConnection
    from integrations.tools.availability import external_busy

    tenant = Tenant.objects.create(
        business_name="Internal only", vertical="other", calendar_provider="internal"
    )
    CalendarConnection.objects.create(
        tenant=tenant,
        provider="google",
        external_calendar_id="unused",
        access_token=b"fake",
        refresh_token=b"fake",
        token_expires_at=timezone.now() + timedelta(hours=1),
    )
    start = datetime(2032, 1, 5, 9, tzinfo=UTC)
    with patch("integrations.tools.availability.get_calendar_provider") as provider:
        assert external_busy(tenant, TimeSlot(start, start + timedelta(hours=1))) == []
        provider.assert_not_called()

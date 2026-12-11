from datetime import datetime
from datetime import timezone as dt_timezone

import pytest

from accounts.templatetags.tenant_time import tenant_time
from conversations.models import Conversation, EndUser, Message
from tenants.models import Tenant


@pytest.mark.django_db
def test_new_messages_update_conversation_timestamp():
    tenant = Tenant.objects.create(
        business_name="Timestamp QA",
        vertical="doctor",
    )
    user = EndUser.objects.create(
        tenant=tenant,
        phone_number="96170000001",
    )
    conversation = Conversation.objects.create(
        tenant=tenant,
        end_user=user,
    )

    for direction in (Message.Direction.INBOUND, Message.Direction.OUTBOUND):
        message = Message.objects.create(
            conversation=conversation,
            direction=direction,
            message_type=Message.MessageType.TEXT,
            content="QA message",
        )
        conversation.refresh_from_db()
        assert conversation.last_message_at == message.created_at

    latest = conversation.last_message_at
    message.content = "Edited content"
    message.save(update_fields=["content"])
    conversation.refresh_from_db()
    assert conversation.last_message_at == latest


@pytest.mark.parametrize(
    ("zone", "expected_hour"),
    [("Asia/Beirut", 9), ("UTC", 7), ("America/New_York", 2)],
)
def test_tenant_timezone_display(zone, expected_hour):
    tenant = Tenant(timezone=zone)
    stored = datetime(2026, 11, 30, 7, 30, tzinfo=dt_timezone.utc)
    displayed = tenant_time(stored, tenant)
    assert displayed.hour == expected_hour
    assert displayed.minute == 30
    assert displayed.timestamp() == stored.timestamp()

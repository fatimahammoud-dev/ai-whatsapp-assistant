"""Focused E/F regression tests; no live provider calls."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest
from django.utils import timezone

from conversations.models import Conversation, EndUser, Message
from integrations.calendar.base import CalendarProviderError, TimeSlot
from integrations.calendar.google import GoogleCalendarProvider
from integrations.calendar.outlook import OutlookCalendarProvider
from integrations.customer_replies import (
    language_for,
    render_availability,
    requires_booking_lookup,
)
from tenants.models import Tenant


@pytest.fixture
def conversation(db):
    tenant = Tenant.objects.create(
        business_name="EF Regression", vertical="other", language_defaults=["French"]
    )
    customer = EndUser.objects.create(tenant=tenant, phone_number="96170000001")
    return Conversation.objects.create(tenant=tenant, end_user=customer)


@pytest.mark.parametrize(
    "message, expected",
    [
        ("shou? in English", "en"),
        ("بدي موعد in French", "fr"),
        ("Please answer in Arabic", "ar"),
        ("بدي الرد بحروف لاتينية", "arabizi"),
        ("بدي موعد", "ar"),
        ("baddi maw3ad", "arabizi"),
        ("bonjour", "fr"),
        ("my appointment", "en"),
        ("?", "fr"),
    ],
)
def test_language_priority(conversation, message, expected):
    assert language_for(message, conversation) == expected


def test_personal_arabic_lookup():
    assert requires_booking_lookup("شو موعدي؟", "")


def test_deterministic_local_availability(conversation):
    slot = TimeSlot(
        datetime(2030, 1, 1, 8, tzinfo=UTC), datetime(2030, 1, 1, 8, 30, tzinfo=UTC)
    )
    assert "10:00" in render_availability(
        [slot], language="ar", tenant=conversation.tenant
    )
    assert "متاحة" in render_availability(
        [slot], language="ar", tenant=conversation.tenant
    )
    assert "Aucun" in render_availability([], language="fr", tenant=conversation.tenant)


def test_timestamp_tracks_messages_not_full_saves(conversation):
    stale = Conversation.objects.get(pk=conversation.pk)
    msg = Message.objects.create(
        conversation=conversation,
        direction="inbound",
        message_type="text",
        content="Hello",
    )
    stale.memory_summary = "preferences"
    stale.save()
    stale.refresh_from_db()
    assert stale.last_message_at == msg.created_at
    stale.status = "closed"
    stale.save(update_fields=["status"])
    stale.refresh_from_db()
    assert stale.last_message_at == msg.created_at
    outbound = Message.objects.create(
        conversation=conversation,
        direction="outbound",
        message_type="text",
        content="Hello",
    )
    stale.refresh_from_db()
    assert stale.last_message_at == outbound.created_at


@pytest.mark.parametrize(
    "provider_cls,module,base,subject_key",
    [
        (
            GoogleCalendarProvider,
            "google",
            "https://www.googleapis.com/calendar/v3/calendars/",
            "summary",
        ),
        (
            OutlookCalendarProvider,
            "outlook",
            "https://graph.microsoft.com/v1.0/me/calendars/",
            "subject",
        ),
    ],
)
def test_provider_lifecycle(provider_cls, module, base, subject_key):
    provider = provider_cls()
    connection = SimpleNamespace(
        external_calendar_id="my/cal",
        access_token=b"fake",
        token_expires_at=timezone.now() + timedelta(hours=1),
    )
    slot = TimeSlot(
        datetime(2030, 1, 1, 8, tzinfo=UTC), datetime(2030, 1, 1, 8, 30, tzinfo=UTC)
    )
    url = base + "my%2Fcal/events/event%2Fid"
    with patch(
        f"integrations.calendar.{module}.request_json",
        side_effect=[{"id": "event/id"}, {"id": "event/id"}, {}],
    ) as req:
        assert provider.get_event(connection, "event/id")["id"] == "event/id"
        assert (
            provider.update_event(connection, "event/id", slot, "Appointment")
            == "event/id"
        )
        provider.delete_event(connection, "event/id")
    assert req.call_args_list[0].args == (url,)
    assert req.call_args_list[1].kwargs["method"] == "PATCH"
    assert req.call_args_list[1].kwargs["payload"][subject_key] == "Appointment"
    assert req.call_args_list[2].kwargs["method"] == "DELETE"
    assert all(call.args == (url,) for call in req.call_args_list)


@pytest.mark.parametrize(
    "provider_cls,module",
    [(GoogleCalendarProvider, "google"), (OutlookCalendarProvider, "outlook")],
)
def test_provider_refresh_once_on_401(provider_cls, module):
    provider = provider_cls()
    connection = SimpleNamespace(
        external_calendar_id="calendar",
        access_token=b"fake",
        token_expires_at=timezone.now() + timedelta(hours=1),
    )
    error = CalendarProviderError("rejected")
    error.__cause__ = HTTPError(
        "https://example.invalid", 401, "Unauthorized", {}, None
    )
    with (
        patch.object(provider, "refresh_access_token") as refresh,
        patch(
            f"integrations.calendar.{module}.request_json", side_effect=[error, error]
        ) as req,
    ):
        with pytest.raises(CalendarProviderError):
            provider.delete_event(connection, "event")
    assert refresh.call_count == 1
    assert req.call_count == 2


@pytest.mark.parametrize("status", [403, 404, 409, 429, 500])
def test_delete_does_not_hide_uncertain_or_permanent_errors(status):
    provider = GoogleCalendarProvider()
    connection = SimpleNamespace(
        external_calendar_id="calendar",
        access_token=b"fake",
        token_expires_at=timezone.now() + timedelta(hours=1),
    )
    error = CalendarProviderError("rejected")
    error.__cause__ = HTTPError("https://example.invalid", status, "Rejected", {}, None)
    with patch("integrations.calendar.google.request_json", side_effect=error) as req:
        with pytest.raises(CalendarProviderError):
            provider.delete_event(connection, "event")
    assert req.call_count == 1


@pytest.mark.django_db
def test_prior_memory_is_bounded_and_customer_scoped(conversation):
    from integrations.agent.openrouter import OpenRouterAgent

    conversation.tenant.memory_summary_max_chars = 100
    conversation.tenant.save(update_fields=["memory_summary_max_chars"])
    Conversation.objects.create(
        tenant=conversation.tenant,
        end_user=conversation.end_user,
        status="closed",
        memory_summary="prior-preference",
    )
    other = EndUser.objects.create(
        tenant=conversation.tenant, phone_number="96170000002"
    )
    Conversation.objects.create(
        tenant=conversation.tenant,
        end_user=other,
        memory_summary="other-customer-private",
    )
    tenant2 = Tenant.objects.create(business_name="other tenant", vertical="other")
    customer2 = EndUser.objects.create(
        tenant=tenant2, phone_number=conversation.end_user.phone_number
    )
    Conversation.objects.create(
        tenant=tenant2, end_user=customer2, memory_summary="other-tenant-private"
    )
    agent = OpenRouterAgent(client=Mock())
    history = agent._build_messages(conversation, [])
    assert "prior-preference" in str(history)
    assert "other-customer-private" not in str(history)
    assert "other-tenant-private" not in str(history)
    assert all(item["role"] != "system" for item in history)
    conversation.tenant.memory_enabled = False
    assert "prior-preference" not in str(agent._build_messages(conversation, []))


@pytest.mark.django_db
def test_sensitive_vertical_excludes_prior_raw_summary(conversation):
    from integrations.agent.openrouter import OpenRouterAgent

    conversation.tenant.vertical = "doctor"
    Conversation.objects.create(
        tenant=conversation.tenant,
        end_user=conversation.end_user,
        status="closed",
        memory_summary="private-history",
    )
    assert "private-history" not in str(
        OpenRouterAgent(client=Mock())._build_messages(conversation, [])
    )


@pytest.mark.parametrize(
    "mode, hour, expected",
    [
        ("naive", 9, "09:00"),
        ("utc", 9, "11:00"),
        ("local", 9, "09:00"),
    ],
)
def test_availability_timezone_contract(mode, hour, expected):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Asia/Beirut")
    start = datetime(2030, 1, 15, hour)

    if mode == "utc":
        start = start.replace(tzinfo=timezone.utc)
    elif mode == "local":
        start = start.replace(tzinfo=zone)

    slot = TimeSlot(
        start=start,
        end=start + timedelta(minutes=30),
    )

    tenant = SimpleNamespace(timezone="Asia/Beirut")

    assert (
        render_availability(
            [slot],
            language="en",
            tenant=tenant,
        )
        == "Available appointment times: 2030-01-15 " + expected
    )

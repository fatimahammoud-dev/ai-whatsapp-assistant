from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from bookings.models import Booking, Service
from conversations.models import Conversation, EndUser, Message
from integrations.agent.base import AgentResponse
from integrations.booking_flow import availability_page
from integrations.calendar.base import TimeSlot
from integrations.tasks import process_buffered_messages
from tenants.models import Tenant


def slots(day=7, count=16, minutes=30):
    start = datetime(2032, 1, day, 9, tzinfo=ZoneInfo("Asia/Beirut"))
    return [
        TimeSlot(
            start + timedelta(minutes=minutes * i),
            start + timedelta(minutes=minutes * (i + 1)),
        )
        for i in range(count)
    ]


def test_full_day_and_bounds():
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    page, day, more = availability_page(slots(), tenant)
    assert len(page) == 16 and day == "2032-01-07" and not more
    assert page[-1].start.hour == 16 and page[-1].start.minute == 30
    assert not availability_page(slots(), tenant, exact_time="08:00")[0]
    assert len(availability_page(slots(), tenant, after_time="14:00")[0]) == 5
    assert (
        len(availability_page(slots() + slots(8), tenant, exact_time="09:30")[0]) == 2
    )


def test_same_day_pagination():
    tenant = SimpleNamespace(timezone="Asia/Beirut")
    all_slots = slots(count=120, minutes=1)
    first, _, more = availability_page(all_slots, tenant)
    assert more and len(first) == 96
    rest, day, more = availability_page(
        all_slots, tenant, cursor=first[-1].start.isoformat()
    )
    assert day == "2032-01-07" and not more and len(rest) == 24
    assert first + rest == all_slots


@pytest.mark.django_db
def test_full_day_actual_database_and_followup(monkeypatch, settings):
    now = datetime(2032, 1, 1, 8, tzinfo=ZoneInfo("Asia/Beirut"))
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    tenant = Tenant.objects.create(
        business_name="Recovery QA",
        vertical="other",
        timezone="Asia/Beirut",
        working_hours={"wed": ["09:00", "17:00"], "thu": ["09:00", "17:00"]},
        language_defaults=["ar"],
    )
    service = Service.objects.create(tenant=tenant, name="General", duration_minutes=30)
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000009")
    c = Conversation.objects.create(tenant=tenant, end_user=user)
    agent = Mock()
    send = Mock()
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    monkeypatch.setattr("integrations.tasks.send_text_message", send)

    def turn(text, args):
        agent.respond.return_value = AgentResponse(
            action="tool_call", tool="check_availability", tool_args=args
        )
        m = Message.objects.create(
            conversation=c,
            direction=Message.Direction.INBOUND,
            message_type=Message.MessageType.TEXT,
            content=text,
        )
        process_buffered_messages(tenant.pk, user.pk, [m])
        c.refresh_from_db()
        return c.pending_intent_state

    st = turn(
        "شو عندكن الأربعاء؟",
        {"date": "2032-01-07", "service_name": service.name, "time_preference": "any"},
    )
    assert len(st["offered_slots"]) == 16
    st = turn("ما في غير هول؟", {"next_options": True})
    assert len(st["offered_slots"]) == 16 and st["last_offered_date"] == "2032-01-07"
    st = turn("الساعة ٨؟", {"date": "2032-01-07", "time": "08:00"})
    assert not st["offered_slots"] and "08:00" in send.call_args.args[1]
    st = turn("غير نهار بس نفس الساعة", {"different_day": True})
    assert not st["offered_slots"]
    st = turn("الأربعاء بعد ٢", {"date": "2032-01-07", "after_time": "14:00"})
    assert len(st["offered_slots"]) == 5
    assert not Booking.objects.filter(tenant=tenant).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "args,expected_start,expected_end",
    [
        ({"next_options": True}, "2032-01-08", "2032-01-15"),
        ({"next_options": True, "date": "2032-01-07"}, "2032-01-07", "2032-01-08"),
        ({"next_options": True, "time": "10:30"}, "2032-01-07", "2032-01-08"),
    ],
)
def test_empty_search_continuation_respects_explicit_constraints(
    monkeypatch, args, expected_start, expected_end
):
    tenant = Tenant.objects.create(
        business_name="Empty cursor recovery", vertical="other", timezone="Asia/Beirut"
    )
    user = EndUser.objects.create(tenant=tenant, phone_number="96170000019")
    c = Conversation.objects.create(
        tenant=tenant,
        end_user=user,
        status=Conversation.Status.AWAITING_USER,
        pending_intent_state={
            "intent": "booking",
            "date": "2032-01-07",
            "availability_day": "2032-01-07",
            "search_cursor_date": "2032-01-07",
            "offered_slots": [],
            "availability_more": False,
        },
    )
    agent = Mock()
    agent.respond.return_value = AgentResponse(
        action="tool_call", tool="check_availability", tool_args=args
    )
    ranges = []

    def dispatch(name, **kwargs):
        assert name == "check_availability"
        ranges.append(kwargs["date_range"])
        return []

    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    monkeypatch.setattr("integrations.tasks.dispatch_tool", dispatch)
    monkeypatch.setattr("integrations.tasks.send_text_message", Mock())
    msg = Message.objects.create(
        conversation=c,
        direction=Message.Direction.INBOUND,
        message_type=Message.MessageType.TEXT,
        content="Other options?",
    )
    process_buffered_messages(tenant.pk, user.pk, [msg])
    assert len(ranges) == 1
    assert ranges[0].start.date().isoformat() == expected_start
    assert ranges[0].end.date().isoformat() == expected_end
    c.refresh_from_db()
    assert c.pending_intent_state["offered_slots"] == []
    assert not Booking.objects.filter(tenant=tenant).exists()

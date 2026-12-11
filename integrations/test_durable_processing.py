from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import transaction
from django.utils import timezone

from conversations.models import Conversation, EndUser, Message
from integrations.agent.base import AgentResponse
from integrations.delivery import deliver
from integrations.models import InboundWork, OutboundDelivery
from integrations.read_batch import execute_reads
from integrations.views import _receive
from integrations.whatsapp import Submission, _http_failure
from integrations.work import StaleClaim, claim, finish, owning, process_conversation
from tenants.models import Tenant


@pytest.fixture
def chat(db):
    tenant = Tenant.objects.create(
        business_name="Studio", vertical="other", phone_number_id="studio"
    )
    user = EndUser.objects.create(tenant=tenant, phone_number="12345")
    return Conversation.objects.create(tenant=tenant, end_user=user)


def inbound(chat, text="Hello"):
    msg = Message.objects.create(
        conversation=chat, content=text, direction="inbound", message_type="text"
    )
    return InboundWork.objects.create(message=msg)


def test_expired_worker_cannot_finish_and_new_arrivals_keep_their_own_batch(chat):
    original = inbound(chat)
    first = claim(chat.pk)
    new = inbound(chat)
    assert claim(chat.pk) is None
    InboundWork.objects.filter(pk=original.pk).update(
        available_at=timezone.now() - timedelta(seconds=1)
    )
    second = claim(chat.pk)
    assert second[0] == first[0] and second[1] != first[1]
    with owning(first), pytest.raises(StaleClaim):
        finish(chat, "stale")
    with owning(second):
        finish(chat, "current")
    assert OutboundDelivery.objects.get().content == "current"
    assert claim(chat.pk)[2] == [new.message_id]


def test_reconcile_without_redis_processes_once(chat, monkeypatch):
    work = inbound(chat)
    agent = Mock()
    agent.respond.return_value = AgentResponse("reply", text="Hello")
    monkeypatch.setattr("integrations.tasks._get_agent", lambda: agent)
    submit = Mock(return_value=Submission("sent", provider_id="provider-test-accepted"))
    monkeypatch.setattr("integrations.delivery.submit_text", submit)
    process_conversation(chat.pk)
    process_conversation(chat.pk)
    work.refresh_from_db()
    assert work.status == "done"
    agent.respond.assert_called_once()
    submit.assert_called_once()
    assert (
        Message.objects.filter(conversation=chat, direction="outbound").get().content
        == "Hello"
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_http_failure(403, {}, 0), "failed"),
        (_http_failure(429, {"Retry-After": "60"}, 0), "pending"),
        (Submission("unknown", "unverified_response"), "unknown"),
    ],
)
def test_retry_classification(chat, monkeypatch, result, expected):
    job = OutboundDelivery.objects.create(
        conversation=chat, logical_key=uuid4(), content="test"
    )
    submit = Mock(return_value=result)
    monkeypatch.setattr("integrations.delivery.submit_text", submit)
    deliver(job.pk)
    deliver(job.pk)
    job.refresh_from_db()
    assert job.status == expected and job.attempts == 1
    if expected == "pending":
        assert job.available_at > timezone.now() + timedelta(seconds=58)
    submit.assert_called_once()
    assert not Message.objects.filter(direction="outbound").exists()


def test_multiple_callback_items_and_rollback(
    chat, django_capture_on_commit_callbacks, monkeypatch
):
    publish = Mock()
    monkeypatch.setattr("integrations.views.buffer_inbound_message", publish)

    def chunk(key):
        return {
            "value": {
                "metadata": {"phone_number_id": "studio"},
                "messages": [
                    {"id": key, "type": "text", "text": {"body": key}, "from": "12345"}
                ],
            }
        }

    payload = {
        "entry": [
            {"changes": [chunk("one"), chunk("two")]},
            {"changes": [chunk("three")]},
        ]
    }
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError), transaction.atomic():
            _receive(payload)
            raise RuntimeError
    publish.assert_not_called()
    assert InboundWork.objects.count() == 0
    with django_capture_on_commit_callbacks(execute=True):
        assert _receive(payload)
        assert _receive(payload)
    assert InboundWork.objects.count() == 3 and publish.call_count == 3


def test_read_batch_preserves_each_result_and_handles_failure(chat, monkeypatch):
    calls = [
        AgentResponse("tool_call", tool="get_customer_bookings"),
        AgentResponse("tool_call", tool="check_availability"),
    ]
    from integrations.calendar.base import CalendarProviderError

    monkeypatch.setattr(
        "integrations.read_batch.dispatch_tool", Mock(side_effect=CalendarProviderError)
    )
    lines = execute_reads(calls, chat, "en").splitlines()
    assert lines == [
        "No matching appointment was found.",
        "I could not verify your appointments right now. Please try again.",
    ]
    assert not OutboundDelivery.objects.exists()

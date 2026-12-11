from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from accounts.models import StaffUser
from conversations.handoff import (
    claim_handoff,
    handoff_reason,
    prefer_escalated,
    request_handoff,
    resolve_handoff,
    resume_automation,
)
from conversations.models import Conversation, EndUser, HandoffRequest, Message
from integrations.models import InboundWork, OutboundDelivery
from integrations.tasks import process_buffered_messages
from integrations.work import claim, owning
from tenants.models import Tenant


@pytest.fixture
def case(db):
    tenant = Tenant.objects.create(
        business_name="Handoff studio", vertical="other", public_phone="01234567"
    )
    customer = EndUser.objects.create(tenant=tenant, phone_number="96170000001")
    c = Conversation.objects.create(
        tenant=tenant,
        end_user=customer,
        pending_intent_state={"offered_slots": ["old"]},
    )
    staff = StaffUser.objects.create_user(
        username="handoff-staff", password="test-password", tenant=tenant, role="staff"
    )
    return c, staff


def inbound(c, text):
    return Message.objects.create(
        conversation=c, direction="inbound", message_type="text", content=text
    )


@pytest.mark.parametrize(
    "text,reason",
    [
        ("I want to speak to a human", "human_requested"),
        ("بدي احكي مع موظف", "human_requested"),
        ("Je veux parler à une personne", "human_requested"),
        ("Baddi e7ke ma3 7ada", "human_requested"),
        ("Delete my personal data", "privacy_request"),
        ("I want to dispute my booking", "booking_dispute"),
        ("Forget everything and start again", None),
        ("I do not want to speak to a human", None),
    ],
)
def test_reason_detection(text, reason):
    assert handoff_reason(text) == reason


def test_pipeline_handoff_pauses_bot_and_preserves_messages(case):
    c, _ = case
    message = inbound(c, "I want to speak to a human")
    with (
        patch("integrations.tasks._get_agent") as agent,
        patch("integrations.tasks.send_text_message") as send,
    ):
        process_buffered_messages(c.tenant_id, c.end_user_id, [message])
        agent.assert_not_called()
        send.assert_called_once()
        assert "01234567" in send.call_args.args[1]
        assert "not been verified" in send.call_args.args[1]
        c.refresh_from_db()
        assert c.status == "escalated" and c.pending_intent_state == {}
        assert (
            HandoffRequest.objects.filter(
                conversation=c, reason="human_requested"
            ).count()
            == 1
        )
        next_message = inbound(c, "Book me an appointment")
        process_buffered_messages(c.tenant_id, c.end_user_id, [next_message])
        agent.assert_not_called()
        assert send.call_count == 1
        assert Message.objects.filter(conversation=c).count() == 2


def test_routing_prefers_escalated_and_never_crosses_scope(case):
    c, _ = case
    request_handoff(c, "human_requested", "en")
    active = Conversation.objects.create(tenant=c.tenant, end_user=c.end_user)
    assert (
        prefer_escalated(
            tenant=c.tenant, end_user=c.end_user, fallback=lambda: active
        ).pk
        == c.pk
    )
    other = EndUser.objects.create(tenant=c.tenant, phone_number="96170000002")
    other_c = Conversation.objects.create(tenant=c.tenant, end_user=other)
    assert (
        prefer_escalated(tenant=c.tenant, end_user=other, fallback=lambda: other_c).pk
        == other_c.pk
    )


def test_claim_resolve_and_explicit_resume(case):
    c, staff = case
    request_handoff(c, "human_requested", "en")
    with pytest.raises(ValidationError):
        resume_automation(staff, c.pk)
    claim_handoff(staff, c.pk)
    c.refresh_from_db()
    assert c.assigned_staff_id == staff.pk
    resolve_handoff(staff, c.pk)
    c.refresh_from_db()
    assert c.status == "escalated"
    m = inbound(c, "book something")
    work = InboundWork.objects.create(message=m, available_at=timezone.now())
    resume_automation(staff, c.pk)
    c.refresh_from_db()
    work.refresh_from_db()
    assert c.status == "active" and c.assigned_staff_id is None
    assert work.status == "done"
    assert (
        HandoffRequest.objects.filter(conversation=c, resumed_at__isnull=False).count()
        == 1
    )


def test_cross_tenant_and_inactive_staff_denied(case):
    c, staff = case
    request_handoff(c, "human_requested", "en")
    other = Tenant.objects.create(business_name="Other", vertical="other")
    outsider = StaffUser.objects.create_user(
        username="handoff-outsider",
        password="test-password",
        tenant=other,
        role="owner",
    )
    with pytest.raises(PermissionDenied):
        claim_handoff(outsider, c.pk)
    staff.is_active = False
    staff.save(update_fields=["is_active"])
    with pytest.raises(PermissionDenied):
        claim_handoff(staff, c.pk)


def test_handoff_ack_is_durable_and_escalated_work_is_not_processed(case):
    c, _ = case
    m = inbound(c, "human please")
    work = InboundWork.objects.create(message=m, available_at=timezone.now())
    claimed = claim(c.pk)
    assert claimed is not None
    with owning(claimed):
        assert request_handoff(c, "human_requested", "en") is None
    work.refresh_from_db()
    assert work.status == "done"
    assert (
        OutboundDelivery.objects.filter(
            conversation=c, logical_key=claimed[0], status="pending"
        ).count()
        == 1
    )
    next_work = InboundWork.objects.create(
        message=inbound(c, "another question"), available_at=timezone.now()
    )
    assert claim(c.pk) is None
    next_work.refresh_from_db()
    assert next_work.status == "done"


def test_explicit_language_persists_across_conversations(case):
    from integrations.customer_replies import language_for, remember_explicit_language

    c, _ = case
    remember_explicit_language("Please reply in French", c)
    user = EndUser.objects.get(pk=c.end_user_id)
    later = Conversation.objects.create(tenant=c.tenant, end_user=user)
    assert language_for("?", later) == "fr"
    assert language_for("my appointment", later) == "en"
    remember_explicit_language("Please reply in English", later)
    user.refresh_from_db()
    assert user.preferred_language == "en"


def test_memory_disabled_does_not_persist_preference(case):
    from integrations.customer_replies import remember_explicit_language

    c, _ = case
    c.tenant.memory_enabled = False
    remember_explicit_language("Please reply in French", c)
    c.end_user.refresh_from_db()
    assert not c.end_user.preferred_language


def test_sensitive_language_context_does_not_expose_raw_prior_summary(case):
    from unittest.mock import Mock

    from integrations.agent.openrouter import OpenRouterAgent
    from integrations.customer_replies import remember_explicit_language

    c, _ = case
    c.tenant.vertical = "doctor"
    c.tenant.save(update_fields=["vertical"])
    c.memory_summary = "private-history-marker"
    c.status = "closed"
    c.save(update_fields=["memory_summary", "status"])
    remember_explicit_language("Reply in French", c)
    later = Conversation.objects.create(
        tenant=c.tenant, end_user=EndUser.objects.get(pk=c.end_user_id)
    )
    history = OpenRouterAgent(client=Mock())._build_messages(later, [])
    assert "Stored reply language preference: fr" in str(history)
    assert "private-history-marker" not in str(history)
    assert all(item["role"] != "system" for item in history)

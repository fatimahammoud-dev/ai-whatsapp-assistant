"""Tenant-scoped human control and durable handoff acknowledgements."""

import re

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from bookings.models import BookingOperation
from conversations.models import Conversation, HandoffRequest


def prefer_escalated(*, fallback, **scope):
    """Use the exact sender/tenant scope of the existing webhook resolver."""
    if not (
        (set(scope) & {"tenant", "tenant_id"})
        and (set(scope) & {"end_user", "end_user_id"})
    ):
        raise ValueError("A tenant and customer scope are required")
    return (
        Conversation.objects.filter(**scope, status=Conversation.Status.ESCALATED)
        .filter(tenant_id=F("end_user__tenant_id"))
        .order_by("-last_message_at", "-pk")
        .first()
        or fallback()
    )


def handoff_reason(text):
    normalized = " ".join(text.casefold().strip().split())
    if re.search(
        r"\b(?:don't|do not|no need to)\s+(?:want to |need to )?(?:speak|talk|contact|transfer)|\b(?:don't|do not)\s+(?:want|need)\s+(?:a |an |the )?(?:human|person|staff|receptionist)",  # noqa: E501
        normalized,
    ):
        return None
    if re.search(
        r"\b(?:delete|erase|remove)\s+(?:all\s+)?my\s+(?:personal\s+)?(?:data|account)\b|احذف بياناتي|حذف بياناتي|supprimez mes données",  # noqa: E501
        normalized,
    ):
        return "privacy_request"
    if re.search(
        r"\b(?:speak|talk|connect|transfer)\s+(?:me\s+)?(?:to|with)\s+(?:a |an |the )?(?:human|person|staff|manager|receptionist|real person)\b|\b(?:human agent|human assistance|real person) please\b|\b(?:need|want|request) (?:a |an )?(?:human agent|human assistance|real person)\b|^(?:human|human please|staff|receptionist)[.!?]?$|بدي احكي مع موظف|بدي أحكي مع موظف|بدي احكي مع حدا|بدي أحكي مع حدا|بدي حدا من الموظفين|parler à (?:une personne|un humain|un conseiller)|parler avec (?:une personne|un conseiller)|baddi e7ke ma3 7ada|bade e7ke ma3 7ada",  # noqa: E501
        normalized,
    ):
        return "human_requested"
    if re.search(
        r"\bi (?:want|need) to dispute my (?:appointment|booking)\b|بدي اعترض على موعدي|بدي أعترض على موعدي",  # noqa: E501
        normalized,
    ):
        return "booking_dispute"
    return None


REPLIES = {
    "en": "Your request for human assistance has been recorded. Automated replies are paused. A staff notification has not been verified.",  # noqa: E501
    "ar": "سجّلنا طلبك للمساعدة من موظّف. وقفنا الردود الآلية. ما عنا تأكيد إنو الموظّف استلم إشعار.",  # noqa: E501
    "fr": "Votre demande d’assistance humaine a été enregistrée. Les réponses automatiques sont suspendues. La notification du personnel n’est pas confirmée.",  # noqa: E501
    "arabizi": "Sajjalna talab el mosa3ade men mwazzaf. Wa2afna el roudoud el 2aliye. Ma 3anna ta2kid enno el mwazzaf weslo ish3ar.",  # noqa: E501
}
CONTACT = {
    "en": "Business contact:",
    "ar": "التواصل مع المؤسسة:",
    "fr": "Contact de l’établissement :",
    "arabizi": "Tawasol ma3 el business:",
}


def render_handoff(tenant, language):
    language = language if language in REPLIES else "en"
    details = " / ".join(
        str(value).strip()
        for value in (tenant.public_phone, tenant.public_email)
        if value
    )
    return REPLIES[language] + (
        "\n" + CONTACT[language] + " " + details if details else ""
    )


@transaction.atomic
def request_handoff(conversation, reason, language):
    from integrations.work import current_claim, finish, lock_claim

    if reason not in {"human_requested", "privacy_request", "booking_dispute"}:
        raise ValidationError("Unsupported handoff reason")
    c = (
        Conversation.objects.select_for_update(of=("self",))
        .select_related("tenant", "end_user")
        .get(
            pk=conversation.pk,
            tenant_id=conversation.tenant_id,
            end_user_id=conversation.end_user_id,
        )
    )
    if c.end_user.tenant_id != c.tenant_id or not c.tenant.is_active:
        raise PermissionDenied
    lock_claim()
    if c.status == Conversation.Status.ESCALATED:
        return None
    if c.status not in (Conversation.Status.ACTIVE, Conversation.Status.AWAITING_USER):
        raise PermissionDenied
    HandoffRequest.objects.create(conversation=c, reason=reason)
    BookingOperation.objects.filter(
        tenant_id=c.tenant_id,
        end_user_id=c.end_user_id,
        conversation=c,
        actor__isnull=True,
        status="proposed",
    ).update(status="superseded")
    reply = render_handoff(c.tenant, language)
    # Save the acknowledgement and mark inbound work done in the same transaction.
    # The existing worker delivers the outbox after commit.
    if current_claim.get():
        finish(c, reply)
    c.status = Conversation.Status.ESCALATED
    c.pending_intent_state = {}
    c.assigned_staff = None
    c.save(update_fields=["status", "pending_intent_state", "assigned_staff"])
    conversation.status = c.status
    conversation.pending_intent_state = {}
    conversation.assigned_staff = None
    return None if current_claim.get() else reply


def _staff_context(actor, conversation_id):
    from accounts.models import StaffUser

    staff = StaffUser.objects.filter(
        pk=getattr(actor, "pk", None),
        is_active=True,
        role__in=["owner", "staff"],
        tenant__isnull=False,
    ).first()
    if staff is None:
        raise PermissionDenied
    c = (
        Conversation.objects.select_for_update()
        .filter(
            pk=conversation_id,
            tenant_id=staff.tenant_id,
            end_user__tenant_id=staff.tenant_id,
            status=Conversation.Status.ESCALATED,
        )
        .first()
    )
    if c is None or not c.tenant.is_active:
        raise PermissionDenied
    request = (
        HandoffRequest.objects.select_for_update()
        .filter(conversation=c, resumed_at__isnull=True)
        .first()
    )
    if request is None:
        raise ValidationError("No active handoff request")
    if c.assigned_staff_id not in (None, staff.pk) and staff.role != "owner":
        raise PermissionDenied
    return staff, c, request


@transaction.atomic
def claim_handoff(actor, conversation_id):
    staff, c, request = _staff_context(actor, conversation_id)
    if request.resolved_at is not None:
        raise ValidationError("Handoff already resolved")
    c.assigned_staff = staff
    c.save(update_fields=["assigned_staff"])
    return request


@transaction.atomic
def resolve_handoff(actor, conversation_id):
    staff, c, request = _staff_context(actor, conversation_id)
    if not c.assigned_staff_id:
        raise ValidationError("Claim the handoff first")
    if request.resolved_at is None:
        request.resolved_at = timezone.now()
        request.resolved_by = staff
        request.save(update_fields=["resolved_at", "resolved_by"])
    return request


@transaction.atomic
def resume_automation(actor, conversation_id):
    from integrations.models import InboundWork

    staff, c, request = _staff_context(actor, conversation_id)
    if request.resolved_at is None:
        raise ValidationError("Resolve the handoff before resuming automation")
    # Inbound messages accumulated under human control must never replay as bot commands.  # noqa: E501
    InboundWork.objects.filter(
        message__conversation=c, status__in=["pending", "processing"]
    ).update(status="done")
    request.resumed_at = timezone.now()
    request.resumed_by = staff
    request.save(update_fields=["resumed_at", "resumed_by"])
    c.status = Conversation.Status.ACTIVE
    c.assigned_staff = None
    c.pending_intent_state = {}
    c.save(update_fields=["status", "assigned_staff", "pending_intent_state"])
    return request

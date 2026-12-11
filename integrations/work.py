"""Durable batch membership and fencing for conversation processing."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from functools import wraps
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from conversations.models import Conversation, Message
from integrations.models import InboundWork, OutboundDelivery

current_claim = ContextVar("conversation_work_claim", default=None)
MAX_ATTEMPTS = 5


class StaleClaim(Exception):
    """Another worker owns the batch or the lease has expired."""


@transaction.atomic
def claim(conversation_id):
    conversation = Conversation.objects.select_for_update().get(pk=conversation_id)
    rows = InboundWork.objects.filter(message__conversation=conversation).exclude(
        status__in=["done", "failed"]
    )
    if not conversation.tenant.is_active or conversation.status not in (
        "active",
        "awaiting_user",
    ):
        rows.update(status="done")
        return None
    head = rows.order_by("message__created_at", "message_id").first()
    if not head or head.available_at > timezone.now():
        return None
    if head.batch is None and head.message.created_at > timezone.now() - timedelta(
        seconds=20
    ):
        if rows.filter(batch__isnull=True, available_at__gt=timezone.now()).exists():
            return None
    membership = head.batch or uuid4()
    if head.batch:
        group = rows.filter(batch=membership)
    else:
        group = rows.filter(batch__isnull=True)
    ids = list(
        group.order_by("message__created_at", "message_id").values_list(
            "message_id", flat=True
        )[:32]
    )
    selected = rows.filter(message_id__in=ids)
    if head.attempts >= MAX_ATTEMPTS:
        selected.update(status="failed", last_error="attempt_limit")
        return None
    lease = uuid4()
    selected.update(
        batch=membership,
        lease=lease,
        status="processing",
        attempts=F("attempts") + 1,
        available_at=timezone.now() + timedelta(minutes=3),
    )
    return membership, lease, ids


@contextmanager
def owning(claimed):
    token = current_claim.set(claimed)
    try:
        yield
    finally:
        current_claim.reset(token)


def lock_claim():
    claimed = current_claim.get()
    if not claimed:
        return
    batch, lease, _ = claimed
    row = (
        InboundWork.objects.select_for_update()
        .filter(batch=batch, lease=lease)
        .order_by("pk")
        .first()
    )
    if row is None or row.status != "processing" or row.available_at <= timezone.now():
        raise StaleClaim
    if not Conversation.objects.filter(
        pk=row.message.conversation_id,
        status__in=[Conversation.Status.ACTIVE, Conversation.Status.AWAITING_USER],
    ).exists():
        raise StaleClaim


def fenced(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if not current_claim.get():
            return function(*args, **kwargs)
        with transaction.atomic():
            lock_claim()
            return function(*args, **kwargs)

    return wrapped


def newer_customer_turn(conversation):
    """Called in the mutation transaction, after acquiring the current work fence."""
    claim_state = current_claim.get()
    if not claim_state or conversation is None:
        return False
    Conversation.objects.select_for_update().only("pk").get(pk=conversation.pk)
    return Message.objects.filter(
        conversation=conversation,
        direction=Message.Direction.INBOUND,
        pk__gt=max(claim_state[2]),
    ).exists()


@fenced
def store_change_reply(conversation, result):
    if current_claim.get():
        from integrations.booking_proposals import render_operation
        from integrations.customer_replies import language_for

        batch, _, message_ids = current_claim.get()
        turn = " ".join(
            value or ""
            for value in Message.objects.filter(
                pk__in=message_ids, conversation=conversation
            )
            .order_by("created_at", "pk")
            .values_list("content", flat=True)
        )
        OutboundDelivery.objects.get_or_create(
            logical_key=batch,
            defaults={
                "conversation": conversation,
                "content": render_operation(
                    result,
                    conversation.tenant,
                    language=language_for(turn, conversation),
                ),
            },
        )
        Conversation.objects.filter(pk=conversation.pk).update(
            pending_intent_state={}, status="active"
        )


@fenced
def save_conversation(conversation, fields):
    conversation.save(update_fields=fields)


@transaction.atomic
def finish(conversation, content):
    batch, lease, _ = current_claim.get()
    lock_claim()
    delivery, _ = OutboundDelivery.objects.get_or_create(
        logical_key=batch, defaults={"conversation": conversation, "content": content}
    )
    InboundWork.objects.filter(batch=batch, lease=lease).update(status="done")
    return delivery.pk


def process_conversation(conversation_id):
    from integrations.tasks import process_buffered_messages

    claimed = claim(conversation_id)
    if not claimed:
        return
    batch, lease, ids = claimed
    messages = list(
        Message.objects.filter(pk__in=ids, conversation_id=conversation_id)
        .select_related("conversation__tenant", "conversation__end_user")
        .order_by("created_at", "pk")
    )
    conversation = messages[-1].conversation
    try:
        with owning(claimed):
            saved = OutboundDelivery.objects.filter(
                logical_key=batch, conversation=conversation
            ).first()
            if saved:
                finish(conversation, saved.content)
            else:
                process_buffered_messages(
                    conversation.tenant_id, conversation.end_user_id, messages
                )
    except StaleClaim:
        return
    except Exception as exc:
        InboundWork.objects.filter(
            batch=batch, lease=lease, status="processing"
        ).update(
            status="pending",
            available_at=timezone.now() + timedelta(seconds=30),
            last_error=type(exc).__name__[:50],
        )
        return
    delivery = OutboundDelivery.objects.filter(
        logical_key=batch, status="pending"
    ).first()
    if delivery:
        from integrations.delivery import deliver

        deliver(delivery.pk)

"""Outbox delivery with bounded retries and explicit uncertain outcomes."""

import random
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from bookings.models import BookingOperation
from conversations.models import Message
from integrations.models import OutboundDelivery
from integrations.whatsapp import submit_text


def emergency_text_allowed(conversation, now):
    # Use only a provider timestamp in an authenticated stored inbound record.
    # Receipt time alone cannot distinguish a delayed/replayed webhook.
    messages = (
        Message.objects.filter(
            conversation__tenant_id=conversation.tenant_id,
            conversation__end_user_id=conversation.end_user_id,
            direction="inbound",
            created_at__gte=now - timedelta(hours=24),
            whatsapp_message_id__isnull=False,
        )
        .exclude(whatsapp_message_id="")
        .order_by("-created_at")[:20]
    )
    from datetime import datetime
    from datetime import timezone as utc

    for message in messages:
        payload = message.raw_payload
        if not isinstance(payload, dict):
            continue
        candidates = (
            [payload] if payload.get("id") == message.whatsapp_message_id else []
        )
        # Also accept the standard WhatsApp Cloud webhook envelope.
        for entry in payload.get("entry", []):
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes", []):
                if not isinstance(change, dict):
                    continue
                value = change.get("value", {})
                if not isinstance(value, dict):
                    continue
                for item in value.get("messages", []):
                    if (
                        isinstance(item, dict)
                        and item.get("id") == message.whatsapp_message_id
                    ):
                        candidates.append(item)
        for item in candidates:
            try:
                stamp = datetime.fromtimestamp(int(item["timestamp"]), tz=utc.utc)
            except (KeyError, ValueError, TypeError, OverflowError, OSError):
                continue
            if now - timedelta(hours=24) < stamp <= now:
                return True
    return False


def deliver(delivery_id):
    now = timezone.now()
    with transaction.atomic():
        job = OutboundDelivery.objects.select_for_update().get(pk=delivery_id)
        if job.status != "pending" or job.available_at > now:
            return
        # Emergency notices are business-initiated outside the verified service window.
        # This deployment has no approved-template transport; fail closed instead.
        operation = BookingOperation.objects.filter(
            pk=job.logical_key, payload__reason="emergency_closure"
        ).first()
        if operation is not None:
            if (
                operation.tenant_id != job.conversation.tenant_id
                or operation.end_user_id != job.conversation.end_user_id
            ):
                job.status = "failed"
                job.last_error = "recipient_scope_mismatch"
                job.save(update_fields=["status", "last_error"])
                return
            if not emergency_text_allowed(job.conversation, now):
                job.status = "failed"
                job.last_error = "approved_template_required"
                job.save(update_fields=["status", "last_error"])
                return
        job.status = "sending"
        job.attempts += 1
        job.available_at = now + timedelta(minutes=2)
        job.save(update_fields=["status", "attempts", "available_at"])
    # An abandoned sending claim is ambiguous: reconciliation marks it unknown.
    result = submit_text(job.conversation, job.content)
    with transaction.atomic():
        job = OutboundDelivery.objects.select_for_update().get(pk=delivery_id)
        if job.status not in {"sending", "unknown"}:
            return
        job.status = result.status
        job.last_error = result.error
        if result.status == "sent":
            job.provider_id = result.provider_id
            Message.objects.create(
                conversation=job.conversation,
                direction="outbound",
                message_type="text",
                content=job.content,
                whatsapp_message_id=result.provider_id,
            )
        elif job.status == "pending":
            if job.attempts >= 5:
                job.status = "failed"
            else:
                delay = max(result.retry_after, 2**job.attempts + random.uniform(0, 2))
                job.available_at = now + timedelta(seconds=delay)
        job.save()

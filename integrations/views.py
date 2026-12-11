import hashlib
import hmac
import json
import logging
import re
from datetime import timedelta
from functools import partial
from secrets import compare_digest

from django.conf import settings
from django.db import transaction
from django.http import (
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
)
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from conversations.handoff import prefer_escalated
from conversations.models import Conversation, EndUser, Message
from integrations.audio import (
    AudioTranscriptionError,
    transcribe_audio_message,
)
from integrations.models import InboundWork, OutboundDelivery
from integrations.tasks import buffer_inbound_message
from tenants.models import Tenant

logger = logging.getLogger(__name__)


def _has_valid_whatsapp_signature(request):
    signature = request.headers.get("X-Hub-Signature-256", "")
    app_secret = settings.META_APP_SECRET

    if not signature or not app_secret:
        return False

    expected_signature = (
        "sha256="
        + hmac.new(
            app_secret.encode("utf-8"),
            request.body,
            hashlib.sha256,
        ).hexdigest()
    )

    return hmac.compare_digest(
        signature,
        expected_signature,
    )


def _extract_whatsapp_message(payload):
    entries = payload.get("entry") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        raise ValueError("Invalid WhatsApp webhook entry")

    changes = entries[0].get("changes")
    if not isinstance(changes, list) or not changes or not isinstance(changes[0], dict):
        raise ValueError("Invalid WhatsApp webhook changes")

    value = changes[0].get("value")
    if not isinstance(value, dict):
        raise ValueError("Invalid WhatsApp webhook value")

    messages = value.get("messages")
    if (
        not isinstance(messages, list)
        or not messages
        or not isinstance(messages[0], dict)
    ):
        raise ValueError("Invalid WhatsApp webhook messages")

    message = messages[0]

    message_type = message["type"]

    if message_type == "text":
        content = message.get("text", {}).get("body", "")
        media_reference = ""
    else:
        # Audio/image content is resolved from the referenced Meta media.
        content = ""
        media_reference = message.get(
            message_type,
            {},
        ).get("id", "")

    return {
        "phone_number_id": value["metadata"]["phone_number_id"],
        "sender_phone_number": message["from"],
        "message_content": content,
        "message_type": message_type,
        "media_reference": media_reference,
        "whatsapp_message_id": message["id"],
    }


def _resolve_whatsapp_context(payload):
    message_data = _extract_whatsapp_message(payload)

    try:
        tenant = Tenant.objects.select_for_update().get(
            is_active=True,
            phone_number_id=message_data["phone_number_id"],
        )
    except Tenant.DoesNotExist:
        logger.warning(
            "Ignoring WhatsApp webhook for unrecognized business",
        )
        return None

    sender = message_data["sender_phone_number"]
    if not isinstance(sender, str) or not re.fullmatch(r"\+?[0-9]{1,15}", sender):
        raise ValueError("Invalid sender")
    digits = sender.lstrip("+")
    identities = EndUser.objects.filter(
        tenant=tenant, phone_number__in=[digits, "+" + digits]
    )
    end_user = identities.filter(phone_number=sender).first() or identities.first()
    if end_user is None:
        end_user = EndUser.objects.create(tenant=tenant, phone_number=digits)

    conversation = prefer_escalated(
        tenant=tenant,
        end_user=end_user,
        fallback=lambda: Conversation.objects.filter(
            tenant=tenant,
            end_user=end_user,
            status__in=[
                Conversation.Status.ACTIVE,
                Conversation.Status.AWAITING_USER,
            ],
        )
        .order_by("-started_at")
        .first(),
    )

    if conversation is None:
        conversation = Conversation.objects.create(
            tenant=tenant,
            end_user=end_user,
            status=Conversation.Status.ACTIVE,
        )

    return {
        "tenant": tenant,
        "end_user": end_user,
        "conversation": conversation,
        "message_content": message_data["message_content"],
    }


def _persist_inbound_message(payload, resolved_context):
    message_data = _extract_whatsapp_message(payload)

    return Message.objects.get_or_create(
        whatsapp_message_id=message_data["whatsapp_message_id"],
        defaults={
            "conversation": resolved_context["conversation"],
            "direction": Message.Direction.INBOUND,
            "message_type": message_data["message_type"],
            "content": message_data["message_content"],
            "media_reference": message_data["media_reference"],
            "raw_payload": payload,
        },
    )


def _items(payload):
    entries = payload["entry"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("Invalid entries")
    for entry in entries:
        if not entry["changes"]:
            raise ValueError("Missing changes")
        for change in entry["changes"]:
            value = change["value"]
            messages = value.get("messages", [])
            statuses = value.get("statuses", [])
            if (
                not isinstance(messages, list)
                or not isinstance(statuses, list)
                or not (messages or statuses)
            ):
                raise ValueError("Missing callback items")
            for status in statuses:
                yield None, (value["metadata"]["phone_number_id"], status)
            for msg in messages:
                scoped = dict(value, messages=[msg])
                scoped.pop("statuses", None)
                if "contacts" in value:
                    scoped["contacts"] = [
                        c for c in value["contacts"] if c.get("wa_id") == msg["from"]
                    ]
                yield dict(
                    payload, entry=[dict(entry, changes=[dict(change, value=scoped)])]
                ), None


def _publish(tenant_id, user_id, message_id):
    try:
        buffer_inbound_message(tenant_id, user_id, message_id)
    except Exception as exc:
        logger.warning(
            "Inbound publish deferred message_id=%s error_type=%s",
            message_id,
            type(exc).__name__,
        )


def _receive(payload):
    items = list(_items(payload))
    for item, callback in items:
        if callback is not None:
            phone_id, status = callback
            if not isinstance(phone_id, str) or not phone_id:
                raise ValueError("Invalid business identifier")
            if not isinstance(status, dict):
                raise ValueError("Invalid callback status")
            if not isinstance(status.get("id"), str) or not status["id"]:
                raise ValueError("Invalid status identifier")
        else:
            data = _extract_whatsapp_message(item)
            message_id = data["whatsapp_message_id"]
            if not isinstance(message_id, str) or not 0 < len(message_id) <= 255:
                raise ValueError("Invalid provider message id")
            sender = data["sender_phone_number"]
            if not isinstance(sender, str) or not re.fullmatch(
                r"\+?[0-9]{1,15}", sender
            ):
                raise ValueError("Invalid sender")
    return _receive_validated(items)


@transaction.atomic
def _receive_validated(items):
    accepted = False
    for item, callback in items:
        if callback:
            phone_id, status = callback
            if status.get("status") in ("sent", "delivered", "read", "failed"):
                OutboundDelivery.objects.filter(
                    provider_id=status["id"],
                    conversation__tenant__phone_number_id=phone_id,
                    conversation__tenant__is_active=True,
                ).update(delivery_status=status["status"])
            accepted = True
            continue
        data = _extract_whatsapp_message(item)
        if (
            not isinstance(data["whatsapp_message_id"], str)
            or not 0 < len(data["whatsapp_message_id"]) <= 255
        ):
            raise ValueError("Invalid provider message id")
        context = _resolve_whatsapp_context(item)
        if context is None:
            continue
        accepted = True
        message, created = _persist_inbound_message(item, context)
        if (
            not created
            or context["conversation"].status == Conversation.Status.ESCALATED
        ):
            continue
        if message.message_type == Message.MessageType.AUDIO:
            try:
                transcribe_audio_message(message, context["tenant"])
            except AudioTranscriptionError:
                logger.warning("Audio processing unavailable message_id=%s", message.pk)
                continue
        InboundWork.objects.create(
            message=message, available_at=timezone.now() + timedelta(seconds=5)
        )
        transaction.on_commit(
            partial(_publish, context["tenant"].pk, context["end_user"].pk, message.pk)
        )
    return accepted


@csrf_exempt
def whatsapp_webhook(request):
    if request.method == "GET":
        mode = request.GET.get("hub.mode", "")
        verify_token = request.GET.get("hub.verify_token", "")
        challenge = request.GET.get("hub.challenge", "")

        if (
            mode == "subscribe"
            and settings.WHATSAPP_VERIFY_TOKEN
            and compare_digest(
                verify_token,
                settings.WHATSAPP_VERIFY_TOKEN,
            )
        ):
            return HttpResponse(
                challenge,
                content_type="text/plain",
            )

        return HttpResponseForbidden()

    if request.method == "POST":
        # Ticket 5: signature verification happens before parsing.
        if not _has_valid_whatsapp_signature(request):
            return HttpResponseForbidden()

        try:
            payload = json.loads(request.body)
            accepted = _receive(payload)
        except (
            UnicodeDecodeError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            AttributeError,
        ):
            return HttpResponseBadRequest()
        return HttpResponse(status=200 if accepted else 404)

    return HttpResponseNotAllowed(["GET", "POST"])

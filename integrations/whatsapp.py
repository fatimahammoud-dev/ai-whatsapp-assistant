import json
import logging
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.utils import timezone

from conversations.models import Message

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v26.0"
GRAPH_API_BASE_URL = "https://graph.facebook.com"


class WhatsAppMediaDownloadError(RuntimeError):
    """Raised when WhatsApp media cannot be downloaded."""


def _access_token_text(tenant):
    """Return the tenant WhatsApp access token as text."""
    access_token = tenant.whatsapp_access_token

    if isinstance(access_token, memoryview):
        access_token = bytes(access_token)

    if isinstance(access_token, bytes):
        access_token = access_token.decode("utf-8")

    return access_token


def download_media(tenant, media_reference):
    """Download one WhatsApp media object from Meta's Graph API."""
    if not media_reference:
        raise WhatsAppMediaDownloadError(
            "Cannot download WhatsApp media without a media reference."
        )

    if not tenant.whatsapp_access_token:
        raise WhatsAppMediaDownloadError(
            "Cannot download WhatsApp media without tenant credentials."
        )

    access_token = _access_token_text(tenant)

    metadata_url = f"{GRAPH_API_BASE_URL}/" f"{GRAPH_API_VERSION}/" f"{media_reference}"

    metadata_request = Request(
        metadata_url,
        headers={
            "Authorization": f"Bearer {access_token}",
        },
        method="GET",
    )

    try:
        with urlopen(metadata_request) as response:
            status = response.getcode()

            if not 200 <= status < 300:
                raise WhatsAppMediaDownloadError(
                    "WhatsApp media metadata request returned " f"status={status}."
                )

            metadata = json.loads(response.read().decode("utf-8"))

        media_url = metadata.get("url")

        if not media_url:
            raise WhatsAppMediaDownloadError(
                "WhatsApp media metadata did not contain a download URL."
            )

        media_request = Request(
            media_url,
            headers={
                "Authorization": f"Bearer {access_token}",
            },
            method="GET",
        )

        with urlopen(media_request) as response:
            status = response.getcode()

            if not 200 <= status < 300:
                raise WhatsAppMediaDownloadError(
                    "WhatsApp media download returned " f"status={status}."
                )

            media_bytes = response.read()

    except (HTTPError, URLError, json.JSONDecodeError) as exc:
        raise WhatsAppMediaDownloadError("WhatsApp media download failed.") from exc

    mime_type = metadata.get(
        "mime_type",
        "application/octet-stream",
    )

    return media_bytes, mime_type


def _log_successful_outbound_message(conversation, text, whatsapp_message_id):
    Message.objects.create(
        conversation=conversation,
        direction=Message.Direction.OUTBOUND,
        message_type=Message.MessageType.TEXT,
        content=text,
        whatsapp_message_id=whatsapp_message_id,
    )


@dataclass(frozen=True)
class Submission:
    status: str
    error: str = ""
    provider_id: str | None = None
    retry_after: int = 0


def _http_failure(code, headers, tenant_id):
    logger.error("WhatsApp send rejected status=%s tenant_id=%s", code, tenant_id)
    retry_after = (headers or {}).get("Retry-After", "0")
    try:
        delay = int(retry_after)
    except ValueError:
        try:
            delay = int(
                (parsedate_to_datetime(retry_after) - timezone.now()).total_seconds()
            )
        except (TypeError, ValueError, OverflowError):
            delay = 0
    retry = code == 429 or 500 <= code < 600
    return Submission(
        "pending" if retry else "failed",
        f"http_{code}",
        retry_after=max(0, min(delay, 86400)),
    )


def submit_text(conversation, text):
    """Send one WhatsApp text message for the given tenant.

    Failure policy:
    A failed API send is logged but is not persisted as an outbound Message.
    """
    tenant = conversation.tenant
    to_phone_number = conversation.end_user.phone_number

    if (
        not tenant.is_active
        or conversation.end_user.tenant_id != tenant.pk
        or not tenant.phone_number_id
        or not tenant.whatsapp_access_token
    ):
        logger.error(
            "Cannot send WhatsApp message: missing tenant credentials " "tenant_id=%s",
            tenant.pk,
        )
        return Submission("failed", "configuration")

    access_token = _access_token_text(tenant)

    url = (
        f"{GRAPH_API_BASE_URL}/"
        f"{GRAPH_API_VERSION}/"
        f"{tenant.phone_number_id}/messages"
    )

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone_number,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": text,
        },
    }

    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=15) as response:
            status = response.getcode()

            if not 200 <= status < 300:
                return _http_failure(
                    status, getattr(response, "headers", None), tenant.pk
                )

            response_data = json.loads(response.read())
            messages = response_data.get("messages", [])
            whatsapp_message_id = (
                messages[0].get("id")
                if messages and isinstance(messages[0], dict)
                else None
            )

    except HTTPError as exc:
        return _http_failure(exc.code, exc.headers, tenant.pk)
    except (TimeoutError, URLError, OSError, ValueError, AttributeError):
        return Submission("unknown", "unverified_response")
    if (
        not isinstance(whatsapp_message_id, str)
        or not 0 < len(whatsapp_message_id) <= 255
    ):
        return Submission("unknown", "missing_provider_id")
    return Submission("sent", provider_id=whatsapp_message_id)


def send_text_message(conversation, text):
    """Record accepted synchronous sends for callers outside durable processing."""
    from integrations.work import current_claim, finish

    if current_claim.get():
        finish(conversation, text)
        return True
    result = submit_text(conversation, text)
    if result.status == "sent":
        _log_successful_outbound_message(conversation, text, result.provider_id)
        return True
    return False

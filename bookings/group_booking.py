"""Customer-bound, all-or-nothing attendee proposals on the existing outbox."""

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from bookings.lifecycle import _context, _service_snapshot, _snapshot
from bookings.models import Booking, BookingChange, BookingOperation, Service
from conversations.models import Conversation
from integrations.booking_flow import date_range_for_date, merge_pending_state
from integrations.calendar.base import CalendarProviderError, TimeSlot
from integrations.calendar_sync import sync_binding
from integrations.customer_replies import language_for
from integrations.tools.availability import compute_available_slots, external_busy
from integrations.tools.booking import SLOT_CONFLICT_CONSTRAINTS, _constraint_name
from integrations.work import fenced, newer_customer_turn, store_change_reply
from tenants.models import Tenant

RELATIONSHIPS = (
    "self",
    "sister",
    "brother",
    "mother",
    "father",
    "partner",
    "child",
    "relative",
    "friend",
    "other",
)
LANG = ("en", "ar", "fr", "arabizi")
LABELS = {
    "self": ("self", "أنا", "moi", "ana"),
    "sister": ("sister", "الأخت", "sœur", "ekhte"),
    "brother": ("brother", "الأخ", "frère", "khayye"),
    "mother": ("mother", "الأم", "mère", "emme"),
    "father": ("father", "الأب", "père", "bayye"),
    "partner": ("partner", "الشريك", "partenaire", "sharik"),
    "child": ("child", "الابن/الابنة", "enfant", "walad"),
    "relative": ("relative", "قريب", "proche", "arib"),
    "friend": ("friend", "صديق", "ami", "sadi2"),
    "other": ("other attendee", "شخص آخر", "autre personne", "shakhes tene"),
}
TEXT = {
    "proposal": (
        "Please confirm all of these appointments (reply confirm):",
        "تأكّد من كل هالمواعيد وردّ أكيد للتأكيد:",
        "Confirmez tous ces rendez-vous (répondez je confirme) :",
        "T2akkad men kel hal mawa3id w jewib akeed:",
    ),
    "group_created": (
        "All listed appointments have been booked successfully:",
        "تم حجز كل المواعيد التالية:",
        "Tous les rendez-vous suivants sont confirmés :",
        "Tam 7ajez kel hal mawa3id:",
    ),
    "unavailable": (
        "The requested consecutive times are unavailable. No appointments were booked.",
        "هالمواعيد المتتالية مش متاحة. ما تم حجز أي موعد.",
        "Ces créneaux consécutifs sont indisponibles. Aucun rendez-vous réservé.",
        "Hal mawa3id mesh metaha. Ma n7ajaz wala maw3ad.",
    ),
    "lookup_failed": (
        "I could not verify availability. No appointments were booked.",
        "ما قدرت أتأكد من التوفر. ما تم حجز أي موعد.",
        "Impossible de vérifier la disponibilité. Aucun rendez-vous réservé.",
        "Ma 2dert et2akkad men el tawaffor. Ma n7ajaz wala maw3ad.",
    ),
    "invalid": (
        "Please specify the service, attendee(s) and first appointment date/time.",
        "حدّد الخدمة والشخص أو الأشخاص وتاريخ ووقت أول موعد.",
        "Précisez le service, les personnes et la date et l’heure du premier rendez-vous.",  # noqa: E501
        "7added el khedme wel ashkhas w tarikh w wa2et awwal maw3ad.",
    ),
    "stale": (
        "That proposal is no longer current. No appointments were booked. Please choose again.",  # noqa: E501
        "هالاقتراح ما بقى صالح. ما تم حجز أي موعد. اختار من جديد.",
        "Cette proposition n’est plus valide. Aucun rendez-vous réservé. Veuillez choisir à nouveau.",  # noqa: E501
        "Hal i2tira7 ma ba2a sale7. Ma n7ajaz wala maw3ad. Khtar men jdid.",
    ),
    "sync": (
        "External calendar synchronization has been queued.",
        "مزامنة التقويم الخارجي بانتظار التنفيذ.",
        "La synchronisation du calendrier externe est en attente.",
        "Mazamanet el calendar ba3da pending.",
    ),
}


def msg(key, language):
    return TEXT[key][LANG.index(language if language in LANG else "en")]


def validate_items(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 3:
        raise ValueError("Expected one to three attendees")
    for item in items:
        if (
            not isinstance(item, dict)
            or not {"service_name", "relationship"} <= set(item)
            or set(item) - {"service_name", "relationship", "attendee_name"}
        ):
            raise ValueError("Invalid attendee item")
        attendee = item.get("attendee_name", "")
        if (
            not isinstance(attendee, str)
            or len(attendee) > 80
            or (attendee and not attendee.isprintable())
        ):
            raise ValueError("Invalid attendee name")
        name = item["service_name"]
        if not isinstance(name, str) or not name.strip() or len(name) > 255:
            raise ValueError("Invalid service name")
        if (
            not isinstance(item["relationship"], str)
            or item["relationship"] not in RELATIONSHIPS
        ):
            raise ValueError("Invalid relationship")


def _scope(conversation):
    tenant_id = _context(conversation, None)
    return BookingOperation.objects.filter(
        tenant_id=tenant_id,
        conversation=conversation,
        end_user_id=conversation.end_user_id,
        end_user__tenant_id=tenant_id,
        actor__isnull=True,
    )


def _plan(tenant, start, items, busy, now):
    """Use the existing slot engine for each item, including prior planned slots."""
    if busy is None:
        return "lookup_failed", []
    day = date_range_for_date(tenant, start.date().isoformat())
    if start < now or not day.start <= start < day.end:
        return "unavailable", []
    occupied = list(busy)
    rows = []
    for item in items:
        service = Service.objects.filter(
            tenant=tenant, pk=item["service"]["id"], is_active=True
        ).first()
        if (
            service is None
            or _service_snapshot(service) != item["service"]
            or not service.duration_minutes
        ):
            return "stale", []
        slots = compute_available_slots(
            tenant, service, day, not_before=now, external_intervals=occupied
        )
        slot = next((s for s in slots if s.start == start and s.end <= day.end), None)
        if slot is None:
            return "unavailable", []
        rows.append(
            (service, item["relationship"], slot, item.get("attendee_name", ""))
        )
        occupied.append(TimeSlot(start=slot.start, end=slot.end))
        start = slot.end + timedelta(minutes=tenant.booking_buffer_minutes)
    return "ok", rows


def _serialize(rows):
    return [
        {
            "service": _service_snapshot(service),
            "relationship": relationship,
            "start": slot.start.isoformat(),
            "end": slot.end.isoformat(),
            **({"attendee_name": attendee} if attendee else {}),
        }
        for service, relationship, slot, attendee in rows
    ]


def _read_busy(tenant, start):
    try:
        return external_busy(
            tenant, date_range_for_date(tenant, start.date().isoformat())
        )
    except CalendarProviderError:
        return None


def propose_group(conversation, *, key, start, items, language="en", after=False):
    validate_items(items)
    if (
        not isinstance(key, str)
        or not key
        or len(key) > 128
        or timezone.is_naive(start)
    ):
        raise ValidationError("Invalid group proposal")
    tenant = Tenant.objects.get(pk=_context(conversation, None), is_active=True)
    start = start.astimezone(ZoneInfo(tenant.timezone))
    existing = _scope(conversation).filter(idempotency_key=key).first()
    if existing:
        if existing.kind != "group_create":
            raise ValidationError("Operation key already in use")
        return existing, None
    busy = _read_busy(tenant, start)
    return _propose_locked(
        conversation, tenant, key, start, items, language, busy, after
    )


@fenced
@transaction.atomic
def _propose_locked(
    conversation, prior_tenant, key, start, items, language, busy, after
):
    tenant = Tenant.objects.select_for_update().get(
        pk=_context(conversation, None), is_active=True
    )
    fresh = Conversation.objects.select_for_update().get(
        pk=conversation.pk, tenant=tenant, end_user_id=conversation.end_user_id
    )
    _context(fresh, None)
    if tenant.updated_at != prior_tenant.updated_at:
        return None, "stale"
    existing = _scope(fresh).filter(idempotency_key=key).first()
    if existing:
        if existing.kind != "group_create":
            raise ValidationError("Operation key already in use")
        return existing, None
    if BookingOperation.objects.filter(tenant=tenant, idempotency_key=key).exists():
        raise PermissionDenied
    normalized = []
    for item in items:
        services = list(
            Service.objects.filter(
                tenant=tenant, is_active=True, name__iexact=item["service_name"].strip()
            )[:2]
        )
        if len(services) != 1:
            return None, "invalid"
        normalized.append(
            {
                "service": _service_snapshot(services[0]),
                "relationship": item["relationship"],
                "attendee_name": item.get("attendee_name", "").strip(),
            }
        )
    now = timezone.now()
    if after and busy is not None:
        day = date_range_for_date(tenant, start.date().isoformat())
        first_service = Service.objects.get(
            tenant=tenant, pk=normalized[0]["service"]["id"]
        )
        candidates = compute_available_slots(
            tenant, first_service, day, not_before=now, external_intervals=busy
        )
        outcome, rows = "unavailable", []
        for candidate in candidates:
            if candidate.start <= start:
                continue
            outcome, rows = _plan(tenant, candidate.start, normalized, busy, now)
            if outcome == "ok":
                start = candidate.start
                break
    else:
        outcome, rows = _plan(tenant, start, normalized, busy, now)
    if outcome != "ok":
        return None, outcome
    op = BookingOperation.objects.create(
        tenant=tenant,
        conversation=fresh,
        end_user=fresh.end_user,
        kind="group_create",
        idempotency_key=key,
        expires_at=timezone.now() + timedelta(minutes=15),
        payload={
            "items": _serialize(rows),
            "start": start.isoformat(),
            "language": language,
            "config_version": tenant.updated_at.isoformat(),
            "binding": sync_binding(tenant),
        },
    )
    _scope(fresh).filter(status="proposed").exclude(pk=op.pk).update(
        status="superseded"
    )
    return op, None


def confirm_group(conversation, preview):
    if preview.kind != "group_create" or preview.actor_id is not None:
        raise PermissionDenied
    if preview.status == "succeeded":
        return preview.result
    if preview.status != "proposed" or preview.expires_at <= timezone.now():
        return _confirm_locked(conversation, preview.pk, None)
    start = datetime.fromisoformat(preview.payload["start"]).astimezone(
        ZoneInfo(preview.tenant.timezone)
    )
    busy = _read_busy(preview.tenant, start)
    return _confirm_locked(conversation, preview.pk, busy)


@fenced
@transaction.atomic
def _confirm_locked(conversation, operation_id, busy):
    tenant = Tenant.objects.select_for_update().get(
        pk=_context(conversation, None), is_active=True
    )
    fresh = Conversation.objects.select_for_update().get(
        pk=conversation.pk, tenant=tenant, end_user_id=conversation.end_user_id
    )
    _context(fresh, None)
    op = _scope(fresh).select_for_update().get(pk=operation_id, kind="group_create")
    if op.status in ("succeeded", "failed"):
        return op.result
    language = op.payload.get("language", "en")
    if newer_customer_turn(fresh):
        outcome = "superseded"
    elif op.status != "proposed" or op.expires_at <= timezone.now():
        outcome = "stale"
    elif (
        op.version != 1
        or tenant.updated_at.isoformat() != op.payload["config_version"]
        or sync_binding(tenant) != op.payload["binding"]
    ):
        outcome = "stale"
    else:
        start = datetime.fromisoformat(op.payload["start"]).astimezone(
            ZoneInfo(tenant.timezone)
        )
        outcome, rows = _plan(tenant, start, op.payload["items"], busy, timezone.now())
        if outcome == "ok" and _serialize(rows) != op.payload["items"]:
            outcome = "stale"
    result = {"outcome": outcome, "language": language, "group": True}
    if outcome == "ok":
        sync = "internal" if tenant.calendar_provider == "internal" else "pending"
        created = []
        try:
            with transaction.atomic():
                for service, relationship, slot, attendee in rows:
                    booking = Booking.objects.create(
                        tenant=tenant,
                        end_user_id=op.end_user_id,
                        conversation=fresh,
                        service=service,
                        scheduled_start=slot.start,
                        scheduled_end=slot.end,
                        attendee_relationship=relationship,
                        attendee_name=attendee,
                        revision=1,
                        service_name_at_booking=service.name,
                        price_at_booking=service.price,
                        currency_at_booking=service.currency,
                    )
                    BookingChange.objects.create(
                        operation=op,
                        booking=booking,
                        before={},
                        after={
                            **_snapshot(booking),
                            "attendee_relationship": relationship,
                        },
                        provider=tenant.calendar_provider,
                        sync_status=sync,
                        **op.payload["binding"],
                    )
                    created.append(booking.pk)
        except IntegrityError as exc:
            if _constraint_name(exc) not in SLOT_CONFLICT_CONSTRAINTS:
                raise
            result = {"outcome": "unavailable", "language": language, "group": True}
        else:
            result = {
                "outcome": "group_created",
                "language": language,
                "group": True,
                "booking_ids": created,
                "items": op.payload["items"],
                "sync": sync,
            }
    op.status = "succeeded" if result["outcome"] == "group_created" else "failed"
    op.result = result
    op.save(update_fields=["status", "result", "updated_at"])
    store_change_reply(fresh, result)
    return result


def render_group(result, tenant, *, proposal=False):
    language = result.get("language", "en")
    key = "proposal" if proposal else result["outcome"]
    if key not in TEXT:
        key = "stale"
    reply = msg(key, language)
    if key in ("proposal", "group_created"):
        zone = ZoneInfo(tenant.timezone)
        index = LANG.index(language if language in LANG else "en")
        if len(result["items"]) == 1:
            reply = (
                (
                    "Confirm this appointment?",
                    "بتأكّد هالموعد؟",
                    "Confirmez-vous ce rendez-vous ?",
                    "Bt2akked hal maw3ad?",
                )
                if proposal
                else (
                    "Your appointment has been booked successfully.",
                    "تم حجز الموعد.",
                    "Rendez-vous confirmé.",
                    "Tam 7ajez el maw3ad.",
                )
            )[index]
        for item in result["items"]:
            start = datetime.fromisoformat(item["start"]).astimezone(zone)
            end = datetime.fromisoformat(item["end"]).astimezone(zone)
            label = item.get("attendee_name") or LABELS[item["relationship"]][index]
            service = item["service"]
            price = (
                f' — {service["price"]} {service["currency"]}'
                if service["price"] is not None
                else ""
            )
            reply += f'\n{label}: {service["name"]}, {start:%Y-%m-%d %H:%M}–{end:%H:%M} ({zone.key}){price}'  # noqa: E501
        total = group_total(result["items"])
        if total and len(result["items"]) > 1:
            reply += (
                "\n" + ("Total", "المجموع", "Total", "Majmou3")[index] + ": " + total
            )
        if result.get("sync") == "pending":
            reply += "\n" + msg("sync", language)
    return reply


def group_total(items):
    totals = {}
    for item in items:
        service = item["service"]
        currency = service["currency"]
        if service["price"] is None or not currency:
            return ""
        totals[currency] = totals.get(currency, Decimal(0)) + Decimal(service["price"])
    return " + ".join(
        f"{value:.2f} {currency}" for currency, value in sorted(totals.items())
    )


def handle_group_tool(conversation, args, turn, key):
    from integrations.booking_proposals import local_instant

    language = language_for(turn, conversation)
    try:
        validate_items(args["items"])
        start = local_instant(conversation.tenant, args["new_start"])
        op, failure = propose_group(
            conversation,
            key=key,
            start=start,
            items=args["items"],
            language=language,
            after=args.get("after", False),
        )
    except (KeyError, TypeError, ValueError, ValidationError):
        return msg("invalid", language)
    if failure:
        return msg(failure, language)
    if op.status != "proposed":
        return render_group(
            op.result or {"outcome": "stale", "language": language}, conversation.tenant
        )
    merge_pending_state(
        conversation,
        {
            "operation_id": str(op.pk),
            "attendee_draft": {
                "items": args["items"],
                "start": op.payload["start"],
                "quoted_total": group_total(op.payload["items"]),
            },
        },
    )
    return render_group(
        {"outcome": "proposal", **op.payload}, conversation.tenant, proposal=True
    )

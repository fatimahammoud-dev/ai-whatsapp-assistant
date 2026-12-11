"""Bind customer consent to the one exact proposal presented in this conversation."""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from bookings.lifecycle import confirm_operation, propose_operation
from bookings.models import Booking, BookingOperation
from bookings.selectors import owned_bookings
from integrations.booking_flow import (
    clear_pending_state,
    date_range_for_date,
    merge_pending_state,
)
from integrations.work import fenced

AFFIRMATIVE = {
    "yes",
    "confirm",
    "yes please",
    "oui",
    "je confirme",
    "نعم",
    "اي",
    "أكيد",
    "eh",
    "akeed",
}
DECLINE = {
    "no",
    "no thanks",
    "nevermind",
    "never mind",
    "reset",
    "start over",
    "bye",
    "non",
    "لا",
    "خلص",
    "merci au revoir",
}


@fenced
def _supersede(conversation, operation_id, *, retain_draft=False):
    BookingOperation.objects.filter(
        pk=operation_id,
        conversation=conversation,
        tenant_id=conversation.tenant_id,
        end_user_id=conversation.end_user_id,
        status="proposed",
    ).update(status="superseded")
    if retain_draft:
        conversation.pending_intent_state = dict(
            conversation.pending_intent_state or {}
        )
        for key in ("operation_id",):
            conversation.pending_intent_state.pop(key, None)
        merge_pending_state(conversation, {})
    else:
        clear_pending_state(conversation)


def explicit_hold(turn):
    normalized = " ".join(turn.strip().casefold().rstrip(".!").split())
    return normalized in {"maybe later", "منحكي بعدين"} or any(
        phrase in normalized
        for phrase in (
            "actually, don't book",
            "actually don't book",
            "actually, do not book",
            "actually do not book",
            "but don't book",
            "but do not book",
            "بس ما تحجز",
        )
    )


def confirmation_context(conversation, operation_id):
    """Read only a scoped proposed operation; no transcript or old consent."""
    op = (
        BookingOperation.objects.filter(
            pk=operation_id,
            conversation=conversation,
            tenant_id=conversation.tenant_id,
            end_user_id=conversation.end_user_id,
            actor__isnull=True,
            status="proposed",
        )
        .select_related("target")
        .first()
    )
    if op is None:
        return None
    zone = ZoneInfo(conversation.tenant.timezone)
    payload = op.payload
    start = payload.get("start")
    context = {
        "kind": op.kind,
        "timezone": conversation.tenant.timezone,
        "service": (payload.get("service") or {}).get("name"),
    }
    if start:
        context["start_local"] = (
            datetime.fromisoformat(start).astimezone(zone).isoformat()
        )
    if op.target_id:
        context["target_start_local"] = op.target.scheduled_start.astimezone(
            zone
        ).isoformat()
        context["target_attendee"] = op.target.attendee_name
    if op.kind == "group_create":
        context["attendee_count"] = len(payload.get("items") or [])
        context["items"] = payload.get("items") or []
    elif payload.get("service"):
        context["service_details"] = payload["service"]
    return context


def matching_create_proposal(conversation, reference, args, turn):
    from integrations.booking_flow import customer_clock, parse_slot

    op = BookingOperation.objects.filter(
        pk=reference,
        tenant=conversation.tenant,
        conversation=conversation,
        end_user=conversation.end_user,
        actor__isnull=True,
        kind="create",
        status="proposed",
        expires_at__gt=timezone.now(),
    ).first()
    if not op or not args.get("slot_start") or not args.get("slot_end"):
        return None
    slot = parse_slot(conversation.tenant, args["slot_start"], args["slot_end"])
    start = datetime.fromisoformat(op.payload["start"])
    service = op.payload["service"]
    clock = customer_clock(turn)
    local = start.astimezone(ZoneInfo(conversation.tenant.timezone))
    if (
        service["name"] == args.get("service_name")
        and slot.start == start
        and slot.end.astimezone(UTC)
        == start.astimezone(UTC) + timedelta(minutes=service["duration"])
        and (not clock or clock == local.strftime("%H:%M"))
    ):
        return op
    return None


def update_booking_request(conversation, args, language, turn):
    from integrations.booking_flow import customer_clock
    from integrations.transaction_replies import message

    state = conversation.pending_intent_state or {}
    reference = state.get("operation_id")
    if not state or args.get("proposal_ref") != reference:
        return message("which", language)
    decision = args.get("decision")
    if decision == "approve":
        proposal = confirmation_context(conversation, reference) if reference else None
        if not proposal:
            return message("which", language)
        clock = customer_clock(turn)
        start = proposal.get("start_local") or proposal.get("target_start_local")
        if clock and start and datetime.fromisoformat(start).strftime("%H:%M") != clock:
            _supersede(conversation, reference, retain_draft=True)
            return message("time_conflict", language, time=clock)
        result = confirm_operation(conversation, reference)
        if result.get("outcome") in {
            "created",
            "moved",
            "cancelled",
            "already_cancelled",
            "group_created",
        }:
            clear_pending_state(conversation)
        else:
            _supersede(conversation, reference, retain_draft=True)
            merge_pending_state(conversation, {"deferred": True})
        return render_operation(result, conversation.tenant, language=language)
    if decision not in {"defer", "discard"}:
        raise ValueError("Unknown booking decision")
    if reference:
        _supersede(conversation, reference, retain_draft=decision == "defer")
    if decision == "defer":
        updates = {"deferred": True}
        if not reference:
            clock = customer_clock(turn)
            value = args.get("selected_start")
            try:
                selected = datetime.fromisoformat(value) if value else None
            except ValueError:
                selected = None
            zone = ZoneInfo(conversation.tenant.timezone)
            matches = []
            for offered in state.get("offered_slots") or []:
                start = datetime.fromisoformat(offered["start"])
                if start.utcoffset() is None or (value and start != selected):
                    continue
                if clock and start.astimezone(zone).strftime("%H:%M") != clock:
                    continue
                if value or clock:
                    matches.append(offered)
            if len(matches) == 1:
                updates.update(
                    slot_start=matches[0]["start"], slot_end=matches[0]["end"]
                )
            elif value or clock:
                # An unresolved new choice must not silently revive a former selection.
                state.pop("slot_start", None)
                state.pop("slot_end", None)
        merge_pending_state(conversation, updates)
        return message("deferred", language)
    if not reference:
        clear_pending_state(conversation)
    return {"en": "Understood.", "ar": "تمام.", "fr": "Compris.", "arabizi": "Tamam."}[
        language
    ]


def handle_pending(conversation, turn, classify=None, *, draft_decision=None):
    from integrations.customer_replies import language_for

    normalized = " ".join(turn.strip().casefold().rstrip(".!").split())
    state = conversation.pending_intent_state or {}
    operation_id = state.get("operation_id")
    reset = normalized in DECLINE or normalized in {
        "forget everything and start again",
        "start again",
        "i changed my mind",
        "do not book anything",
        "don't book anything",
        "goodbye",
        "bye for now",
        "خلينا ننسى كل شي ونبلش من جديد",
        "غيرت رأيي",
        "ما بدي احجز",
        "ما بدي أحجز",
        "ما بدي حجز",
        "خلص",
        "annulez cette demande",
        "j'ai changé d'avis",
        "au revoir",
        "ma bade e7jez",
        "ma baddi e7jez",
        "ma bade e7جز",
    }
    # A compound decline must not become affirmative consent or a new booking.
    # A hold is not abandonment. These legacy guards only veto execution;
    # semantic interpretation of unfamiliar phrases comes from the model.
    deferred = explicit_hold(turn)
    decision = draft_decision if isinstance(draft_decision, dict) else {}
    action = decision.get("action")
    deferred = deferred or action == "DEFER"
    reset = reset or action == "ABANDON"
    # The classifier may identify a selection but can never authorize a write.
    index = decision.get("slot_index")
    offers = state.get("offered_slots") or []
    if deferred and not reset and state:
        if operation_id:
            _supersede(conversation, operation_id, retain_draft=True)
        updates = {"deferred": True}
        from integrations.booking_flow import customer_clock

        clock = customer_clock(turn)
        if clock:
            zone = ZoneInfo(conversation.tenant.timezone)
            matching = [
                o
                for o in offers
                if datetime.fromisoformat(o["start"]).astimezone(zone).strftime("%H:%M")
                == clock
            ]
            if len(matching) == 1:
                updates.update(
                    slot_start=matching[0]["start"], slot_end=matching[0]["end"]
                )
        elif type(index) is int and 0 <= index < len(offers):
            updates.update(
                slot_start=offers[index]["start"], slot_end=offers[index]["end"]
            )
        merge_pending_state(conversation, updates)
        from integrations.transaction_replies import message

        return message("deferred", language_for(turn, conversation))
    conditional = any(
        phrase in normalized
        for phrase in (
            "if it is free",
            "if it's free",
            "if free",
            "إذا ببلاش",
            "اذا ببلاش",
            "si c'est gratuit",
            "si gratuit",
        )
    )
    language = language_for(turn, conversation)
    if reset or conditional:
        if operation_id:
            _supersede(
                conversation, operation_id, retain_draft=conditional and not reset
            )
        elif conditional and not reset and state:
            merge_pending_state(conversation, {"deferred": True})
        else:
            clear_pending_state(conversation)
        if conditional and not reset:
            if conversation.pending_intent_state:
                merge_pending_state(conversation, {"deferred": True})
            return {
                "en": "Please check the service price first, then explicitly confirm the exact appointment. I have not booked anything.",  # noqa: E501
                "ar": "خلّينا نتأكد من سعر الخدمة أول، وبعدها بتأكّد الموعد المحدد. ما حجزت شي.",  # noqa: E501
                "fr": "Vérifiez d’abord le prix du service, puis confirmez le rendez-vous exact. Rien n’a été réservé.",  # noqa: E501
                "arabizi": "Khalleena net2akkad men se3r el khedme awwal, ba3den 2akked el maw3ad. Ma 7ajazet shi.",  # noqa: E501
            }[language]
        return {
            "en": "Understood.",
            "ar": "تمام، ما رح نفّذ الطلب.",
            "fr": "Compris.",
            "arabizi": "Tamam, ma ra7 naffez el talab.",
        }[language]
    if operation_id:
        clear_assent = normalized in AFFIRMATIVE or normalized in {
            "إي",
            "اكيد",
            "نعم أكد الحجز",
            "إي احجز",
            "اي احجز",
            "ثبت",
            "تاكيد",
        }
        if (
            not clear_assent
            and classify
            and not any(mark in turn for mark in ("?", "؟"))
        ):
            try:
                clear_assent = classify(turn)
            except Exception:
                _supersede(conversation, operation_id, retain_draft=True)
                raise
        if clear_assent:
            result = confirm_operation(conversation, operation_id)
            if result["outcome"] in {
                "superseded",
                "expired",
                "stale",
                "unavailable",
                "lookup_failed",
            }:
                _supersede(conversation, operation_id, retain_draft=True)
                merge_pending_state(conversation, {"deferred": True})
            else:
                clear_pending_state(conversation)
            return render_operation(result, conversation.tenant, language=language)
        _supersede(conversation, operation_id, retain_draft=True)
        merge_pending_state(conversation, {"deferred": True})
    return None


def render_operation(result, tenant, *, language=None):
    if result.get("group"):
        from bookings.group_booking import render_group

        # The result records the proposal language, not necessarily the current turn.
        # Use the current turn when supplied; do not mutate the persisted result.
        rendered = dict(result)
        if language in {"en", "ar", "fr", "arabizi"}:
            rendered["language"] = language
        return render_group(rendered, tenant)
    language = language or "en"
    if language != "en":
        from integrations.transaction_replies import operation_reply

        return operation_reply(result, tenant, language)
    reply = _render_local_operation(result, tenant)
    if result.get("sync") == "pending":
        return reply + " External calendar synchronization has been queued."
    return reply


def _render_local_operation(result, tenant):
    outcome = result["outcome"]
    if outcome in {"moved", "created"}:
        start = datetime.fromisoformat(result["start"]).astimezone(
            ZoneInfo(tenant.timezone)
        )
        action = "booked successfully" if outcome == "created" else "rescheduled"
        return f"Your appointment has been {action} for {start:%Y-%m-%d %H:%M}."
    return {
        "cancelled": "Your appointment has been cancelled.",
        "already_cancelled": "That appointment was already cancelled.",
        "unavailable": "That appointment time is no longer available.",
        "policy": "The business policy prevents that change. Please contact staff.",
        "review_required": "Please contact staff to review the external calendar.",
        "lookup_failed": "I could not verify availability. Please try again.",
    }.get(outcome, "That proposal is no longer current. Please choose again.")


def present_operation(conversation, op, *, language="en"):
    if op.status != "proposed":
        return render_operation(
            op.result or {"outcome": op.status}, conversation.tenant, language=language
        )
    zone = ZoneInfo(conversation.tenant.timezone)
    updates = {"operation_id": str(op.pk)}
    if op.kind == "create":
        start = datetime.fromisoformat(op.payload["start"])
        duration = op.payload["service"]["duration"]
        updates.update(
            service_name=op.payload["service"]["name"],
            date=start.astimezone(zone).date().isoformat(),
            slot_start=start.isoformat(),
            slot_end=(start.astimezone(UTC) + timedelta(minutes=duration)).isoformat(),
            deferred=False,
        )
    merge_pending_state(conversation, updates)
    service = op.payload["service"].get("name", "Appointment")
    if op.target and op.target.attendee_name:
        service = f"{service} ({op.target.attendee_name})"
    details = []
    if op.target:
        details.append(
            op.target.scheduled_start.astimezone(zone).strftime("%Y-%m-%d %H:%M")
        )
    if op.payload["start"]:
        details.append(
            datetime.fromisoformat(op.payload["start"])
            .astimezone(zone)
            .strftime("%Y-%m-%d %H:%M")
        )
    from integrations.transaction_replies import proposal_reply

    return proposal_reply(op.kind, service, details, zone, language)


def propose_change(conversation, name, args, key, *, language="en"):
    from integrations.transaction_replies import message

    tenant = conversation.tenant
    rows = owned_bookings(tenant=tenant, end_user=conversation.end_user).filter(
        status=Booking.Status.CONFIRMED, scheduled_start__gte=timezone.now()
    )
    if args.get("attendee_name"):
        rows = rows.filter(attendee_name__iexact=args["attendee_name"].strip())
    if args.get("date"):
        day = date_range_for_date(tenant, args["date"])
        rows = rows.filter(scheduled_start__gte=day.start, scheduled_start__lt=day.end)
        if args.get("time"):
            old = local_instant(tenant, args["date"] + "T" + args["time"])
            rows = rows.filter(scheduled_start=old)
    elif args.get("time"):
        return message("date_required", language)
    matches = list(rows[:2])
    if len(matches) != 1:
        return message("which" if matches else "no_upcoming", language)
    move = name == "reschedule_booking"
    try:
        start = local_instant(tenant, args["new_start"]) if move else None
    except ValueError:
        return message("missing_selection", language)
    op = propose_operation(
        conversation,
        "move" if move else "cancel",
        key=key,
        target=matches[0],
        start=start,
    )
    return present_operation(conversation, op, language=language)


def local_instant(tenant, value):
    local = datetime.fromisoformat(value)
    zone = ZoneInfo(tenant.timezone)
    if local.tzinfo:
        canonical = local.astimezone(zone)
        if canonical.replace(tzinfo=None) != local.replace(tzinfo=None):
            raise ValueError("Offset conflicts with the requested tenant-local time")
        return canonical
    local = local.replace(tzinfo=zone)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("Please specify a UTC offset at the clock change")
    return local


def selected_offer(turn, slot, state, service):
    """Accept an unambiguous ordinal selection of a current backend offer."""
    version = state.get("offer_version", {})
    if (
        version.get("service") != service.pk
        or version.get("duration") != service.duration_minutes
        or version.get("price") != str(service.price)
        or version.get("currency") != service.currency
    ):
        return False
    if version.get("configuration") != service.tenant.updated_at.isoformat():
        return False
    if (
        not version.get("expires")
        or datetime.fromisoformat(version["expires"]) <= timezone.now()
    ):
        return False
    ordinal = re.fullmatch(
        r"(?:the )?(first|second|third)(?: one)?(?: works| please)?[.!]?",
        turn.strip().casefold(),
    )
    if not ordinal:
        return False
    index = ("first", "second", "third").index(ordinal[1])
    offers = state.get("offered_slots", [])
    return (
        index < len(offers)
        and datetime.fromisoformat(offers[index]["start"]) == slot.start
    )


def offer_version(service, tenant):
    if service is None:
        return {}
    return {
        "service": getattr(service, "pk", None),
        "duration": getattr(service, "duration_minutes", None),
        "price": str(getattr(service, "price", None)),
        "currency": getattr(service, "currency", ""),
        "configuration": tenant.updated_at.isoformat(),
        "expires": (timezone.now().astimezone(UTC) + timedelta(minutes=15)).isoformat(),
    }

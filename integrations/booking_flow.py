"""Helpers for multi-turn booking state and tool argument adaptation."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from bookings.models import Service
from conversations.models import Conversation
from integrations.calendar.base import TimeSlot
from integrations.work import fenced

TOOL_STATE_FIELDS = {
    "ask_clarification": (
        "attendees",
        "service_name",
        "date",
        "time_preference",
    ),
    "check_availability": (
        "service_name",
        "date",
        "time_preference",
    ),
    "create_booking": (
        "service_name",
        "slot_start",
        "slot_end",
    ),
}


def pending_updates_from_tool(tool_name, tool_args):
    """Extract booking details that should survive into the next turn."""
    fields = TOOL_STATE_FIELDS.get(tool_name, ())

    if not fields:
        return {}

    updates = {"intent": "booking"}

    for field in fields:
        value = tool_args.get(field)

        if value not in (None, ""):
            updates[field] = value

    return updates


@fenced
def merge_pending_state(conversation, updates, awaiting=True):
    """Merge booking details into Conversation.pending_intent_state."""
    state = dict(conversation.pending_intent_state or {})

    changed_preferences = any(
        key in updates
        and updates[key] not in (None, "")
        and updates[key] != state.get(key)
        for key in ("service_name", "date", "time_preference")
    )

    if changed_preferences:
        for key in (
            "offered_slots",
            "slot_start",
            "slot_end",
            "last_offered_date",
            "search_cursor_date",
        ):
            state.pop(key, None)

    for key, value in updates.items():
        if value not in (None, ""):
            state[key] = value

    conversation.pending_intent_state = state

    update_fields = ["pending_intent_state"]

    if awaiting:
        conversation.status = Conversation.Status.AWAITING_USER
        update_fields.append("status")

    conversation.save(update_fields=update_fields)

    return state


@fenced
def clear_pending_state(conversation):
    """Clear completed booking state and return the conversation to active."""
    conversation.pending_intent_state = {}
    conversation.status = Conversation.Status.ACTIVE
    conversation.save(
        update_fields=[
            "pending_intent_state",
            "status",
        ]
    )


def date_range_for_date(tenant, date_text):
    """Convert YYYY-MM-DD into one tenant-local calendar-day range."""
    requested_date = date.fromisoformat(date_text)
    tenant_timezone = ZoneInfo(tenant.timezone)

    start = datetime.combine(
        requested_date,
        time.min,
        tzinfo=tenant_timezone,
    )

    return TimeSlot(
        start=start,
        end=start + timedelta(days=1),
    )


def resolve_service(tenant, service_name):
    """Resolve an active tenant service by its user-facing name."""
    if not service_name:
        return None

    matches = list(
        Service.objects.filter(
            tenant=tenant,
            is_active=True,
            name__iexact=service_name,
        ).order_by("pk")[:2]
    )
    return matches[0] if len(matches) == 1 else None


def filter_slots_by_time_preference(slots, tenant, preference):
    """Apply the LLM's broad time-of-day preference to real slots."""
    if not preference or preference == "any":
        return list(slots)

    tenant_timezone = ZoneInfo(tenant.timezone)
    filtered = []

    for slot in slots:
        local_hour = slot.start.astimezone(tenant_timezone).hour

        if preference == "morning" and local_hour < 12:
            filtered.append(slot)
        elif preference == "afternoon" and 12 <= local_hour < 17:
            filtered.append(slot)
        elif preference == "evening" and local_hour >= 17:
            filtered.append(slot)

    return filtered


def serialize_slots(slots):
    """Store backend-offered slots safely inside JSON conversation state."""
    return [
        {
            "start": slot.start.isoformat(),
            "end": slot.end.isoformat(),
        }
        for slot in slots
    ]


def parse_slot(tenant, start_text, end_text):
    """Convert LLM ISO datetime strings into a TimeSlot."""
    tenant_timezone = ZoneInfo(tenant.timezone)

    start = datetime.fromisoformat(start_text)
    end = datetime.fromisoformat(end_text)

    if start.tzinfo is None:
        start = start.replace(tzinfo=tenant_timezone)

    if end.tzinfo is None:
        end = end.replace(tzinfo=tenant_timezone)

    return TimeSlot(
        start=start,
        end=end,
    )


def slot_was_offered(slot, offered_slots):
    """Return whether the selected slot came from real availability results."""
    for offered in offered_slots or []:
        offered_start = datetime.fromisoformat(offered["start"])
        offered_end = datetime.fromisoformat(offered["end"])

        if offered_start == slot.start and offered_end == slot.end:
            return True

    return False


MAX_OFFERED_SLOTS = 3


def select_offered_slots(slots, tenant, *, exact_time=None):
    """Select up to three earliest slots and track the last offered day."""
    if exact_time:
        zone = ZoneInfo(tenant.timezone)
        slots = [
            slot
            for slot in slots
            if slot.start.astimezone(zone).strftime("%H:%M") == exact_time
        ]
    ordered_slots = sorted(slots, key=lambda slot: slot.start)
    offered = ordered_slots[:MAX_OFFERED_SLOTS]

    if not offered:
        return [], None

    tenant_timezone = ZoneInfo(tenant.timezone)
    last_offered_date = offered[-1].start.astimezone(tenant_timezone).date().isoformat()

    return offered, last_offered_date


def next_availability_range(tenant, last_offered_date, days=7):
    """Search a bounded block of days after the last offered day."""
    start_date = date.fromisoformat(last_offered_date) + timedelta(days=1)
    tenant_timezone = ZoneInfo(tenant.timezone)

    start = datetime.combine(
        start_date,
        time.min,
        tzinfo=tenant_timezone,
    )

    return TimeSlot(
        start=start,
        end=start + timedelta(days=days),
    )


AVAILABILITY_PAGE_SIZE = 96


def availability_page(
    slots, tenant, *, exact_time=None, after_time=None, before_time=None, cursor=None
):
    """Return a complete matching day where possible, paging inside that day.

    Exact-time searches may span multiple dates. Never manufacture slots.
    """
    zone = ZoneInfo(tenant.timezone)

    def local(slot):
        return slot.start.astimezone(zone)

    ordered = sorted(slots, key=lambda slot: slot.start)
    if exact_time:
        ordered = [s for s in ordered if local(s).strftime("%H:%M") == exact_time]
    if after_time:
        ordered = [s for s in ordered if local(s).strftime("%H:%M") > after_time]
    if before_time:
        ordered = [s for s in ordered if local(s).strftime("%H:%M") < before_time]
    if cursor:
        cutoff = datetime.fromisoformat(cursor)
        ordered = [s for s in ordered if s.start > cutoff]
    if ordered and not exact_time:
        first_day = local(ordered[0]).date()
        ordered = [s for s in ordered if local(s).date() == first_day]
    page = ordered[:AVAILABILITY_PAGE_SIZE]
    last_day = local(page[-1]).date().isoformat() if page else None
    return page, last_day, len(ordered) > len(page)


def customer_clock(turn):
    """Return an unambiguous numeric clock token, not an intent decision.

    Multiple distinct clocks are not resolved here. This is a narrow
    numeric validation guard, not a full natural-language time parser.
    """
    import re
    import unicodedata

    normalized = "".join(
        str(unicodedata.decimal(c)) if c.isdecimal() else c for c in turn
    )
    clocks = re.findall(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])", normalized)
    if not clocks:
        return None
    values = {f"{int(h):02d}:{m}" for h, m in clocks}
    return next(iter(values)) if len(values) == 1 else None


def local_prompt_state(state, tenant):
    """A model-facing copy of the exact backend slots in the customer's zone."""
    zone = ZoneInfo(tenant.timezone)
    result = dict(state or {})

    def convert(value):
        dt = datetime.fromisoformat(value)
        if dt.utcoffset() is None:
            return value  # Legacy naive data: do not invent an offset.
        return dt.astimezone(zone).isoformat()

    for key in ("slot_start", "slot_end"):
        if result.get(key):
            result[key] = convert(result[key])
    if "offered_slots" in result:
        result["offered_slots"] = [
            dict(s, start=convert(s["start"]), end=convert(s["end"]))
            for s in result["offered_slots"] or []
        ]
    return result


def reconcile_selected_slot(tenant, turn, state, service, proposed):
    """Reject conflicting time arguments or bind to an exact previously offered slot.

    Never silently reinterpret a model timestamp, switch date or service, or
    authorize a booking. A newly selected slot must be confirmed by the user.
    Returns (slot, conflict_clock); a None slot requires clarification.
    """
    zone = ZoneInfo(tenant.timezone)
    current = proposed.start.astimezone(zone)
    requested = customer_clock(turn)
    saved = state.get("slot_start")
    if requested and current.strftime("%H:%M") != requested:
        candidates = []
        if (state.get("service_name") or "").casefold() == service.name.casefold():
            for item in state.get("offered_slots") or []:
                slot = parse_slot(tenant, item["start"], item["end"])
                local = slot.start.astimezone(zone)
                if (
                    local.date() == current.date()
                    and local.strftime("%H:%M") == requested
                ):
                    candidates.append(slot)
        if len(candidates) == 1:
            return candidates[0], None
        return None, requested
    if not requested and state.get("deferred") and saved:
        saved_start = datetime.fromisoformat(saved)
        if saved_start.utcoffset() is not None and (
            saved_start != proposed.start
            or (state.get("service_name") or "").casefold() != service.name.casefold()
        ):
            return None, saved_start.astimezone(zone).strftime("%H:%M")
    return proposed, None

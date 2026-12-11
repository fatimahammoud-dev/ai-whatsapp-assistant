"""Named tool dispatcher and customer-facing reply formatting."""

from zoneinfo import ZoneInfo

from bookings.selectors import get_booking_status, get_customer_bookings
from integrations.customer_replies import render_lookup
from integrations.tools.availability import check_availability
from integrations.tools.booking import create_booking
from integrations.tools.business import (
    get_business_info,
    list_services,
    render_detail,
    render_services,
)
from integrations.tools.clarification import ask_clarification

TOOLS = {
    "get_business_info": get_business_info,
    "list_services": list_services,
    "get_customer_bookings": get_customer_bookings,
    "get_booking_status": get_booking_status,
    "check_availability": check_availability,
    "create_booking": create_booking,
    "ask_clarification": ask_clarification,
}

CONTEXT_ARGS = {
    "get_business_info": ("tenant",),
    "list_services": ("tenant",),
    "get_customer_bookings": ("tenant", "end_user"),
    "get_booking_status": ("tenant", "end_user"),
    "check_availability": ("tenant",),
    "create_booking": ("tenant", "end_user"),
    "ask_clarification": (),
}


def _format_slots(slots):
    if not slots:
        return "Sorry, there are no available appointment times right now."

    return "Available appointment times: " + ", ".join(
        slot.start.strftime("%Y-%m-%d %H:%M") for slot in slots
    )


def format_booking(booking):
    start = booking.scheduled_start
    tenant = getattr(booking, "tenant", None)

    if tenant is not None and start.utcoffset() is not None:
        start = start.astimezone(ZoneInfo(tenant.timezone))

    return (
        "Your appointment has been booked successfully for " f"{start:%Y-%m-%d %H:%M}."
    )


def _format_clarification(text):
    return text


REPLY_FORMATTERS = {
    "get_business_info": render_detail,
    "list_services": render_services,
    "get_customer_bookings": render_lookup,
    "get_booking_status": render_lookup,
    "check_availability": _format_slots,
    "create_booking": format_booking,
    "ask_clarification": _format_clarification,
}


def dispatch_tool(tool_name, **tool_args):
    """Execute a registered tool by name."""
    try:
        tool = TOOLS[tool_name]
    except KeyError as exc:
        raise ValueError(f"Unknown tool: {tool_name}") from exc

    return tool(**tool_args)


def run_tool(tool_name, tool_args, conversation, *, language="en"):
    """Run a tool with trusted conversation context and format its reply."""
    if tool_name not in TOOLS:
        raise ValueError(f"Unknown tool: {tool_name}")

    args = dict(tool_args or {})

    for context_arg in CONTEXT_ARGS[tool_name]:
        args[context_arg] = getattr(conversation, context_arg)

    if tool_name == "check_availability":
        args.setdefault("date_range", None)

    result = dispatch_tool(tool_name, **args)
    if tool_name in {"list_services", "get_business_info"}:
        return REPLY_FORMATTERS[tool_name](result, language)
    if tool_name in {"get_customer_bookings", "get_booking_status"}:
        return REPLY_FORMATTERS[tool_name](
            result, language=language, exact=bool(args.get("time"))
        )
    return REPLY_FORMATTERS[tool_name](result)

"""Execute independently validated read-only calls in customer-specified order."""

import logging

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError

from integrations.agent.openrouter import READ_TOOLS, validate_tool_arguments
from integrations.booking_flow import (
    availability_page,
    date_range_for_date,
    filter_slots_by_time_preference,
    resolve_service,
)
from integrations.calendar.base import CalendarProviderError
from integrations.customer_replies import LANGUAGES, TEXT
from integrations.tools.dispatcher import dispatch_tool, run_tool

logger = logging.getLogger(__name__)


def execute_reads(calls, conversation, language):
    if not 1 <= len(calls) <= 4:
        raise ValueError("Invalid batch size")
    for call in calls:
        if call.tool not in READ_TOOLS:
            raise ValueError("Read calls only")
        validate_tool_arguments(call.tool, call.tool_args)
    replies = []
    for call in calls:
        args = call.tool_args
        try:
            if call.tool == "check_availability":
                tenant = conversation.tenant
                day = args.get("date")
                service = resolve_service(tenant, args.get("service_name"))
                if args.get("service_name") and service is None:
                    raise ValueError("Unknown service")
                slots = dispatch_tool(
                    "check_availability",
                    tenant=tenant,
                    service=service,
                    date_range=date_range_for_date(tenant, day) if day else None,
                )
                slots = filter_slots_by_time_preference(
                    slots,
                    tenant,
                    (
                        "any"
                        if any(
                            args.get(k) for k in ("time", "after_time", "before_time")
                        )
                        else args.get("time_preference")
                    ),
                )
                slots, _, more = availability_page(
                    slots,
                    tenant,
                    exact_time=args.get("time"),
                    after_time=args.get("after_time"),
                    before_time=args.get("before_time"),
                )
                from zoneinfo import ZoneInfo

                zone = ZoneInfo(tenant.timezone)

                def local_value(slot):
                    value = slot.start
                    return (
                        value.replace(tzinfo=zone)
                        if value.utcoffset() is None
                        else value.astimezone(zone)
                    )

                reply = ", ".join(
                    local_value(s).strftime("%Y-%m-%d %H:%M") for s in slots
                )
                reply = reply or TEXT["unavailable"][LANGUAGES.index(language)]
                if more:
                    reply += "\n" + TEXT["more"][LANGUAGES.index(language)]
            else:
                reply = run_tool(call.tool, args, conversation, language=language)
        except (
            ValueError,
            DatabaseError,
            CalendarProviderError,
            PermissionDenied,
        ) as exc:
            logger.warning(
                "Read failed tool=%s error_type=%s", call.tool, type(exc).__name__
            )
            reply = TEXT["lookup_failed"][LANGUAGES.index(language)]
        replies.append(reply)
    return "\n".join(replies)

import logging
import time

from celery import shared_task
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from redis import Redis

from bookings.lifecycle import confirm_operation, propose_operation
from conversations.models import Conversation, Message
from integrations.agent.mock import MockAgent
from integrations.agent.openrouter import OpenRouterAgent, validate_tool_arguments
from integrations.booking_flow import (
    availability_page,
    clear_pending_state,
    date_range_for_date,
    filter_slots_by_time_preference,
    merge_pending_state,
    next_availability_range,
    parse_slot,
    pending_updates_from_tool,
    reconcile_selected_slot,
    resolve_service,
    serialize_slots,
    slot_was_offered,
)
from integrations.booking_proposals import (
    _supersede,
    handle_pending,
    matching_create_proposal,
    offer_version,
    present_operation,
    propose_change,
    render_operation,
    selected_offer,
    update_booking_request,
)
from integrations.customer_replies import (
    booking_lookup_signals,
    language_for,
    render_availability,
)
from integrations.models import InboundWork, OutboundDelivery
from integrations.read_batch import execute_reads
from integrations.tools.dispatcher import dispatch_tool, run_tool
from integrations.transaction_replies import message as localized_transaction_message
from integrations.whatsapp import send_text_message
from integrations.work import (
    StaleClaim,
    current_claim,
    process_conversation,
    save_conversation,
)

logger = logging.getLogger(__name__)

DEBOUNCE_SECONDS = 5
BUFFER_TTL_SECONDS = 3600
FALLBACK_REPLY = (
    "Sorry, something went wrong on our side. Please try again in a moment."
)

_DRAIN_BUFFER_SCRIPT = """
local current_timestamp = redis.call("GET", KEYS[2])

if not current_timestamp or current_timestamp ~= ARGV[1] then
    return {}
end

local messages = redis.call("LRANGE", KEYS[1], 0, -1)

redis.call("DEL", KEYS[1])
redis.call("DEL", KEYS[2])

return messages
"""


def _buffer_key(tenant_id, end_user_id):
    return f"whatsapp:buffer:{tenant_id}:{end_user_id}"


def _last_message_key(tenant_id, end_user_id):
    return f"whatsapp:last-message:{tenant_id}:{end_user_id}"


def _redis_client():
    return Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
    )


def _get_agent():
    """Return the configured conversational agent."""
    if settings.AGENT_BACKEND == "mock":
        return MockAgent()

    if settings.AGENT_BACKEND == "openrouter":
        return OpenRouterAgent()

    raise ImproperlyConfigured(f"Unsupported AGENT_BACKEND: {settings.AGENT_BACKEND!r}")


def process_buffered_messages(
    tenant_id,
    end_user_id,
    messages,
):
    """Process original messages within their validated conversation."""
    if not messages:
        return

    conversation = messages[-1].conversation
    if conversation is not None:
        conversation.refresh_from_db(fields=["status", "pending_intent_state"])

    if (
        conversation is None
        or conversation.tenant_id != tenant_id
        or conversation.end_user_id != end_user_id
        or conversation.status
        not in (
            Conversation.Status.ACTIVE,
            Conversation.Status.AWAITING_USER,
        )
        or any(message.conversation_id != conversation.pk for message in messages)
    ):
        logger.warning(
            "Cannot process inactive or mismatched conversation "
            "tenant_id=%s end_user_id=%s",
            tenant_id,
            end_user_id,
        )
        return

    try:
        turn = "\n".join(message.content or "" for message in messages)
        from conversations.handoff import handoff_reason, request_handoff
        from integrations.customer_replies import remember_explicit_language

        remember_explicit_language(turn, conversation)
        reason = handoff_reason(turn)
        if reason:
            reply = request_handoff(
                conversation, reason, language_for(turn, conversation)
            )
            if reply is not None:
                send_text_message(conversation, reply)
            return
        simulated = settings.AGENT_BACKEND == "mock"
        if simulated:
            pending_reply = handle_pending(conversation, turn)
            if pending_reply:
                send_text_message(conversation, pending_reply)
                return
        response = _get_agent().respond(
            conversation=conversation,
            messages=messages,
        )

        if response.action == "reply":
            reply = response.text
            personal, assertion = booking_lookup_signals(turn, reply or "")
            recall_only = False
            if personal and not assertion and settings.AGENT_BACKEND == "openrouter":
                try:
                    recall_only = (
                        _get_agent().classify_booking_read_guard(turn, reply or "")
                        is True
                    )
                except Exception:
                    logger.warning(
                        "Booking read interpretation failed; using scoped read"
                    )
            if assertion or (personal and not recall_only):
                reply = run_tool(
                    "get_customer_bookings",
                    {},
                    conversation,
                    language=language_for(turn, conversation),
                )
            send_text_message(conversation, reply)
            return

        if response.action == "read_batch":
            reply = execute_reads(
                response.calls, conversation, language_for(turn, conversation)
            )
            send_text_message(conversation, reply)
            return
        if response.action != "tool_call":
            raise ValueError("Unsupported agent action")

        logger.info(
            "Agent requested tool call tool=%s tenant_id=%s end_user_id=%s",
            response.tool,
            tenant_id,
            end_user_id,
        )

        tool_args = dict(response.tool_args)
        if response.tool == "update_booking_request":
            validate_tool_arguments(response.tool, tool_args)
            reply = update_booking_request(
                conversation, tool_args, language_for(turn, conversation), turn
            )
            send_text_message(conversation, reply)
            return
        state = conversation.pending_intent_state or {}
        reference = state.get("operation_id")
        if reference and response.tool == "create_booking":
            existing = matching_create_proposal(
                conversation, reference, tool_args, turn
            )
            if existing:
                send_text_message(
                    conversation,
                    present_operation(
                        conversation,
                        existing,
                        language=language_for(turn, conversation),
                    ),
                )
                return
        if reference and response.tool in {
            "create_booking",
            "propose_attendee_booking",
            "cancel_booking",
            "reschedule_booking",
            "check_availability",
            "ask_clarification",
        }:
            # New appointment criteria invalidate the old authority even if lookup fails.  # noqa: E501
            material = set(tool_args) - {"text"}
            if material:
                _supersede(conversation, reference, retain_draft=True)
        state_updates = pending_updates_from_tool(
            response.tool,
            tool_args,
        )

        if response.tool == "propose_attendee_booking":
            from bookings.group_booking import handle_group_tool

            reply = handle_group_tool(
                conversation, tool_args, turn, f"inbound:{messages[-1].pk}"
            )
            send_text_message(conversation, reply)
            return
        if response.tool in {"cancel_booking", "reschedule_booking"}:
            reply = propose_change(
                conversation,
                response.tool,
                tool_args,
                f"inbound:{messages[-1].pk}",
                language=language_for(turn, conversation),
            )
            send_text_message(conversation, reply)
            return
        if response.tool == "ask_clarification":
            if "attendees" in state_updates:
                state_updates["attendee_draft"] = {
                    "items": state_updates.pop("attendees")
                }
            merge_pending_state(
                conversation,
                state_updates,
                awaiting=True,
            )

            reply_text = dispatch_tool(
                "ask_clarification",
                text=tool_args["text"],
            )

            send_text_message(
                conversation,
                reply_text,
            )
            return

        if response.tool == "check_availability":
            previous_state = dict(conversation.pending_intent_state or {})
            state = merge_pending_state(
                conversation,
                state_updates,
                awaiting=True,
            )

            explicit_date = tool_args.get("date")
            date_text = explicit_date or state.get("date")

            # More times and another day are distinct requests. An explicit date wins.
            same_day_more = bool(tool_args.get("next_options")) and not tool_args.get(
                "different_day"
            )
            another_day = bool(tool_args.get("different_day"))
            continuation = same_day_more or another_day
            next_range = None
            cursor = None
            page_day = previous_state.get("availability_day") or previous_state.get(
                "last_offered_date"
            )
            # Generic continuation after an empty search advances the bounded
            # search cursor. An explicitly requested date or changed search
            # constraint must instead be searched on its own terms.
            changed_search = any(
                tool_args.get(key) is not None
                and tool_args.get(key) != previous_state.get(saved)
                for key, saved in (
                    ("time", "availability_time"),
                    ("after_time", "availability_after"),
                    ("before_time", "availability_before"),
                    ("service_name", "service_name"),
                )
            ) or (
                bool(tool_args.get("time_preference"))
                and tool_args["time_preference"]
                != (previous_state.get("time_preference") or "any")
            )
            advance_empty = (
                same_day_more
                and not explicit_date
                and not changed_search
                and not previous_state.get("offered_slots")
                and not previous_state.get("availability_more")
            )
            if (another_day or advance_empty) and not explicit_date:
                last_date = previous_state.get("search_cursor_date") or page_day
                if last_date:
                    next_range = next_availability_range(conversation.tenant, last_date)
            elif (
                same_day_more
                and page_day
                and (not explicit_date or explicit_date == page_day)
            ):
                date_text = page_day
                if previous_state.get("availability_more"):
                    cursor = previous_state.get("availability_cursor")
            exact_time = tool_args.get("time") or (
                previous_state.get("availability_time") if continuation else None
            )
            after_time = tool_args.get("after_time") or (
                previous_state.get("availability_after") if continuation else None
            )
            before_time = tool_args.get("before_time") or (
                previous_state.get("availability_before") if continuation else None
            )
            if tool_args.get("time"):
                after_time, before_time = tool_args.get("after_time"), tool_args.get(
                    "before_time"
                )
            if tool_args.get("after_time") or tool_args.get("before_time"):
                exact_time = tool_args.get("time")
            time_preference = (
                tool_args.get("time_preference")
                or state.get("time_preference")
                or "any"
            )
            if exact_time or after_time or before_time:
                time_preference = "any"
            if any(
                k in tool_args
                for k in ("time", "after_time", "before_time", "time_preference")
            ):
                cursor = None
            service_name = tool_args.get("service_name") or state.get("service_name")

            date_range = next_range or (
                date_range_for_date(
                    conversation.tenant,
                    date_text,
                )
                if date_text
                else None
            )

            service = resolve_service(
                conversation.tenant,
                service_name,
            )

            availability_args = {
                "tenant": conversation.tenant,
                "date_range": date_range,
            }

            if service_name and service is None:
                merge_pending_state(
                    conversation,
                    {"offered_slots": []},
                    awaiting=True,
                )
                send_text_message(
                    conversation,
                    localized_transaction_message(
                        "service_missing", language_for(turn, conversation)
                    ),
                )
                return

            if service is not None:
                availability_args["service"] = service

            merge_pending_state(
                conversation,
                {"offered_slots": []},
                awaiting=True,
            )

            result = dispatch_tool(
                "check_availability",
                **availability_args,
            )

            result = filter_slots_by_time_preference(
                result,
                conversation.tenant,
                time_preference,
            )

            result, last_offered_date, has_more = availability_page(
                result,
                conversation.tenant,
                exact_time=exact_time,
                after_time=after_time,
                before_time=before_time,
                cursor=cursor,
            )

            offered_slots = serialize_slots(result)

            merge_pending_state(
                conversation,
                {
                    "offered_slots": offered_slots,
                    "offer_version": offer_version(service, conversation.tenant),
                },
                awaiting=True,
            )

            # None must clear the previous pagination cursor.
            current_state = dict(conversation.pending_intent_state or {})
            current_state["last_offered_date"] = last_offered_date
            for key in ("slot_start", "slot_end", "deferred"):
                current_state.pop(key, None)
            current_state.update(
                {
                    "availability_day": last_offered_date
                    or (date_text if next_range is None else None),
                    "availability_cursor": (
                        result[-1].start.isoformat() if result else None
                    ),
                    "availability_more": has_more,
                    "availability_time": exact_time,
                    "availability_after": after_time,
                    "availability_before": before_time,
                    "time_preference": time_preference,
                }
            )
            if next_range is not None:
                current_state.pop("date", None)
            if last_offered_date:
                current_state["search_cursor_date"] = last_offered_date
            elif date_range is not None:
                from datetime import timedelta
                from zoneinfo import ZoneInfo

                tenant_tz = ZoneInfo(conversation.tenant.timezone)
                searched_last_day = date_range.end.astimezone(
                    tenant_tz
                ).date() - timedelta(days=1)
                current_state["search_cursor_date"] = searched_last_day.isoformat()
            else:
                current_state.pop("search_cursor_date", None)
            conversation.pending_intent_state = current_state
            save_conversation(conversation, ["pending_intent_state"])

            reply_text = render_availability(
                result,
                language=language_for(turn, conversation),
                tenant=conversation.tenant,
                more=has_more,
                exact_time=exact_time,
                complete_day=bool(
                    same_day_more
                    and next_range is None
                    and result
                    and not has_more
                    and not exact_time
                ),
            )

            send_text_message(
                conversation,
                reply_text,
            )
            return

        if response.tool == "create_booking":
            state = dict(conversation.pending_intent_state or {})

            service_name = tool_args.get("service_name") or state.get("service_name")
            slot_start = tool_args.get("slot_start") or state.get("slot_start")
            slot_end = tool_args.get("slot_end") or state.get("slot_end")

            if not service_name or not slot_start or not slot_end:
                reply_text = dispatch_tool(
                    "ask_clarification",
                    text=(
                        localized_transaction_message(
                            "missing_selection", language_for(turn, conversation)
                        )
                    ),
                )

                send_text_message(
                    conversation,
                    reply_text,
                )
                return

            service = resolve_service(
                conversation.tenant,
                service_name,
            )

            if service is None:
                reply_text = dispatch_tool(
                    "ask_clarification",
                    text=(
                        localized_transaction_message(
                            "service_missing", language_for(turn, conversation)
                        )
                    ),
                )

                send_text_message(
                    conversation,
                    reply_text,
                )
                return

            slot = parse_slot(
                conversation.tenant,
                slot_start,
                slot_end,
            )

            slot, conflict = reconcile_selected_slot(
                conversation.tenant, turn, state, service, slot
            )
            if slot is None:
                send_text_message(
                    conversation,
                    localized_transaction_message(
                        "time_conflict", language_for(turn, conversation), time=conflict
                    ),
                )
                return
            # Store exactly the same canonical instant that is sent to the operation.
            state_updates.update(
                service_name=service.name,
                slot_start=slot.start.isoformat(),
                slot_end=slot.end.isoformat(),
            )
            offered = slot_was_offered(slot, state.get("offered_slots"))
            matching_service = (
                state.get("service_name") or ""
            ).casefold() == service.name.casefold()
            recovering = bool(state.get("deferred"))
            if not offered or not matching_service or recovering:
                # Refresh the exact date from authoritative availability. Never execute a  # noqa: E501
                # recovered or inferred choice directly. The next explicit assent must
                # refer to a persisted proposal with the exact verified appointment.
                from zoneinfo import ZoneInfo

                day = (
                    slot.start.astimezone(ZoneInfo(conversation.tenant.timezone))
                    .date()
                    .isoformat()
                )
                fresh = dispatch_tool(
                    "check_availability",
                    tenant=conversation.tenant,
                    service=service,
                    date_range=date_range_for_date(conversation.tenant, day),
                )
                if not slot_was_offered(slot, serialize_slots(fresh)):
                    send_text_message(
                        conversation,
                        localized_transaction_message(
                            "selection_unavailable", language_for(turn, conversation)
                        ),
                    )
                    return
                if not offered or not matching_service:
                    # A fresh result is not consent. Create a durable proposal rather
                    # than an unsupported conversational confirmation question.
                    merge_pending_state(
                        conversation,
                        {
                            "service_name": service.name,
                            "date": day,
                            "offered_slots": serialize_slots([slot]),
                            "offer_version": offer_version(
                                service, conversation.tenant
                            ),
                            "slot_start": slot.start.isoformat(),
                            "slot_end": slot.end.isoformat(),
                            "deferred": True,
                        },
                    )
                    recovering = True
            merge_pending_state(conversation, state_updates, awaiting=True)

            op = propose_operation(
                conversation,
                "create",
                key=f"inbound:{messages[-1].pk}",
                service=service,
                start=slot.start,
            )
            if (
                simulated
                and not recovering
                and offered
                and matching_service
                and selected_offer(turn, slot, state, service)
            ):
                result = confirm_operation(conversation, op.pk)
                clear_pending_state(conversation)
                reply = render_operation(
                    result,
                    conversation.tenant,
                    language=language_for(turn, conversation),
                )
            else:
                reply = present_operation(
                    conversation, op, language=language_for(turn, conversation)
                )
            send_text_message(conversation, reply)
            return

        if response.tool in {
            "get_customer_bookings",
            "get_booking_status",
            "list_services",
            "get_business_info",
        }:
            reply = run_tool(
                response.tool,
                tool_args,
                conversation,
                language=language_for(turn, conversation),
            )
            send_text_message(conversation, reply)
            return

        reply_text = run_tool(
            response.tool,
            tool_args,
            conversation,
        )

        send_text_message(
            conversation,
            reply_text,
        )

    except StaleClaim:
        raise
    except Exception:
        if current_claim.get():
            raise
        logger.error(
            "Agent/tool processing failed tenant_id=%s end_user_id=%s",
            tenant_id,
            end_user_id,
        )
        from integrations.transaction_replies import message as localized_message

        send_text_message(
            conversation,
            localized_message("fallback", language_for(turn, conversation)),
        )


def buffer_inbound_message(
    tenant_id,
    end_user_id,
    message_id,
):
    scheduled_at = time.time_ns()

    client = _redis_client()

    with client.pipeline(transaction=True) as pipeline:
        pipeline.rpush(
            _buffer_key(tenant_id, end_user_id),
            str(message_id),
        )
        pipeline.set(
            _last_message_key(tenant_id, end_user_id),
            str(scheduled_at),
        )
        pipeline.expire(
            _buffer_key(tenant_id, end_user_id),
            BUFFER_TTL_SECONDS,
        )
        pipeline.expire(
            _last_message_key(tenant_id, end_user_id),
            BUFFER_TTL_SECONDS,
        )
        pipeline.execute()

    debounce_buffer_task.apply_async(
        args=(tenant_id, end_user_id, scheduled_at),
        countdown=DEBOUNCE_SECONDS,
    )


@shared_task
def debounce_buffer_task(
    tenant_id,
    end_user_id,
    scheduled_at,
):
    client = _redis_client()

    messages = client.eval(
        _DRAIN_BUFFER_SCRIPT,
        2,
        _buffer_key(tenant_id, end_user_id),
        _last_message_key(tenant_id, end_user_id),
        str(scheduled_at),
    )

    if not messages:
        return

    message_ids = [int(raw_id) for raw_id in messages]
    saved_messages = Message.objects.in_bulk(message_ids)

    batch = [
        saved_messages[message_id]
        for message_id in message_ids
        if message_id in saved_messages
    ]

    if not batch:
        return

    if (
        isinstance(batch[0], Message)
        and InboundWork.objects.filter(message_id__in=message_ids).exists()
    ):
        for conversation_id in dict.fromkeys(msg.conversation_id for msg in batch):
            process_conversation(conversation_id)
        return
    process_buffered_messages(tenant_id, end_user_id, batch)


@shared_task
def reconcile_messages():
    from django.utils import timezone

    from integrations.calendar_sync import reconcile_calendar_changes
    from integrations.delivery import deliver

    now = timezone.now()
    OutboundDelivery.objects.filter(status="sending", available_at__lte=now).update(
        status="unknown", last_error="abandoned_send"
    )
    ids = (
        InboundWork.objects.filter(
            status__in=["pending", "processing"], available_at__lte=now
        )
        .order_by("message__conversation_id")
        .values_list("message__conversation_id", flat=True)
        .distinct()[:100]
    )
    for conversation_id in list(ids):
        process_conversation(conversation_id)
    deliveries = OutboundDelivery.objects.filter(
        status="pending", available_at__lte=now
    ).order_by("pk")
    for pk in list(deliveries.values_list("pk", flat=True)[:100]):
        deliver(pk)
    reconcile_calendar_changes()

"""Durable, customer-bound proposals and transactional appointment changes."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from bookings.models import Booking, BookingChange, BookingOperation, Service
from conversations.models import Conversation
from integrations.booking_flow import date_range_for_date
from integrations.calendar.base import CalendarProviderError
from integrations.calendar_sync import has_bound_event, sync_binding
from integrations.tools.availability import compute_available_slots, external_busy
from integrations.tools.booking import SLOT_CONFLICT_CONSTRAINTS, _constraint_name
from integrations.work import fenced, store_change_reply
from tenants.models import Tenant


def _context(conversation, actor):
    if actor is not None:
        if (
            not actor.is_active
            or actor.role not in ("owner", "staff")
            or not actor.tenant_id
        ):
            raise PermissionDenied
        if conversation and actor.tenant_id != conversation.tenant_id:
            raise PermissionDenied
        return actor.tenant_id
    if not conversation or conversation.end_user.tenant_id != conversation.tenant_id:
        raise PermissionDenied
    if conversation.status not in (
        Conversation.Status.ACTIVE,
        Conversation.Status.AWAITING_USER,
    ):
        raise PermissionDenied
    return conversation.tenant_id


def _snapshot(booking):
    return {
        "start": booking.scheduled_start.isoformat(),
        "end": booking.scheduled_end.isoformat(),
        "status": booking.status,
        "revision": booking.revision,
    }


def _service_snapshot(service):
    if service is None:
        return {}
    price = getattr(service, "price", None)
    return {
        "id": service.pk,
        "name": service.name,
        "duration": service.duration_minutes,
        "price": str(price) if price is not None else None,
        "currency": getattr(service, "currency", ""),
    }


@fenced
@transaction.atomic
def propose_operation(
    conversation, kind, *, key, target=None, start=None, service=None, actor=None
):
    tenant = Tenant.objects.select_for_update().get(
        pk=_context(conversation, actor), is_active=True
    )
    if kind not in ("create", "move", "cancel") or not key or len(key) > 128:
        raise ValidationError("Invalid booking operation")
    if (kind == "create") != (target is None):
        raise ValidationError("Select the appointment to change")
    customer_id = conversation.end_user_id if conversation else target.end_user_id
    if target:
        target = Booking.objects.select_for_update().get(
            pk=target.pk,
            tenant=tenant,
            end_user_id=customer_id,
            end_user__tenant=tenant,
        )
        service = target.service
    if service and service.tenant_id != tenant.pk:
        raise PermissionDenied
    if kind != "cancel" and (
        not start or timezone.is_naive(start) or not service or not service.is_active
    ):
        raise ValidationError("An active service and exact local time are required")
    if kind == "cancel" and start:
        raise ValidationError("Cancellation does not take a new time")
    op, created = BookingOperation.objects.get_or_create(
        tenant=tenant,
        idempotency_key=key,
        defaults=dict(
            conversation=conversation,
            actor=actor,
            end_user_id=customer_id,
            kind=kind,
            target=target,
            expires_at=timezone.now() + timedelta(minutes=15),
            payload={
                "start": start.isoformat() if start else None,
                "service": _service_snapshot(service),
                "target_revision": target.revision if target else None,
                "config_version": tenant.updated_at.isoformat(),
            },
        ),
    )
    if (
        op.end_user_id != customer_id
        or op.conversation_id != getattr(conversation, "pk", None)
        or op.actor_id != getattr(actor, "pk", None)
    ):
        raise PermissionDenied
    if created and conversation:
        BookingOperation.objects.filter(
            tenant=tenant, conversation=conversation, actor=actor, status="proposed"
        ).exclude(pk=op.pk).update(status="superseded")
    return op


def _apply(op, tenant, booking, busy):
    now = timezone.now()
    payload = op.payload
    if tenant.updated_at.isoformat() != payload["config_version"] or op.version != 1:
        return "stale", None
    if booking:
        if booking.status == "cancelled" and op.kind == "cancel":
            return "already_cancelled", None
        if (
            booking.revision != payload["target_revision"]
            or booking.status != "confirmed"
            or booking.scheduled_start <= now
        ):
            return "stale", None
        if not op.actor_id:
            if op.kind == "cancel":
                allowed, notice = (
                    tenant.allow_customer_cancellation,
                    tenant.cancellation_notice_minutes,
                )
            else:
                allowed, notice = (
                    tenant.allow_customer_rescheduling,
                    tenant.rescheduling_notice_minutes,
                )
            if not allowed or booking.scheduled_start < now + timedelta(minutes=notice):
                return "policy", None
    if op.kind == "cancel":
        booking.status = Booking.Status.CANCELLED
        booking.revision += 1
        booking.save(update_fields=["status", "revision", "updated_at"])
        return "cancelled", booking

    service = Service.objects.filter(
        tenant=tenant, pk=payload["service"]["id"], is_active=True
    ).first()
    if _service_snapshot(service) != payload["service"] or (
        booking and booking.service_id != service.pk
    ):
        return "stale", None
    start = datetime.fromisoformat(payload["start"]).astimezone(
        ZoneInfo(tenant.timezone)
    )
    day = date_range_for_date(tenant, start.date().isoformat())
    # A known binding permits moves to non-conflicting times. The full external
    # busy set is retained, so an overlapping own event still requires review.
    if (
        booking
        and booking.external_event_id
        and tenant.calendar_provider != Tenant.CalendarProvider.INTERNAL
        and not has_bound_event(booking, tenant)
    ):
        return "review_required", None
    if busy is None:
        return "lookup_failed", None
    slots = compute_available_slots(
        tenant,
        service,
        day,
        external_intervals=busy,
        not_before=now,
        exclude_booking_id=booking.pk if booking else None,
    )
    slot = next((s for s in slots if s.start == start), None)
    if slot is None:
        return "unavailable", None
    if booking:
        booking.scheduled_start, booking.scheduled_end = slot.start, slot.end
        booking.revision += 1
        booking.save(
            update_fields=["scheduled_start", "scheduled_end", "revision", "updated_at"]
        )
        return "moved", booking
    booking = Booking.objects.create(
        tenant=tenant,
        end_user_id=op.end_user_id,
        conversation_id=op.conversation_id,
        service=service,
        scheduled_start=slot.start,
        scheduled_end=slot.end,
        revision=1,
        service_name_at_booking=service.name,
        price_at_booking=payload["service"]["price"],
        currency_at_booking=payload["service"]["currency"],
    )
    return "created", booking


def confirm_operation(conversation, operation_id, *, actor=None):
    tenant_id = _context(conversation, actor)
    previews = BookingOperation.objects.select_related("tenant").filter(
        tenant_id=tenant_id,
        tenant__is_active=True,
        actor=actor,
        conversation=conversation,
        end_user__tenant_id=tenant_id,
    )
    if conversation:
        previews = previews.filter(end_user_id=conversation.end_user_id)
    preview = previews.get(pk=operation_id)
    if preview.kind == "group_create":
        if actor is not None:
            raise PermissionDenied
        from bookings.group_booking import confirm_group

        return confirm_group(conversation, preview)
    busy = []
    if (
        preview.kind != "cancel"
        and preview.status == "proposed"
        and preview.expires_at > timezone.now()
    ):
        local = datetime.fromisoformat(preview.payload["start"]).astimezone(
            ZoneInfo(preview.tenant.timezone)
        )
        day = date_range_for_date(preview.tenant, local.date().isoformat())
        try:
            busy = external_busy(preview.tenant, day)
        except CalendarProviderError:
            busy = None
    return _confirm_locked(conversation, operation_id, actor, busy)


@fenced
@transaction.atomic
def _confirm_locked(conversation, operation_id, actor, busy):
    tenant = Tenant.objects.select_for_update().get(
        pk=_context(conversation, actor), is_active=True
    )
    operations = BookingOperation.objects.select_for_update().filter(
        tenant=tenant, actor=actor, conversation=conversation, end_user__tenant=tenant
    )
    if conversation:
        operations = operations.filter(end_user_id=conversation.end_user_id)
    op = operations.get(pk=operation_id)
    if op.status in ("succeeded", "failed"):
        return op.result
    if op.status != "proposed":
        return {"outcome": op.status}
    from integrations.work import newer_customer_turn

    if newer_customer_turn(conversation):
        op.status = "superseded"
        op.save(update_fields=["status", "updated_at"])
        return {"outcome": "superseded"}
    if op.expires_at <= timezone.now():
        op.status = "expired"
        op.save(update_fields=["status", "updated_at"])
        return {"outcome": "expired"}
    booking = None
    if op.target_id:
        booking = Booking.objects.select_for_update().get(
            pk=op.target_id, tenant=tenant, end_user_id=op.end_user_id
        )
    before = _snapshot(booking) if booking else {}
    try:
        with transaction.atomic():
            outcome, changed = _apply(op, tenant, booking, busy)
    except IntegrityError as exc:
        if _constraint_name(exc) not in SLOT_CONFLICT_CONSTRAINTS:
            raise
        outcome, changed = "unavailable", None
    except CalendarProviderError:
        outcome, changed = "lookup_failed", None

    result = {"outcome": outcome}
    if changed:
        after = _snapshot(changed)
        sync = (
            "internal"
            if tenant.calendar_provider == Tenant.CalendarProvider.INTERNAL
            else "pending"
        )
        BookingChange.objects.create(
            operation=op,
            booking=changed,
            before=before,
            after=after,
            provider=tenant.calendar_provider,
            sync_status=sync,
            **sync_binding(tenant),
        )
        result.update(booking_id=changed.pk, **after, sync=sync)
        op.target = changed
    op.status = "succeeded" if changed or outcome == "already_cancelled" else "failed"
    op.result = result
    op.save(update_fields=["status", "result", "target", "updated_at"])
    store_change_reply(conversation, result)
    return result

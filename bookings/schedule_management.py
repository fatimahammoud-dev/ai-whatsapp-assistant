"""Owner-authorized schedule changes and emergency closures."""

import calendar
import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from bookings.lifecycle import _snapshot
from bookings.models import (
    BlockedDate,
    Booking,
    BookingChange,
    BookingOperation,
    EmergencyClosure,
)
from conversations.models import Conversation
from integrations.calendar_sync import sync_binding
from integrations.models import OutboundDelivery
from integrations.tools.availability import (
    DEFAULT_WORKING_HOURS,
    _working_hours_for_date,
)
from tenants.models import Tenant


def _owner_tenant(actor):
    if not actor.is_active or actor.role != "owner" or not actor.tenant_id:
        raise PermissionDenied("Owner authorization required.")

    return Tenant.objects.select_for_update().get(
        pk=actor.tenant_id,
        is_active=True,
    )


def _validate_period(first, last):
    if (
        not isinstance(first, date)
        or not isinstance(last, date)
        or isinstance(first, datetime)
        or isinstance(last, datetime)
        or last < first
        or (last - first).days > 365
    ):
        raise ValidationError("Invalid schedule period.")


def _days(first, last):
    _validate_period(first, last)

    for offset in range((last - first).days + 1):
        yield first + timedelta(days=offset)


def _affected(tenant, first, last):
    zone = ZoneInfo(tenant.timezone)

    start = datetime.combine(first, datetime.min.time(), tzinfo=zone)
    end = datetime.combine(
        last + timedelta(days=1),
        datetime.min.time(),
        tzinfo=zone,
    )

    return Booking.objects.filter(
        tenant=tenant,
        status=Booking.Status.CONFIRMED,
        scheduled_start__lt=end,
        scheduled_end__gt=max(start, timezone.now()),
    ).order_by("pk")


def _interval_bookings(tenant, first, last, interval):
    rows = _affected(tenant, first, last)
    if interval is None:
        return rows
    start, end = interval
    zone = ZoneInfo(tenant.timezone)
    if timezone.is_naive(start) or timezone.is_naive(end) or start >= end:
        raise ValidationError("Invalid emergency interval.")
    lower = datetime.combine(first, datetime.min.time(), tzinfo=zone)
    upper = datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    if start < lower or end > upper or end <= timezone.now():
        raise ValidationError(
            "Emergency interval must be within the selected dates and still in the future."  # noqa: E501
        )
    return rows.filter(scheduled_start__lt=end, scheduled_end__gt=start)


def _fingerprint(tenant, first, last, bookings, interval=None):
    data = {
        "tenant": tenant.pk,
        "version": tenant.updated_at.isoformat(),
        "first": first.isoformat(),
        "last": last.isoformat(),
        "bookings": [{"id": booking.pk, **_snapshot(booking)} for booking in bookings],
    }

    if interval is not None:
        data["interval"] = [value.isoformat() for value in interval]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@transaction.atomic
def preview_emergency_closure(actor, first, last, *, interval=None):
    tenant = _owner_tenant(actor)
    _validate_period(first, last)

    bookings = list(_interval_bookings(tenant, first, last, interval))

    return {
        "first": first.isoformat(),
        "last": last.isoformat(),
        "count": len(bookings),
        "bookings": [{"id": booking.pk, **_snapshot(booking)} for booking in bookings],
        "fingerprint": _fingerprint(tenant, first, last, bookings, interval),
        "interval_start": interval[0].isoformat() if interval else None,
        "interval_end": interval[1].isoformat() if interval else None,
    }


def _notification_text(tenant, booking, conversation):
    language = (getattr(booking.end_user, "preferred_language", "") or "en").lower()
    when = booking.scheduled_start.astimezone(ZoneInfo(tenant.timezone)).strftime(
        "%Y-%m-%d %H:%M"
    )
    texts = {
        "en": f"Your appointment on {when} has been cancelled due to an unexpected closure. Please contact us to arrange another appointment.",  # noqa: E501
        "ar": f"نعتذر، تم إلغاء موعدكم بتاريخ {when} بسبب إغلاق طارئ. يرجى التواصل معنا لتحديد موعد بديل.",  # noqa: E501
        "fr": f"Votre rendez-vous du {when} est annulé en raison d’une fermeture exceptionnelle. Veuillez nous contacter pour un autre rendez-vous.",  # noqa: E501
        "arabizi": f"Men3tizer, maw3adkon bi {when} telgha bi sabab ighle2 tare2. Tawasalo ma3na la n7added maw3ad badil.",  # noqa: E501
    }
    return tenant.business_name + ": " + texts.get(language, texts["en"])


@transaction.atomic
def confirm_emergency_closure(
    actor,
    first,
    last,
    *,
    fingerprint,
    request_id,
    confirmed=False,
    interval=None,
):
    tenant = _owner_tenant(actor)
    _validate_period(first, last)

    if confirmed is not True:
        raise ValidationError("Explicit confirmation required.")

    try:
        request_id = uuid.UUID(str(request_id))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Invalid request identifier.")

    record = EmergencyClosure.objects.filter(
        tenant=tenant,
        request_id=request_id,
    ).first()

    if record:
        if (
            record.actor_id != actor.pk
            or record.first_date != first
            or record.last_date != last
            or record.fingerprint != fingerprint
            or (record.interval_start, record.interval_end)
            != (interval or (None, None))
        ):
            raise ValidationError("Request identifier conflict.")

        return {
            **record.result,
            "outcome": "already_applied",
        }

    prefix = f"emergency:{request_id}:"

    previous = list(
        BookingOperation.objects.filter(
            tenant=tenant,
            idempotency_key__startswith=prefix,
        ).order_by("created_at")
    )

    if previous:
        for op in previous:
            if (
                op.actor_id != actor.pk
                or op.payload.get("first") != first.isoformat()
                or op.payload.get("last") != last.isoformat()
            ):
                raise ValidationError("Request identifier conflict.")

        return {
            "outcome": "already_applied",
            "cancelled": len(previous),
        }

    bookings = list(
        _interval_bookings(tenant, first, last, interval).select_for_update()
    )

    if fingerprint != _fingerprint(tenant, first, last, bookings, interval):
        raise ValidationError("Appointments changed. Preview again.")

    if interval is None:
        for day in _days(first, last):
            BlockedDate.objects.get_or_create(
                tenant=tenant,
                date=day,
                defaults={"reason": "Emergency closure"},
            )

    tenant.save(update_fields=["updated_at"])

    queued = 0
    manual = []

    for booking in bookings:
        before = _snapshot(booking)

        conversation = (
            Conversation.objects.filter(
                tenant=tenant,
                end_user_id=booking.end_user_id,
            )
            .order_by("-pk")
            .first()
        )

        booking.status = Booking.Status.CANCELLED
        booking.revision += 1
        booking.save(update_fields=["status", "revision", "updated_at"])

        after = _snapshot(booking)

        operation = BookingOperation.objects.create(
            tenant=tenant,
            actor=actor,
            end_user_id=booking.end_user_id,
            conversation=conversation,
            target=booking,
            kind="cancel",
            idempotency_key=f"{prefix}{booking.pk}",
            status="succeeded",
            expires_at=timezone.now(),
            payload={
                "reason": "emergency_closure",
                "first": first.isoformat(),
                "last": last.isoformat(),
                "request_id": str(request_id),
            },
            result={
                "outcome": "cancelled",
                "booking_id": booking.pk,
                **after,
            },
        )

        BookingChange.objects.create(
            operation=operation,
            booking=booking,
            before=before,
            after=after,
            provider=tenant.calendar_provider,
            sync_status=(
                "internal" if tenant.calendar_provider == "internal" else "pending"
            ),
            **sync_binding(tenant),
        )

        if conversation is None:
            manual.append(booking.pk)
            operation.result["notification"] = "manual_required"
        else:
            delivery, _ = OutboundDelivery.objects.get_or_create(
                logical_key=operation.pk,
                defaults={
                    "conversation": conversation,
                    "content": _notification_text(tenant, booking, conversation),
                },
            )

            queued += 1
            operation.result["notification"] = "queued"
            operation.result["delivery_id"] = delivery.pk

        operation.save(update_fields=["result", "updated_at"])

    result = {
        "outcome": "closed",
        "cancelled": len(bookings),
        "notifications_queued": queued,
        "manual_notification_required": manual,
    }

    EmergencyClosure.objects.create(
        tenant=tenant,
        actor=actor,
        request_id=request_id,
        first_date=first,
        last_date=last,
        fingerprint=fingerprint,
        interval_start=interval[0] if interval else None,
        interval_end=interval[1] if interval else None,
        result=result,
    )

    return result


@transaction.atomic
def set_monthly_schedule(actor, year, month, weekly_hours):
    tenant = _owner_tenant(actor)

    if not isinstance(weekly_hours, dict):
        raise ValidationError("Weekly schedule must be an object.")

    try:
        first = date(year, month, 1)
        last = date(
            year,
            month,
            calendar.monthrange(year, month)[1],
        )
    except (ValueError, TypeError):
        raise ValidationError("Invalid month.")

    valid_days = {
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
        "sat",
        "sun",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }

    normalized = {}

    for key, value in weekly_hours.items():
        key = str(key).lower()

        if key not in valid_days or key in normalized:
            raise ValidationError("Invalid weekday.")

        normalized[key] = value

    zone = ZoneInfo(tenant.timezone)
    hours = dict(tenant.working_hours or DEFAULT_WORKING_HOURS)
    exceptions = dict(hours.get("exceptions", {}))

    for day in _days(first, last):
        short = day.strftime("%a").lower()
        full = day.strftime("%A").lower()

        if short in normalized and full in normalized:
            raise ValidationError("Duplicate weekday.")

        try:
            windows = _working_hours_for_date(normalized, day)
        except (ValueError, TypeError, AttributeError):
            raise ValidationError("Invalid working intervals.")

        exceptions[day.isoformat()] = [
            [opening.strftime("%H:%M"), closing.strftime("%H:%M")]
            for opening, closing in windows
        ]

    affected = []

    for booking in _affected(tenant, first, last).select_for_update():
        start = booking.scheduled_start.astimezone(zone)
        end = booking.scheduled_end.astimezone(zone)

        windows = _working_hours_for_date(normalized, start.date())

        if not (
            start.date() == end.date()
            and any(
                opening <= start.time() and end.time() <= closing
                for opening, closing in windows
            )
        ):
            affected.append(booking.pk)

    if affected:
        return {
            "outcome": "conflict",
            "affected_booking_ids": affected,
        }

    hours["exceptions"] = exceptions
    tenant.working_hours = hours
    tenant.save(update_fields=["working_hours", "updated_at"])

    return {"outcome": "updated", "month": first.isoformat()}

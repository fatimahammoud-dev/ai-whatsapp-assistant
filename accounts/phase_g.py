"""Tenant workspace. All actions use scoped records and explicit POST consent."""

import calendar as month_calendar
import uuid
from datetime import date, datetime, time, timedelta
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from accounts.models import StaffUser
from bookings.lifecycle import confirm_operation, propose_operation
from bookings.models import (
    BlockedDate,
    Booking,
    BookingChange,
    BookingOperation,
    EmergencyClosure,
    Service,
)
from bookings.schedule_management import (
    _affected,
    confirm_emergency_closure,
    preview_emergency_closure,
    set_monthly_schedule,
)
from conversations.handoff import claim_handoff, resolve_handoff, resume_automation
from conversations.models import Conversation, EndUser, HandoffRequest, Message
from integrations.models import CalendarConnection, OutboundDelivery
from integrations.tools.availability import (
    DEFAULT_WORKING_HOURS,
    _working_hours_for_date,
)
from tenants.models import Tenant


def scoped(owner=False):
    def decorate(fn):
        @login_required
        @wraps(fn)
        def wrapped(request, *args, **kwargs):
            actor = (
                StaffUser.objects.select_related("tenant")
                .filter(
                    pk=request.user.pk,
                    is_active=True,
                    tenant__is_active=True,
                    role__in=["owner"] if owner else ["owner", "staff"],
                )
                .first()
            )
            if actor is None:
                raise PermissionDenied
            with timezone.override(ZoneInfo(actor.tenant.timezone)):
                return fn(request, actor, *args, **kwargs)

        return wrapped

    return decorate


def book_q(tenant):
    return (
        Booking.objects.filter(tenant=tenant, end_user__tenant=tenant)
        .filter(Q(service__isnull=True) | Q(service__tenant=tenant))
        .select_related("end_user", "service")
        .annotate(
            calendar_state=Subquery(
                BookingChange.objects.filter(
                    booking_id=OuterRef("pk"), operation__tenant=tenant
                )
                .order_by("-created_at", "-pk")
                .values("sync_status")[:1]
            )
        )
    )


def inbox_q(tenant):
    return (
        Conversation.objects.filter(tenant=tenant, end_user__tenant=tenant)
        .filter(Q(assigned_staff__isnull=True) | Q(assigned_staff__tenant=tenant))
        .select_related("end_user", "assigned_staff")
    )


def page(request, actor, section, **context):
    params = request.GET.copy()
    params.pop("page", None)
    titles = {
        "overview": "Dashboard",
        "bookings": "Bookings",
        "booking": "Appointment details",
        "inbox": "Conversations",
        "conversation": "Conversation details",
        "calendar": "Calendar",
        "customers": "Customers",
        "customer": "Customer details",
        "services": "Services & pricing",
        "settings": "Settings",
        "form": context.get("heading", "Settings"),
        "closures": "Closures & holidays",
        "staff": "Team & permissions",
        "integrations": "Integrations",
        "result": "Operation result",
    }
    group = {
        "overview": "dashboard",
        "bookings": "bookings",
        "booking": "bookings",
        "inbox": "conversations",
        "conversation": "conversations",
        "calendar": "calendar",
        "customers": "customers",
        "customer": "customers",
        "integrations": "integrations",
    }.get(section, "settings")
    return render(
        request,
        "staff/phase_g.html",
        dict(
            section=section,
            page_title=titles[section],
            active_nav=group,
            tenant=actor.tenant,
            actor=actor,
            owner=actor.role == "owner",
            query_prefix=params.urlencode(),
            **context,
        ),
    )


def receipt(request, actor, result):
    request.session["phase_g_result"] = {
        "actor": actor.pk,
        "tenant": actor.tenant_id,
        "result": result,
    }
    return redirect("phase-g-result")


@scoped()
@require_http_methods(["GET"])
def result_view(request, actor):
    data = request.session.get("phase_g_result", {})
    if data.get("actor") != actor.pk or data.get("tenant") != actor.tenant_id:
        return redirect("phase-g-home")
    result = data["result"]
    rows = []
    if result.get("emergency_request_id"):
        operations = (
            BookingOperation.objects.filter(
                tenant=actor.tenant,
                actor=actor,
                idempotency_key__startswith="emergency:"
                + result["emergency_request_id"]
                + ":",
            )
            .select_related("target", "end_user")
            .order_by("target_id")
        )
        ops = list(operations)
        deliveries = {
            d.logical_key: d
            for d in OutboundDelivery.objects.filter(
                logical_key__in=[op.pk for op in ops],
                conversation__tenant=actor.tenant,
                conversation__end_user__tenant=actor.tenant,
            )
        }
        changes = {
            c.operation_id: c.sync_status
            for c in BookingChange.objects.filter(
                operation__in=ops, booking__tenant=actor.tenant
            )
        }
        rows = [
            dict(
                op=op,
                delivery=deliveries.get(op.pk),
                sync=changes.get(op.pk, "Not recorded"),
            )
            for op in ops
        ]
    return page(request, actor, "result", result=result, emergency_rows=rows)


def audit(actor, obj, action, added=False):
    LogEntry.objects.create(
        user_id=actor.pk,
        content_type=ContentType.objects.get_for_model(obj),
        object_id=str(obj.pk),
        object_repr=f"{type(obj).__name__} {obj.pk}",
        action_flag=ADDITION if added else CHANGE,
        change_message=action,
    )


def lock_tenant(actor):
    return Tenant.objects.select_for_update().get(pk=actor.tenant_id, is_active=True)


def form_error(form, exc):
    form.add_error(
        None,
        (
            " ".join(exc.messages)
            if isinstance(exc, ValidationError)
            else "The operation could not be completed. Review the current state."
        ),
    )


class BusinessForm(forms.ModelForm):
    language_defaults = forms.MultipleChoiceField(
        choices=[
            ("en", "English"),
            ("ar", "Arabic"),
            ("fr", "French"),
            ("arabizi", "Arabizi"),
        ],
        required=False,
    )

    class Meta:
        model = Tenant
        fields = (
            "business_name",
            "vertical",
            "business_description",
            "public_phone",
            "public_email",
            "public_address",
            "parking_information",
            "timezone",
            "language_defaults",
            "memory_enabled",
        )

    def clean_timezone(self):
        value = self.cleaned_data["timezone"]
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise forms.ValidationError("Use a valid IANA timezone, e.g. Asia/Beirut.")
        return value

    def clean(self):
        data = super().clean()
        if (
            "timezone" in self.changed_data
            and self.instance.pk
            and Booking.objects.filter(
                tenant=self.instance,
                status="confirmed",
                scheduled_end__gt=timezone.now(),
            ).exists()
        ):
            self.add_error(
                "timezone",
                "Resolve future confirmed appointments before changing the timezone.",
            )
        if (
            "timezone" in self.changed_data
            and self.instance.pk
            and EmergencyClosure.objects.filter(
                tenant=self.instance,
                interval_end__gt=timezone.now(),
                reopened_at__isnull=True,
            ).exists()
        ):
            self.add_error(
                "timezone",
                "Resolve active emergency closures before changing timezone.",
            )
        return data


class PolicyForm(forms.ModelForm):
    class Meta:
        model = Tenant
        fields = (
            "default_slot_duration_minutes",
            "booking_buffer_minutes",
            "minimum_booking_notice_minutes",
            "maximum_booking_horizon_days",
            "allow_same_day_booking",
            "allow_customer_cancellation",
            "cancellation_notice_minutes",
            "allow_customer_rescheduling",
            "rescheduling_notice_minutes",
        )

    def clean(self):
        data = super().clean()
        for field in ("default_slot_duration_minutes", "booking_buffer_minutes"):
            if (
                field in data
                and not (1 if field.startswith("default") else 0) <= data[field] <= 1440
            ):
                self.add_error(field, "Enter a valid number of minutes (maximum 1440).")
        return data


class ServiceForm(forms.ModelForm):
    class Meta:
        model = Service
        fields = (
            "name",
            "description",
            "duration_minutes",
            "price",
            "currency",
            "is_active",
        )

    def clean(self):
        data = super().clean()
        if "duration_minutes" in data and not 1 <= data["duration_minutes"] <= 1440:
            self.add_error("duration_minutes", "Enter 1 to 1440 minutes.")
        if data.get("price") is not None:
            if data["price"] < 0:
                self.add_error("price", "Price cannot be negative.")
            currency = data.get("currency", "").strip().upper()
            if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
                self.add_error("currency", "Enter a three-letter currency code.")
            else:
                data["currency"] = currency
        return data


class SearchForm(forms.Form):
    q = forms.CharField(
        label="Search appointments",
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"placeholder": "Customer or service"}),
    )
    status = forms.ChoiceField(
        choices=[("", "All statuses")] + list(Booking.Status.choices), required=False
    )
    day = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    service = forms.ModelChoiceField(queryset=Service.objects.none(), required=False)

    def __init__(self, *args, tenant, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["service"].queryset = Service.objects.filter(
            tenant=tenant
        ).order_by("name")


def intervals(text):
    result = []
    for item in text.split(",") if text.strip() else []:
        try:
            a, b = item.strip().split("-")
            a = time.fromisoformat(a.strip())
            b = time.fromisoformat(b.strip())
            if (
                a.tzinfo
                or b.tzinfo
                or a.second
                or b.second
                or a.microsecond
                or b.microsecond
                or a >= b
            ):
                raise ValueError
        except ValueError:
            raise forms.ValidationError(
                "Use HH:MM-HH:MM, separated by commas, or leave blank for closed."
            )
        result.append([a.strftime("%H:%M"), b.strftime("%H:%M")])
    result.sort()
    if any(x[1] > y[0] for x, y in zip(result, result[1:])):
        raise forms.ValidationError("Intervals cannot overlap.")
    if len(result) > 12:
        raise forms.ValidationError("Maximum 12 intervals per day.")
    return result


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class MonthForm(forms.Form):
    month = forms.CharField(
        max_length=7, widget=forms.TextInput(attrs={"type": "month"})
    )
    confirm = forms.BooleanField(
        label="Replace the selected month’s date-specific schedule", required=True
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for d in DAYS:
            self.fields[d] = forms.CharField(
                label=dict(
                    zip(
                        DAYS,
                        (
                            "Monday",
                            "Tuesday",
                            "Wednesday",
                            "Thursday",
                            "Friday",
                            "Saturday",
                            "Sunday",
                        ),
                    )
                )[d],
                required=False,
                max_length=240,
                help_text="09:00-12:00, 13:00-17:00; blank = closed",
            )

    def clean_month(self):
        try:
            d = date.fromisoformat(self.cleaned_data["month"] + "-01")
            if d.year < 2000 or d.year > 2100:
                raise ValueError
        except ValueError:
            raise forms.ValidationError("Select a valid month.")
        return d

    def clean(self):
        data = super().clean()
        for d in DAYS:
            if d in data:
                try:
                    data[d] = intervals(data[d])
                except ValidationError as exc:
                    self.add_error(d, exc)
        return data


class ClosureForm(forms.Form):
    first = forms.DateField(
        label="Start date", widget=forms.DateInput(attrs={"type": "date"})
    )
    last = forms.DateField(
        label="End date", widget=forms.DateInput(attrs={"type": "date"})
    )
    mode = forms.ChoiceField(
        choices=[
            ("ordinary", "Ordinary full/partial closure or exceptional opening"),
            ("emergency", "Emergency closure — cancel affected appointments"),
        ]
    )
    hours = forms.CharField(
        label="Remaining open hours",
        required=False,
        max_length=240,
        help_text="Remaining open intervals, e.g. 09:00-12:00. Blank = full-day closure.",  # noqa: E501
    )
    start_time = forms.TimeField(
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}),
        help_text="Emergency only. Leave both times blank for full days.",
    )
    end_time = forms.TimeField(
        required=False, widget=forms.TimeInput(attrs={"type": "time"})
    )

    def clean(self):
        data = super().clean()
        if (
            data.get("first")
            and data.get("last")
            and not 0 <= (data["last"] - data["first"]).days <= 365
        ):
            self.add_error("last", "Select an ordered range of at most 366 days.")
        if "hours" in data:
            try:
                data["hours"] = intervals(data["hours"])
            except ValidationError as exc:
                self.add_error("hours", exc)
        if data.get("mode") == "emergency" and data.get("hours"):
            self.add_error(
                "hours", "Use emergency start and end times, not open intervals."
            )
        a, b = data.get("start_time"), data.get("end_time")
        if (a is None) != (b is None):
            self.add_error("end_time", "Enter both times or leave both blank.")
        if (a or b) and data.get("mode") != "emergency":
            self.add_error("start_time", "Times are for emergency closure only.")
        if a and b and data.get("first") == data.get("last") and a >= b:
            self.add_error("end_time", "End must follow start.")
        return data


@scoped()
@require_http_methods(["GET"])
def home(request, actor):
    tenant = actor.tenant
    today = timezone.localdate()
    zone = ZoneInfo(tenant.timezone)
    first = datetime.combine(today, time.min, zone)
    last = datetime.combine(today + timedelta(days=1), time.min, zone)
    bookings = book_q(tenant)
    confirmed = bookings.filter(status="confirmed")
    now = timezone.now()
    changes = BookingChange.objects.filter(
        booking__tenant=tenant,
        operation__tenant=tenant,
        booking__end_user__tenant=tenant,
    )
    metrics = [
        (
            "Today",
            confirmed.filter(
                scheduled_start__gte=first, scheduled_start__lt=last
            ).count(),
        ),
        ("Upcoming", confirmed.filter(scheduled_start__gte=now).count()),
        ("Open handoffs", inbox_q(tenant).filter(status="escalated").count()),
        (
            "Sync work / issues",
            changes.filter(
                sync_status__in=[
                    "pending",
                    "retry",
                    "unknown",
                    "permanent_failed",
                    "sending",
                ]
            ).count(),
        ),
    ]
    upcoming = confirmed.filter(scheduled_start__gte=now).order_by(
        "scheduled_start", "pk"
    )
    try:
        intervals_today = _working_hours_for_date(
            tenant.working_hours or DEFAULT_WORKING_HOURS, today
        )
    except (ValueError, TypeError, AttributeError):
        intervals_today = None
    return page(
        request,
        actor,
        "overview",
        metrics=metrics,
        bookings=upcoming[:8],
        upcoming_bookings=upcoming,
        working_today=intervals_today,
        whatsapp=bool(tenant.whatsapp_connected_at and tenant.phone_number_id),
    )


@scoped(owner=True)
@csrf_protect
@require_http_methods(["GET", "POST"])
def settings_view(request, actor, kind):
    form_cls = {"business": BusinessForm, "policies": PolicyForm}.get(kind)
    if not form_cls:
        raise PermissionDenied
    if request.method == "POST":
        with transaction.atomic():
            tenant = lock_tenant(actor)
            form = form_cls(request.POST, instance=tenant)
            if form.is_valid():
                obj = form.save()
                audit(actor, obj, "Workspace " + kind + " settings changed")
                return redirect("phase-g-settings", kind=kind)
    else:
        form = form_cls(instance=actor.tenant)
    return page(request, actor, "form", heading=kind.title() + " settings", form=form)


@scoped()
@require_http_methods(["GET"])
def services(request, actor):
    q = request.GET.get("q", "")[:100]
    rows = Service.objects.filter(tenant=actor.tenant).order_by("name", "pk")
    if q:
        rows = rows.filter(name__icontains=q)
    return page(
        request,
        actor,
        "services",
        rows=Paginator(rows, 25).get_page(request.GET.get("page")),
        q=q,
    )


@scoped(owner=True)
@csrf_protect
@require_http_methods(["GET", "POST"])
def service_edit(request, actor, pk=None):
    if request.method == "POST":
        with transaction.atomic():
            tenant = lock_tenant(actor)
            obj = (
                get_object_or_404(Service, tenant=tenant, pk=pk)
                if pk
                else Service(tenant=tenant)
            )
            form = ServiceForm(request.POST, instance=obj)
            if form.is_valid():
                obj = form.save()
                tenant.save(update_fields=["updated_at"])
                audit(actor, obj, "Workspace service saved", added=pk is None)
                return redirect("phase-g-services")
    else:
        form = ServiceForm(
            instance=(
                get_object_or_404(Service, tenant=actor.tenant, pk=pk)
                if pk
                else Service(tenant=actor.tenant)
            )
        )
    return page(
        request,
        actor,
        "form",
        heading="Edit service" if pk else "New service",
        form=form,
    )


@scoped(owner=True)
@csrf_protect
@require_http_methods(["GET", "POST"])
def schedule(request, actor):
    tenant = actor.tenant
    today = timezone.localdate()
    initial = {"month": today.strftime("%Y-%m")}
    monday = today - timedelta(days=today.weekday())
    for i, d in enumerate(DAYS):
        initial[d] = ", ".join(
            a.strftime("%H:%M") + "-" + b.strftime("%H:%M")
            for a, b in _working_hours_for_date(
                {
                    k: v
                    for k, v in (tenant.working_hours or DEFAULT_WORKING_HOURS).items()
                    if k != "exceptions"
                },
                monday + timedelta(days=i),
            )
        )
    form = MonthForm(
        request.POST if request.method == "POST" else None, initial=initial
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                month = form.cleaned_data["month"]
                result = set_monthly_schedule(
                    actor,
                    month.year,
                    month.month,
                    {d: form.cleaned_data[d] for d in DAYS},
                )
                if result["outcome"] == "updated":
                    audit(actor, tenant, "Monthly schedule changed")
                    return redirect("phase-g-schedule")
                form.add_error(
                    None,
                    "Existing confirmed appointments would be affected: "
                    + ", ".join(map(str, result["affected_booking_ids"])),
                )
        except ValidationError as exc:
            form_error(form, exc)
    conflicts = (
        book_q(tenant)
        .filter(pk__in=result.get("affected_booking_ids", []))
        .order_by("scheduled_start")
        if request.method == "POST" and "result" in locals()
        else []
    )
    return page(
        request,
        actor,
        "form",
        heading="Monthly schedule",
        form=form,
        conflicts=conflicts,
        help_text="Blank weekday means closed. Existing confirmed bookings are protected. Monthly changes replace date-specific intervals; full-day BlockedDate records remain in force.",  # noqa: E501
    )


def ordinary_apply(actor, first, last, hours):
    tenant = lock_tenant(actor)
    zone = ZoneInfo(tenant.timezone)
    affected = list(_affected(tenant, first, last).select_for_update())
    for booking in affected:
        start = booking.scheduled_start.astimezone(zone)
        end = booking.scheduled_end.astimezone(zone)
        if start.date() != end.date() or not any(
            time.fromisoformat(a) <= start.time()
            and end.time() <= time.fromisoformat(b)
            for a, b in hours
        ):
            raise ValidationError(
                "Existing confirmed appointments would be affected. Reschedule or use an explicit emergency preview."  # noqa: E501
            )
    if (
        hours
        and BlockedDate.objects.filter(
            tenant=tenant, date__range=(first, last)
        ).exists()
    ):
        raise ValidationError(
            "A full-day blocked record exists. Reopening it requires a separately authorized workflow."  # noqa: E501
        )
    config = dict(tenant.working_hours or DEFAULT_WORKING_HOURS)
    exceptions = dict(config.get("exceptions", {}))
    for i in range((last - first).days + 1):
        exceptions[(first + timedelta(days=i)).isoformat()] = hours
    config["exceptions"] = exceptions
    tenant.working_hours = config
    tenant.save(update_fields=["working_hours", "updated_at"])
    audit(actor, tenant, "Date-specific schedule changed")


def _local_boundary(day, clock, zone):
    value = datetime.combine(day, clock)
    first = value.replace(tzinfo=zone, fold=0)
    second = value.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        raise ValidationError(
            "Ambiguous or nonexistent local time. Choose a different time."
        )
    return first


def _closure_interval(tenant, data):
    zone = ZoneInfo(tenant.timezone)
    first, last = data["first"], data["last"]
    a, b = data.get("start_time"), data.get("end_time")
    if a is None and b is None:
        return (
            _local_boundary(first, time.min, zone),
            _local_boundary(last + timedelta(days=1), time.min, zone),
        )
    return (_local_boundary(first, a, zone), _local_boundary(last, b, zone))


def _verify_owner_password(actor, password):
    # Shared cache counter (atomic add/incr on Redis); fail closed on cache errors.
    key = "phase-g-plus-password:" + str(actor.pk)
    try:
        cache.add(key, 0, 300)
        attempts = cache.incr(key)
    except Exception as exc:
        raise ValidationError(
            "Confirmation temporarily unavailable. Try again."
        ) from exc
    if attempts > 5:
        raise ValidationError(
            "Too many attempts. Wait five minutes before trying again."
        )
    if not password or len(password) > 4096 or not actor.check_password(password):
        raise ValidationError("Incorrect or missing password. No changes were made.")
    cache.delete(key)


@scoped(owner=True)
@csrf_protect
@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def closures(request, actor):
    error = ""
    preview = None
    token = None
    mode = None
    details = []
    form = ClosureForm(
        request.POST if request.method == "POST" and "preview" in request.POST else None
    )
    if request.method == "POST" and "confirm" in request.POST:
        try:
            data = signing.loads(
                request.POST.get("token", ""), salt="phase-g-plus-closure", max_age=600
            )
            if data["tenant"] != actor.tenant_id or data["actor"] != actor.pk:
                raise PermissionDenied
            if request.POST.get("approve") != "yes":
                raise ValidationError("Explicit approval is required.")
            first = date.fromisoformat(data["first"])
            last = date.fromisoformat(data["last"])
            if data["mode"] == "emergency":
                _verify_owner_password(actor, request.POST.get("password", ""))
            with transaction.atomic():
                if data["mode"] == "emergency":
                    result = confirm_emergency_closure(
                        actor,
                        first,
                        last,
                        fingerprint=data["fingerprint"],
                        request_id=data["request_id"],
                        confirmed=True,
                        interval=(
                            datetime.fromisoformat(data["start"]),
                            datetime.fromisoformat(data["end"]),
                        ),
                    )
                    if result["outcome"] != "already_applied":
                        audit(actor, actor.tenant, "Emergency closure confirmed")
                    result = {**result, "emergency_request_id": data["request_id"]}
                else:
                    tenant = lock_tenant(actor)
                    if tenant.updated_at.isoformat() != data["version"]:
                        raise ValidationError("Configuration changed. Preview again.")
                    ordinary_apply(actor, first, last, data["hours"])
                    result = {"outcome": "updated"}
            return receipt(request, actor, result)
        except (signing.BadSignature, ValidationError, ValueError, KeyError) as exc:
            error = (
                " ".join(exc.messages)
                if isinstance(exc, ValidationError)
                else "Invalid or expired preview. Preview again."
            )
    elif request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        first = data["first"]
        last = data["last"]
        mode = data["mode"]
        try:
            with transaction.atomic():
                tenant = lock_tenant(actor)
                period = (
                    _closure_interval(tenant, data) if mode == "emergency" else None
                )
                preview = preview_emergency_closure(actor, first, last, interval=period)
                details = list(
                    book_q(tenant)
                    .filter(pk__in=[b["id"] for b in preview["bookings"]])
                    .order_by("scheduled_start", "pk")
                )
                preview["customers"] = len({b.end_user_id for b in details})
                token = signing.dumps(
                    dict(
                        tenant=tenant.pk,
                        actor=actor.pk,
                        first=first.isoformat(),
                        last=last.isoformat(),
                        mode=mode,
                        hours=data["hours"],
                        fingerprint=preview["fingerprint"],
                        version=tenant.updated_at.isoformat(),
                        request_id=str(uuid.uuid4()),
                        start=period[0].isoformat() if period else None,
                        end=period[1].isoformat() if period else None,
                    ),
                    salt="phase-g-plus-closure",
                )
        except ValidationError as exc:
            form_error(form, exc)
    active = EmergencyClosure.objects.filter(
        tenant=actor.tenant, interval_end__gt=timezone.now(), reopened_at__isnull=True
    ).order_by("interval_start")[:50]
    return page(
        request,
        actor,
        "closures",
        form=form,
        preview=preview,
        token=token,
        error=error,
        mode=mode,
        details=details,
        active_emergencies=active,
        closed=BlockedDate.objects.filter(
            tenant=actor.tenant, date__gte=timezone.localdate()
        ).order_by("date")[:30],
    )


@scoped(owner=True)
@csrf_protect
@sensitive_post_parameters("password")
@require_http_methods(["POST"])
def reopen_emergency(request, actor, pk):
    if request.POST.get("approve") != "yes":
        raise PermissionDenied
    try:
        _verify_owner_password(actor, request.POST.get("password", ""))
    except ValidationError as exc:
        return receipt(request, actor, {"outcome": " ".join(exc.messages)})
    with transaction.atomic():
        tenant = lock_tenant(actor)
        item = get_object_or_404(
            EmergencyClosure.objects.select_for_update(),
            tenant=tenant,
            pk=pk,
            interval_end__gt=timezone.now(),
        )
        if item.reopened_at is None:
            item.reopened_at = timezone.now()
            item.save(update_fields=["reopened_at"])
            tenant.save(update_fields=["updated_at"])
            audit(
                actor,
                item,
                "Emergency interval reopened; cancelled bookings not restored",
            )
    return receipt(
        request,
        actor,
        {
            "outcome": "Closure reopened; previously cancelled appointments remain cancelled."  # noqa: E501
        },
    )


@scoped()
@require_http_methods(["GET"])
def bookings(request, actor):
    form = SearchForm(request.GET, tenant=actor.tenant)
    rows = book_q(actor.tenant)
    if form.is_valid():
        data = form.cleaned_data
        if data["q"]:
            rows = rows.filter(
                Q(end_user__phone_number__icontains=data["q"])
                | Q(end_user__display_name__icontains=data["q"])
                | Q(service_name_at_booking__icontains=data["q"])
            )
        if data["status"]:
            rows = rows.filter(status=data["status"])
        if data["service"]:
            rows = rows.filter(service=data["service"])
        if data["day"]:
            start = datetime.combine(
                data["day"], time.min, ZoneInfo(actor.tenant.timezone)
            )
            end = datetime.combine(
                data["day"] + timedelta(days=1),
                time.min,
                ZoneInfo(actor.tenant.timezone),
            )
            rows = rows.filter(scheduled_start__gte=start, scheduled_start__lt=end)
    else:
        rows = rows.none()
    return page(
        request,
        actor,
        "bookings",
        form=form,
        rows=Paginator(rows.order_by("scheduled_start", "pk"), 25).get_page(
            request.GET.get("page")
        ),
    )


class ChangeForm(forms.Form):
    kind = forms.ChoiceField(
        choices=[("cancel", "Cancel appointment"), ("move", "Reschedule appointment")]
    )
    start = forms.DateTimeField(
        required=False, widget=forms.DateTimeInput(attrs={"type": "datetime-local"})
    )

    def clean(self):
        data = super().clean()
        if data.get("kind") == "move" and not data.get("start"):
            self.add_error("start", "Select the replacement local time.")
        if data.get("kind") == "cancel" and data.get("start"):
            self.add_error("start", "Leave the time blank when cancelling.")
        return data


@scoped()
@csrf_protect
@require_http_methods(["GET", "POST"])
def booking_detail(request, actor, pk):
    booking = get_object_or_404(book_q(actor.tenant), pk=pk)
    form = ChangeForm()
    proposal = None
    error = ""
    if request.method == "POST":
        # Restrict mutation to owners until an explicit delegated booking permission exists.  # noqa: E501
        if actor.role != "owner":
            raise PermissionDenied
        if "confirm" in request.POST:
            try:
                op_id = uuid.UUID(request.POST.get("operation", ""))
                op = get_object_or_404(
                    BookingOperation,
                    pk=op_id,
                    tenant=actor.tenant,
                    actor=actor,
                    target=booking,
                    conversation__isnull=True,
                )
                if request.POST.get("approve") != "yes":
                    raise ValidationError("Explicit approval is required.")
                result = confirm_operation(None, op.pk, actor=actor)
                return receipt(request, actor, result)
            except (ValueError, ValidationError) as exc:
                error = (
                    " ".join(exc.messages)
                    if isinstance(exc, ValidationError)
                    else "Invalid operation."
                )
        elif "preview" in request.POST:
            form = ChangeForm(request.POST)
            if form.is_valid():
                try:
                    proposal = propose_operation(
                        None,
                        form.cleaned_data["kind"],
                        key="staff:" + str(uuid.uuid4()),
                        target=booking,
                        start=form.cleaned_data.get("start"),
                        actor=actor,
                    )
                except ValidationError as exc:
                    form_error(form, exc)
    changes = (
        BookingChange.objects.filter(booking=booking, operation__tenant=actor.tenant)
        .select_related("operation")
        .order_by("-created_at")[:30]
    )
    return page(
        request,
        actor,
        "booking",
        booking=booking,
        form=form,
        proposal=proposal,
        proposal_start=(
            datetime.fromisoformat(proposal.payload["start"])
            if proposal and proposal.payload.get("start")
            else None
        ),
        changes=changes,
        error=error,
    )


@scoped()
@require_http_methods(["GET"])
def inbox(request, actor):
    q = request.GET.get("q", "")[:100]
    rows = inbox_q(actor.tenant)
    if q:
        rows = rows.filter(
            Q(end_user__display_name__icontains=q)
            | Q(end_user__phone_number__icontains=q)
        )
    status = request.GET.get("status", "")
    if status in Conversation.Status.values:
        rows = rows.filter(status=status)
    rows = rows.annotate(
        preview=Subquery(
            Message.objects.filter(conversation_id=OuterRef("pk"))
            .order_by("-created_at", "-pk")
            .values("content")[:1]
        )
    )
    return page(
        request,
        actor,
        "inbox",
        rows=Paginator(rows.order_by("-last_message_at", "-pk"), 25).get_page(
            request.GET.get("page")
        ),
        q=q,
        status=status,
    )


@scoped()
@csrf_protect
@require_http_methods(["GET", "POST"])
def conversation(request, actor, pk):
    c = get_object_or_404(inbox_q(actor.tenant), pk=pk)
    error = ""
    if request.method == "POST":
        action = {
            "claim": claim_handoff,
            "resolve": resolve_handoff,
            "resume": resume_automation,
        }.get(request.POST.get("action"))
        if not action:
            raise PermissionDenied
        try:
            action(actor, c.pk)
            return redirect("phase-g-conversation", pk=c.pk)
        except ValidationError as exc:
            error = " ".join(exc.messages)
    messages = Paginator(
        Message.objects.filter(conversation=c).order_by("-created_at", "-pk"), 50
    ).get_page(request.GET.get("page"))
    return page(
        request,
        actor,
        "conversation",
        conversation=c,
        rows=messages,
        related=book_q(actor.tenant)
        .filter(end_user=c.end_user)
        .order_by("-scheduled_start")[:15],
        handoff=HandoffRequest.objects.filter(
            conversation=c, resumed_at__isnull=True
        ).first(),
        error=error,
    )


@scoped()
@require_http_methods(["GET"])
def integrations(request, actor):
    tenant = actor.tenant
    connection = (
        CalendarConnection.objects.filter(
            tenant=tenant, provider=tenant.calendar_provider
        )
        .values("provider", "connected_at", "token_expires_at", "last_synced_at")
        .first()
    )
    changes = (
        BookingChange.objects.filter(
            booking__tenant=tenant,
            booking__end_user__tenant=tenant,
            operation__tenant=tenant,
        )
        .select_related("booking")
        .order_by("-created_at", "-pk")
    )
    providers = [
        dict(
            key=key,
            label=label,
            recorded=CalendarConnection.objects.filter(
                tenant=tenant, provider=key
            ).exists(),
        )
        for key, label in [
            ("google", "Google Calendar"),
            ("outlook", "Microsoft Outlook"),
        ]
    ]
    return page(
        request,
        actor,
        "integrations",
        connection=connection,
        connected_provider=(
            CalendarConnection.objects.filter(tenant=tenant)
            .values_list("provider", flat=True)
            .first()
        ),
        providers=providers,
        whatsapp=bool(tenant.whatsapp_connected_at and tenant.phone_number_id),
        rows=Paginator(changes, 25).get_page(request.GET.get("page")),
    )


@scoped(owner=True)
@require_http_methods(["GET"])
def staff(request, actor):
    return page(
        request,
        actor,
        "staff",
        rows=Paginator(
            StaffUser.objects.filter(tenant=actor.tenant).order_by("username"), 25
        ).get_page(request.GET.get("page")),
    )


@scoped(owner=True)
@csrf_protect
@require_http_methods(["POST"])
def staff_state(request, actor, pk):
    with transaction.atomic():
        tenant = lock_tenant(actor)
        user = get_object_or_404(
            StaffUser.objects.select_for_update(), tenant=tenant, role="staff", pk=pk
        )
        value = request.POST.get("active")
        if request.POST.get("approve") != "yes" or value not in ("yes", "no"):
            raise PermissionDenied
        if (
            value == "no"
            and Conversation.objects.filter(
                tenant=tenant, assigned_staff=user, status="escalated"
            ).exists()
        ):
            return receipt(
                request,
                actor,
                {"outcome": "Resolve assigned handoffs before disabling staff."},
            )
        user.is_active = value == "yes"
        user.save(update_fields=["is_active"])
        audit(actor, user, "Workspace staff activation changed")
    return redirect("phase-g-staff")


@scoped()
@require_http_methods(["GET"])
def calendar_view(request, actor):
    today = timezone.localdate()
    try:
        first = date.fromisoformat(
            request.GET.get("month", today.strftime("%Y-%m")) + "-01"
        )
        if not 2000 <= first.year <= 2100:
            raise ValueError
    except ValueError:
        first = today.replace(day=1)
    last = first.replace(day=month_calendar.monthrange(first.year, first.month)[1])
    zone = ZoneInfo(actor.tenant.timezone)
    start = datetime.combine(first, time.min, zone)
    stop = datetime.combine(last + timedelta(days=1), time.min, zone)
    counts = dict(
        book_q(actor.tenant)
        .filter(
            status="confirmed", scheduled_start__gte=start, scheduled_start__lt=stop
        )
        .order_by()
        .annotate(local_day=TruncDate("scheduled_start", tzinfo=zone))
        .values("local_day")
        .annotate(total=Count("pk"))
        .values_list("local_day", "total")
    )
    weeks = []
    for week in month_calendar.Calendar().monthdatescalendar(first.year, first.month):
        weeks.append(
            [
                dict(
                    day=d,
                    inside=d.month == first.month,
                    count=counts.get(d, 0),
                    today=d == today,
                )
                for d in week
            ]
        )
    previous = (first - timedelta(days=1)).replace(day=1)
    following = last + timedelta(days=1)
    try:
        selected = date.fromisoformat(
            request.GET.get(
                "day",
                (
                    today.isoformat()
                    if today.month == first.month and today.year == first.year
                    else first.isoformat()
                ),
            )
        )
    except ValueError:
        selected = first
    if not first <= selected <= last:
        selected = first
    day_start = datetime.combine(selected, time.min, zone)
    day_end = datetime.combine(selected + timedelta(days=1), time.min, zone)
    selected_rows = (
        book_q(actor.tenant)
        .filter(
            status="confirmed",
            scheduled_start__gte=day_start,
            scheduled_start__lt=day_end,
        )
        .order_by("scheduled_start", "pk")
    )
    return page(
        request,
        actor,
        "calendar",
        weeks=weeks,
        month=first.strftime("%Y-%m"),
        month_name=first.strftime("%B %Y"),
        previous_month=previous.strftime("%Y-%m") if previous.year >= 2000 else "",
        next_month=following.strftime("%Y-%m") if following.year <= 2100 else "",
        current_month=today.strftime("%Y-%m"),
        today=today,
        selected_day=selected,
        selected_rows=selected_rows,
    )


@scoped()
@require_http_methods(["GET"])
def settings_index(request, actor):
    return page(request, actor, "settings")


@scoped()
@csrf_protect
@sensitive_post_parameters("old_password", "new_password1", "new_password2")
@require_http_methods(["GET", "POST"])
def password_settings(request, actor):
    form = PasswordChangeForm(
        request.user, request.POST if request.method == "POST" else None
    )
    if request.method == "POST" and form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        return receipt(request, actor, {"outcome": "Password changed"})
    return page(request, actor, "form", heading="Account security", form=form)


@scoped()
@require_http_methods(["GET"])
def customers(request, actor):
    q = request.GET.get("q", "")[:100]
    rows = EndUser.objects.filter(tenant=actor.tenant)
    if q:
        rows = rows.filter(Q(display_name__icontains=q) | Q(phone_number__icontains=q))
    return page(
        request,
        actor,
        "customers",
        rows=Paginator(rows.order_by("display_name", "pk"), 25).get_page(
            request.GET.get("page")
        ),
        q=q,
    )


@scoped()
@require_http_methods(["GET"])
def customer_detail(request, actor, pk):
    customer = get_object_or_404(EndUser, tenant=actor.tenant, pk=pk)
    return page(
        request,
        actor,
        "customer",
        customer=customer,
        rows=Paginator(
            book_q(actor.tenant).filter(end_user=customer).order_by("-scheduled_start"),
            25,
        ).get_page(request.GET.get("page")),
        conversations=inbox_q(actor.tenant)
        .filter(end_user=customer)
        .order_by("-last_message_at")[:25],
    )


urlpatterns = [
    path("", home, name="phase-g-home"),
    path("result/", result_view, name="phase-g-result"),
    path("settings/", settings_index, name="phase-g-settings-index"),
    path("account/password/", password_settings, name="phase-g-password"),
    path("customers/", customers, name="phase-g-customers"),
    path("customers/<int:pk>/", customer_detail, name="phase-g-customer"),
    path("closures/<int:pk>/reopen/", reopen_emergency, name="phase-g-reopen"),
    path("settings/<str:kind>/", settings_view, name="phase-g-settings"),
    path("services/", services, name="phase-g-services"),
    path("services/new/", service_edit, name="phase-g-service-new"),
    path("services/<int:pk>/", service_edit, name="phase-g-service-edit"),
    path("schedule/", schedule, name="phase-g-schedule"),
    path("closures/", closures, name="phase-g-closures"),
    path("bookings/", bookings, name="phase-g-bookings"),
    path("bookings/<int:pk>/", booking_detail, name="phase-g-booking"),
    path("inbox/", inbox, name="phase-g-inbox"),
    path("inbox/<int:pk>/", conversation, name="phase-g-conversation"),
    path("integrations/", integrations, name="phase-g-integrations"),
    path("staff/", staff, name="phase-g-staff"),
    path("staff/<int:pk>/state/", staff_state, name="phase-g-staff-state"),
    path("calendar/", calendar_view, name="phase-g-calendar"),
]

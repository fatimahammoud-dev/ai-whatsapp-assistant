# Create your models here.
import uuid

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import (
    DateTimeRangeField,
    RangeBoundary,
    RangeOperators,
)
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from tenants.models import Tenant


class TsTzRange(models.Func):
    """The booking's time span as a half-open [start, end) tstzrange.

    Half-open is what makes back-to-back bookings (10:00-10:30 and
    10:30-11:00) legal while any real overlap is not.
    """

    function = "TSTZRANGE"
    output_field = DateTimeRangeField()


class Service(models.Model):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
    )
    name = models.CharField(max_length=255)
    duration_minutes = models.PositiveIntegerField()
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Booking(models.Model):
    class Status(models.TextChoices):
        CONFIRMED = "confirmed", "Confirmed"
        CANCELLED = "cancelled", "Cancelled"
        COMPLETED = "completed", "Completed"
        NO_SHOW = "no_show", "No Show"

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
    )
    end_user = models.ForeignKey(
        "conversations.EndUser",
        on_delete=models.CASCADE,
    )
    service = models.ForeignKey(
        Service,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    conversation = models.ForeignKey(
        "conversations.Conversation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    scheduled_start = models.DateTimeField()
    scheduled_end = models.DateTimeField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.CONFIRMED,
    )
    revision = models.PositiveIntegerField(default=0)
    attendee_name = models.CharField(max_length=80, blank=True, default="")
    attendee_relationship = models.CharField(
        max_length=16,
        blank=True,
        default="",
        choices=[
            ("", "Unspecified"),
            ("self", "Self"),
            ("sister", "Sister"),
            ("brother", "Brother"),
            ("mother", "Mother"),
            ("father", "Father"),
            ("partner", "Partner"),
            ("child", "Child"),
            ("relative", "Relative"),
            ("friend", "Friend"),
            ("other", "Other attendee"),
        ],
    )
    service_name_at_booking = models.CharField(max_length=255, blank=True)
    price_at_booking = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    currency_at_booking = models.CharField(max_length=3, blank=True)
    external_event_id = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["scheduled_start", "pk"]
        constraints = [
            ExclusionConstraint(
                name="exclude_overlapping_confirmed_bookings",
                expressions=[
                    ("tenant", RangeOperators.EQUAL),
                    (
                        TsTzRange(
                            "scheduled_start",
                            "scheduled_end",
                            RangeBoundary(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=models.Q(status="confirmed"),
            ),
            models.CheckConstraint(
                condition=models.Q(scheduled_end__gt=models.F("scheduled_start")),
                name="booking_end_after_start",
            ),
        ]

    def __str__(self):
        return f"Booking {self.pk} at {self.scheduled_start:%Y-%m-%d %H:%M}"

    def clean(self):
        super().clean()

        if (
            self.scheduled_start
            and self.scheduled_end
            and self.scheduled_end <= self.scheduled_start
        ):
            raise ValidationError(
                {"scheduled_end": "Scheduled end must be after scheduled start."}
            )


class BookingOperation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT)
    end_user = models.ForeignKey("conversations.EndUser", on_delete=models.PROTECT)
    conversation = models.ForeignKey(
        "conversations.Conversation", null=True, on_delete=models.PROTECT
    )
    actor = models.ForeignKey("accounts.StaffUser", null=True, on_delete=models.PROTECT)
    target = models.ForeignKey(Booking, null=True, on_delete=models.PROTECT)
    kind = models.CharField(max_length=16)
    idempotency_key = models.CharField(max_length=128)
    version = models.PositiveIntegerField(default=1)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default="proposed")
    result = models.JSONField(default=dict)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.kind} {self.pk} ({self.status})"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "idempotency_key"],
                name="unique_tenant_booking_operation",
            ),
        ]


class BookingChange(models.Model):
    """Immutable before/after evidence and desired provider state for an operation."""

    operation = models.ForeignKey(BookingOperation, on_delete=models.PROTECT)
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT)
    before = models.JSONField(default=dict)
    after = models.JSONField()
    provider = models.CharField(max_length=20)
    sync_status = models.CharField(max_length=20)
    sync_connection_id = models.PositiveBigIntegerField(null=True, blank=True)
    sync_calendar_id = models.CharField(max_length=255, blank=True)
    sync_event_id = models.CharField(max_length=255, blank=True)
    sync_attempts = models.PositiveSmallIntegerField(default=0)
    sync_available_at = models.DateTimeField(
        default=timezone.now, null=True, blank=True, db_index=True
    )
    sync_error = models.CharField(max_length=64, blank=True)
    sync_claim = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Booking {self.booking_id} change {self.pk}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "booking"], name="unique_operation_booking_change"
            ),
        ]


class BlockedDate(models.Model):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
    )
    date = models.DateField()
    reason = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "date"],
                name="unique_blocked_date_per_tenant",
            )
        ]

    def __str__(self):
        return f"Blocked {self.date}"


class EmergencyClosure(models.Model):
    """Immutable evidence of an owner-approved closure."""

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
    )
    actor = models.ForeignKey(
        "accounts.StaffUser",
        on_delete=models.PROTECT,
    )
    request_id = models.UUIDField()
    first_date = models.DateField()
    last_date = models.DateField()
    fingerprint = models.CharField(max_length=64)
    interval_start = models.DateTimeField(null=True, blank=True)
    interval_end = models.DateTimeField(null=True, blank=True)
    reopened_at = models.DateTimeField(null=True, blank=True)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "request_id"],
                name="unique_tenant_emergency_closure",
            ),
            models.CheckConstraint(
                condition=models.Q(last_date__gte=models.F("first_date")),
                name="emergency_closure_valid_period",
            ),
        ]

    def __str__(self):
        return f"Closure {self.first_date} - " f"{self.last_date}"

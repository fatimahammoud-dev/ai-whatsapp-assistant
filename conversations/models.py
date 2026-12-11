from django.db import models, router, transaction
from django.utils import timezone

from tenants.models import Tenant


class EndUser(models.Model):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
    )
    phone_number = models.CharField(max_length=16)
    display_name = models.CharField(max_length=255, blank=True)
    preferred_language = models.CharField(max_length=8, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "phone_number"],
                name="unique_enduser_tenant_phone",
            )
        ]

    def __str__(self):
        return self.display_name or self.phone_number


class Conversation(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        AWAITING_USER = "awaiting_user", "Awaiting User"
        ESCALATED = "escalated", "Escalated"
        CLOSED = "closed", "Closed"

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
    )
    end_user = models.ForeignKey(
        EndUser,
        on_delete=models.CASCADE,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    memory_summary = models.TextField(blank=True)
    memory_last_summarized_message_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
    )
    pending_intent_state = models.JSONField(default=dict)
    assigned_staff = models.ForeignKey(
        "accounts.StaffUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    started_at = models.DateTimeField(auto_now_add=True)
    last_message_at = models.DateTimeField(default=timezone.now, editable=False)

    def save(self, *args, **kwargs):
        # Full saves of stale model instances must not overwrite a newer message.
        # Explicit field updates continue to work as before.
        preserve = (
            not self._state.adding
            and not args
            and not kwargs.get("force_insert")
            and kwargs.get("update_fields") is None
        )
        if not preserve:
            return super().save(*args, **kwargs)
        old_value = self.last_message_at
        self.last_message_at = models.F("last_message_at")
        try:
            result = super().save(*args, **kwargs)
            self.refresh_from_db(fields=["last_message_at"], using=kwargs.get("using"))
            return result
        except Exception:
            self.last_message_at = old_value
            raise

    def __str__(self):
        return f"Conversation {self.pk} ({self.status})"


class Message(models.Model):
    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"

    class MessageType(models.TextChoices):
        TEXT = "text", "Text"
        AUDIO = "audio", "Audio"
        IMAGE = "image", "Image"
        SYSTEM = "system", "System"

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
    )
    direction = models.CharField(
        max_length=8,
        choices=Direction.choices,
    )
    message_type = models.CharField(
        max_length=10,
        choices=MessageType.choices,
    )
    content = models.TextField(blank=True)
    media_reference = models.CharField(max_length=255, blank=True)
    whatsapp_message_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True,
    )
    raw_payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(
                fields=["conversation", "created_at"],
                name="message_conv_created_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        creating = self._state.adding
        database = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=database):
            super().save(*args, **kwargs)
            if creating:
                Conversation.objects.using(database).filter(
                    pk=self.conversation_id,
                    last_message_at__lt=self.created_at,
                ).update(last_message_at=self.created_at)

    def __str__(self):
        stamp = f"{self.created_at:%Y-%m-%d %H:%M}"
        return f"{self.direction} {self.message_type} at {stamp}"


class HandoffRequest(models.Model):
    """Minimal audit of human-control requests; no sensitive transcript content."""

    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="handoff_requests"
    )
    reason = models.CharField(
        max_length=32,
        choices=[
            ("human_requested", "Human requested"),
            ("privacy_request", "Privacy request"),
            ("booking_dispute", "Booking dispute"),
        ],
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        "accounts.StaffUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resolved_handoffs",
    )
    resumed_at = models.DateTimeField(null=True, blank=True)
    resumed_by = models.ForeignKey(
        "accounts.StaffUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resumed_handoffs",
    )

    def __str__(self):
        return f"Handoff {self.pk} ({self.reason})"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation"],
                condition=models.Q(resumed_at__isnull=True),
                name="unique_open_handoff_per_conversation",
            )
        ]

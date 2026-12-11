# Create your models here.
from django.db import models
from django.utils import timezone

from core.fields import EncryptedBinaryField
from tenants.models import Tenant


class CalendarConnection(models.Model):
    tenant = models.OneToOneField(
        Tenant,
        on_delete=models.CASCADE,
    )
    provider = models.CharField(
        max_length=20,
        choices=Tenant.CalendarProvider.choices,
    )
    external_calendar_id = models.CharField(max_length=255)
    access_token = EncryptedBinaryField()
    refresh_token = EncryptedBinaryField()
    token_expires_at = models.DateTimeField()
    scopes = models.JSONField(default=list)
    connected_at = models.DateTimeField(auto_now_add=True)
    last_synced_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"{self.get_provider_display()} ({self.external_calendar_id})"


class InboundWork(models.Model):
    message = models.OneToOneField("conversations.Message", on_delete=models.PROTECT)
    status = models.CharField(max_length=16, default="pending", db_index=True)
    batch = models.UUIDField(null=True, db_index=True)
    lease = models.UUIDField(null=True)
    available_at = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=50, blank=True)

    def __str__(self):
        return f"Inbound {self.message_id} ({self.status})"


class OutboundDelivery(models.Model):
    conversation = models.ForeignKey(
        "conversations.Conversation", on_delete=models.PROTECT
    )
    logical_key = models.UUIDField(unique=True)
    content = models.TextField()
    status = models.CharField(max_length=16, default="pending", db_index=True)
    provider_id = models.CharField(max_length=255, null=True, unique=True)
    delivery_status = models.CharField(max_length=20, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=50, blank=True)

    def __str__(self):
        return f"Delivery {self.pk} ({self.status})"

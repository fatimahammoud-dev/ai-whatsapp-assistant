# Create your models here.
from django.db import models

from core.fields import EncryptedBinaryField


class Tenant(models.Model):
    class Vertical(models.TextChoices):
        DOCTOR = "doctor", "Doctor"
        LAWYER = "lawyer", "Lawyer"
        DENTAL = "dental", "Dental Clinic"
        BEAUTY = "beauty", "Beauty Center"
        LASER = "laser", "Laser Center"
        SALON = "salon", "Salon"
        OTHER = "other", "Other"

    class CalendarProvider(models.TextChoices):
        INTERNAL = "internal", "Internal"
        GOOGLE = "google", "Google"
        OUTLOOK = "outlook", "Outlook"

    class SubscriptionTier(models.TextChoices):
        TRIAL = "trial", "Trial"
        BASIC = "basic", "Basic"
        PRO = "pro", "Pro"

    business_name = models.CharField(max_length=255)
    vertical = models.CharField(max_length=20, choices=Vertical.choices)
    timezone = models.CharField(max_length=100, default="Asia/Beirut")

    waba_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    phone_number_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        unique=True,
    )
    whatsapp_access_token = EncryptedBinaryField(null=True, blank=True)
    whatsapp_connected_at = models.DateTimeField(null=True, blank=True)

    calendar_provider = models.CharField(
        max_length=20,
        choices=CalendarProvider.choices,
        default=CalendarProvider.INTERNAL,
    )

    public_phone = models.CharField(max_length=32, blank=True)
    public_email = models.EmailField(blank=True)
    public_address = models.TextField(blank=True)
    parking_information = models.TextField(blank=True)
    business_description = models.TextField(blank=True)

    allow_same_day_booking = models.BooleanField(default=True)
    minimum_booking_notice_minutes = models.PositiveIntegerField(default=0)
    maximum_booking_horizon_days = models.PositiveIntegerField(default=0)

    working_hours = models.JSONField(default=dict)
    default_slot_duration_minutes = models.PositiveIntegerField(default=30)
    booking_buffer_minutes = models.PositiveIntegerField(default=0)

    allow_customer_cancellation = models.BooleanField(default=True)
    allow_customer_rescheduling = models.BooleanField(default=True)
    cancellation_notice_minutes = models.PositiveIntegerField(default=0)
    rescheduling_notice_minutes = models.PositiveIntegerField(default=0)

    subscription_tier = models.CharField(
        max_length=20,
        choices=SubscriptionTier.choices,
        default=SubscriptionTier.TRIAL,
    )
    monthly_conversation_quota = models.PositiveIntegerField(default=100)

    memory_enabled = models.BooleanField(default=True)
    memory_max_messages = models.PositiveSmallIntegerField(default=20)
    memory_summary_max_chars = models.PositiveIntegerField(default=1500)

    system_prompt_overrides = models.JSONField(default=dict)
    language_defaults = models.JSONField(default=list)

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.business_name

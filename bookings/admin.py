from django.contrib import admin

from bookings.configuration_forms import (
    SafeBlockedDateForm,
    SafeServiceForm,
)
from bookings.models import BlockedDate, Booking, EmergencyClosure, Service
from tenants.admin_lock import TenantConfigurationLockMixin


@admin.register(Service)
class ServiceAdmin(
    TenantConfigurationLockMixin,
    admin.ModelAdmin,
):
    form = SafeServiceForm

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = (
        "name",
        "tenant",
        "duration_minutes",
        "price",
        "currency",
        "is_active",
    )
    list_filter = (
        "is_active",
        "tenant",
    )
    search_fields = (
        "name",
        "tenant__business_name",
    )


@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = (
        "id",
        "tenant",
        "end_user",
        "service",
        "scheduled_start",
        "scheduled_end",
        "status",
    )
    list_filter = (
        "status",
        "tenant",
        "service",
    )
    search_fields = (
        "end_user__phone_number",
        "external_event_id",
        "service__name",
    )


@admin.register(BlockedDate)
class BlockedDateAdmin(
    TenantConfigurationLockMixin,
    admin.ModelAdmin,
):
    form = SafeBlockedDateForm
    list_display = (
        "tenant",
        "date",
        "reason",
    )
    list_filter = ("tenant",)
    search_fields = (
        "reason",
        "tenant__business_name",
    )


@admin.register(EmergencyClosure)
class EmergencyClosureAdmin(admin.ModelAdmin):
    list_display = (
        "tenant",
        "actor",
        "first_date",
        "last_date",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

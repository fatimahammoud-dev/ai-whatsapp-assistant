# Register your models here.
from django.contrib import admin

from tenants.admin_lock import TenantConfigurationLockMixin
from tenants.configuration_forms import TenantConfigurationForm
from tenants.models import Tenant


@admin.register(Tenant)
class TenantAdmin(
    TenantConfigurationLockMixin,
    admin.ModelAdmin,
):
    configuration_is_tenant = True
    form = TenantConfigurationForm

    list_display = (
        "business_name",
        "vertical",
        "calendar_provider",
        "subscription_tier",
        "memory_enabled",
        "is_active",
        "created_at",
    )
    list_filter = (
        "vertical",
        "calendar_provider",
        "subscription_tier",
        "is_active",
    )
    search_fields = (
        "business_name",
        "waba_id",
        "phone_number_id",
    )

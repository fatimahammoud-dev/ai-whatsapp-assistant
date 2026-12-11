from zoneinfo import ZoneInfo

from django import template
from django.utils import timezone

register = template.Library()


@register.filter
def tenant_time(value, tenant):
    if value is None:
        return value
    return timezone.localtime(value, ZoneInfo(tenant.timezone))

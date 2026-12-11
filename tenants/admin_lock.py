"""Serialize configuration writes with booking confirmation."""

from django.contrib.admin.utils import unquote
from django.db import transaction

from tenants.models import Tenant


class TenantConfigurationLockMixin:
    configuration_is_tenant = False

    @transaction.atomic
    def changeform_view(
        self,
        request,
        object_id=None,
        form_url="",
        extra_context=None,
    ):
        if request.method == "POST":
            ids = set()

            if object_id:
                obj = self.get_object(request, unquote(object_id))

                if obj is not None and self.has_change_permission(request, obj):
                    tenant_id = (
                        obj.pk if self.configuration_is_tenant else obj.tenant_id
                    )
                    ids.add(tenant_id)

            if not self.configuration_is_tenant:
                raw = request.POST.get("tenant", "")

                if raw.isdigit():
                    ids.add(int(raw))

            list(Tenant.objects.select_for_update().filter(pk__in=ids).order_by("pk"))

        return super().changeform_view(request, object_id, form_url, extra_context)

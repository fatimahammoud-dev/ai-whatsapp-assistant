from datetime import datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace

import pytest
from django.template import Context, Template
from django.utils import timezone


@pytest.mark.parametrize(
    "tenant_zone, month, expected",
    [
        ("Asia/Beirut", 11, "09:30"),
        ("Asia/Beirut", 7, "10:30"),
        ("UTC", 11, "07:30"),
        ("Europe/Paris", 11, "08:30"),
        ("America/New_York", 11, "02:30"),
    ],
)
def test_tenant_time_rendering(tenant_zone, month, expected):
    value = datetime(2026, month, 30, 7, 30, tzinfo=dt_timezone.utc)
    tenant = SimpleNamespace(timezone=tenant_zone)

    template = Template(
        "{% load tenant_time tz %}"
        "{% localtime off %}"
        '{{ value|tenant_time:tenant|date:"H:i" }}'
        "{% endlocaltime %}"
    )

    with timezone.override("UTC"):
        result = template.render(Context({"value": value, "tenant": tenant}))

    assert result == expected

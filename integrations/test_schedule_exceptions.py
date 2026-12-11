import pytest

from integrations.test_business_configuration import business as business
from integrations.test_business_configuration import (
    day_range,
    slots,
)
from tenants.configuration_forms import TenantConfigurationForm

pytestmark = pytest.mark.django_db


def set_exception(tenant, offset, intervals):
    hours = dict(tenant.working_hours)
    exceptions = dict(hours.get("exceptions", {}))
    exceptions[day_range(offset).start.date().isoformat()] = intervals
    hours["exceptions"] = exceptions
    tenant.working_hours = hours
    tenant.save()


def test_partial_day_closure(business):
    tenant, service = business
    set_exception(tenant, 2, [["09:00", "12:00"]])

    result = slots(tenant, service, 2)

    assert len(result) == 6
    assert result[-1].end.hour == 12


def test_exceptional_opening(business):
    tenant, service = business
    set_exception(tenant, 2, [["18:00", "20:00"]])

    result = slots(tenant, service, 2)

    assert len(result) == 4
    assert result[0].start.hour == 18
    assert result[-1].end.hour == 20


def test_multiple_day_closure(business):
    tenant, service = business

    for offset in (2, 3, 4):
        set_exception(tenant, offset, [])

    for offset in (2, 3, 4):
        assert slots(tenant, service, offset) == []

    assert slots(tenant, service, 5)


def test_invalid_exception_date():
    from django.core.exceptions import ValidationError

    form = TenantConfigurationForm()
    form.cleaned_data = {"working_hours": {"exceptions": {"invalid-date": []}}}

    with pytest.raises(ValidationError):
        form.clean_working_hours()


def test_valid_exception_configuration():
    form = TenantConfigurationForm()
    hours = {
        "mon": [["09:00", "17:00"]],
        "exceptions": {
            "2027-01-01": [],
            "2027-01-02": [["10:00", "12:00"]],
        },
    }

    form.cleaned_data = {"working_hours": hours}

    assert form.clean_working_hours() == hours

from decimal import Decimal

import pytest

from tenants.configuration_forms import (
    ServiceConfigurationForm,
    TenantConfigurationForm,
)


def test_invalid_timezone():
    form = TenantConfigurationForm()
    form.cleaned_data = {"timezone": "Invalid/Timezone"}

    with pytest.raises(Exception, match="valid IANA timezone"):
        form.clean_timezone()


def test_overlapping_working_hours():
    form = TenantConfigurationForm()
    form.cleaned_data = {
        "working_hours": {
            "mon": [
                ["09:00", "13:00"],
                ["12:00", "17:00"],
            ]
        }
    }

    with pytest.raises(Exception, match="non-overlapping"):
        form.clean_working_hours()


def test_duplicate_weekday():
    form = TenantConfigurationForm()
    form.cleaned_data = {
        "working_hours": {
            "mon": ["09:00", "17:00"],
            "monday": ["09:00", "17:00"],
        }
    }

    with pytest.raises(Exception, match="non-overlapping"):
        form.clean_working_hours()


def test_valid_multiple_shifts():
    form = TenantConfigurationForm()
    hours = {
        "mon": [
            ["09:00", "12:00"],
            ["14:00", "17:00"],
        ]
    }
    form.cleaned_data = {"working_hours": hours}

    assert form.clean_working_hours() == hours


def test_zero_service_duration():
    form = ServiceConfigurationForm()
    form.cleaned_data = {"duration_minutes": 0}

    with pytest.raises(Exception, match="positive"):
        form.clean_duration_minutes()


def test_currency_normalization():
    form = ServiceConfigurationForm()
    form.cleaned_data = {"currency": " usd "}

    assert form.clean_currency() == "USD"


@pytest.mark.django_db
def test_negative_service_price():
    form = ServiceConfigurationForm(
        data={
            "name": "Consultation",
            "duration_minutes": 30,
            "price": Decimal("-10.00"),
            "currency": "USD",
        }
    )

    assert not form.is_valid()
    assert "price" in form.errors


@pytest.mark.django_db
def test_price_requires_currency():
    form = ServiceConfigurationForm(
        data={
            "name": "Consultation",
            "duration_minutes": 30,
            "price": Decimal("25.00"),
            "currency": "",
        }
    )

    assert not form.is_valid()
    assert "currency" in form.errors

"""Navigation contract; no business mutations or external provider calls."""

import pytest
from django.urls import reverse

from accounts.test_phase_g import workspace  # noqa: F401

pytestmark = pytest.mark.django_db


def test_owner_dashboard_unifies_navigation(workspace):  # noqa: F811
    client = workspace["client"]
    response = client.get(reverse("dashboard"))
    assert response.status_code == 200
    assert response.context["section"] == "overview"
    for name in (
        "dashboard",
        "phase-g-inbox",
        "phase-g-bookings",
        "phase-g-calendar",
        "phase-g-customers",
        "phase-g-integrations",
        "phase-g-settings-index",
    ):
        assert f'href="{reverse(name)}"'.encode() in response.content
    assert b'aria-label="Workspace sections"' not in response.content
    assert b">Staff portal<" not in response.content


def test_owner_settings_links_and_staff_scope(workspace):  # noqa: F811
    c = workspace["client"]
    response = c.get(reverse("phase-g-settings-index"))
    assert response.status_code == 200
    for name in (
        "phase-g-services",
        "phase-g-schedule",
        "phase-g-closures",
        "phase-g-staff",
        "phase-g-password",
    ):
        assert f'href="{reverse(name)}"'.encode() in response.content
    c.force_login(workspace["staff"])
    response = c.get(reverse("phase-g-settings-index"))
    assert response.status_code == 200
    assert f'href="{reverse("phase-g-password")}"'.encode() in response.content
    for name in ("phase-g-schedule", "phase-g-closures", "phase-g-staff"):
        assert f'href="{reverse(name)}"'.encode() not in response.content
        assert c.get(reverse(name)).status_code == 403


def test_calendar_selected_day(workspace):  # noqa: F811
    from zoneinfo import ZoneInfo

    b = workspace["b"]
    date = b.scheduled_start.astimezone(ZoneInfo(workspace["tenant"].timezone)).date()
    response = workspace["client"].get(
        reverse("phase-g-calendar"),
        {"month": date.strftime("%Y-%m"), "day": date.isoformat()},
    )
    assert response.status_code == 200
    assert response.context["selected_day"] == date
    assert b in response.context["selected_rows"]
    assert workspace["ob"] not in response.context["selected_rows"]

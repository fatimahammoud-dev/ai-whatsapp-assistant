"""Phase H: extra isolated security checks and a bounded workspace query budget."""

from datetime import timedelta
from time import perf_counter

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.test_phase_g import workspace  # noqa: F401 (pytest fixture)
from bookings.models import Booking
from conversations.models import Conversation, EndUser

pytestmark = pytest.mark.django_db


def test_release_gate_inactive_tenant_and_read_only_routes(workspace):  # noqa: F811
    client = workspace["client"]
    tenant = workspace["tenant"]
    staff = workspace["staff"]
    url = reverse("phase-g-staff-state", args=[staff.pk])
    assert client.get(url, {"approve": "yes", "active": "no"}).status_code == 405
    staff.refresh_from_db()
    assert staff.is_active
    tenant.is_active = False
    tenant.save(update_fields=["is_active"])
    assert client.get(reverse("phase-g-home")).status_code in (302, 403)
    assert client.post(url, {"approve": "yes", "active": "no"}).status_code in (
        302,
        403,
    )
    staff.refresh_from_db()
    assert staff.is_active


def test_release_gate_database_booking_constraints(workspace):  # noqa: F811
    assert connection.vendor == "postgresql"
    with connection.cursor() as cursor:
        cursor.execute(
            """SELECT conname, contype FROM pg_constraint
                          WHERE conrelid = %s::regclass""",
            [Booking._meta.db_table],
        )
        constraints = dict(cursor.fetchall())
    assert constraints.get("exclude_overlapping_confirmed_bookings") == "x"
    assert constraints.get("booking_end_after_start") == "c"


def test_release_gate_workspace_query_growth(workspace):  # noqa: F811
    client = workspace["client"]
    tenant = workspace["tenant"]
    service = workspace["service"]
    start = workspace["b"].scheduled_start
    urls = [reverse("phase-g-bookings"), reverse("phase-g-inbox")]

    def measure(url):
        before = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
            assert response.status_code == 200
            assert b"Foreign secret" not in response.content
        return len(queries), round((perf_counter() - before) * 1000, 1)

    for url in urls:
        client.get(url)
    small = [measure(url) for url in urls]
    for i in range(20):
        customer = EndUser.objects.create(
            tenant=tenant, phone_number=f"961799{i:05d}", display_name=f"Benchmark {i}"
        )
        Conversation.objects.create(tenant=tenant, end_user=customer)
        slot = start + timedelta(hours=2 * (i + 1))
        Booking.objects.create(
            tenant=tenant,
            end_user=customer,
            service=service,
            scheduled_start=slot,
            scheduled_end=slot + timedelta(minutes=30),
        )
    large = [measure(url) for url in urls]
    for label, before, after in zip(("bookings", "inbox"), small, large):
        print(
            f"PHASE_H_METRIC {label}: 1 row={before[0]} queries/{before[1]} ms; 21 rows={after[0]} queries/{after[1]} ms"  # noqa: E501
        )
        # Engineering guard against per-row N+1 growth, not a production latency SLA.
        assert after[0] <= before[0] + 3
        assert after[0] <= 40

"""Google Calendar provider."""

import hashlib
from datetime import datetime
from urllib.error import HTTPError
from urllib.parse import quote

from django.conf import settings

from integrations.calendar.base import (
    CalendarProvider,
    CalendarProviderError,
    TimeSlot,
    token_text,
)
from integrations.calendar.http import request_json

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_FREE_BUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
GOOGLE_CALENDAR_BASE_URL = "https://www.googleapis.com/calendar/v3/calendars"


class GoogleCalendarProvider(CalendarProvider):
    """Google Calendar API v3 implementation."""

    def refresh_access_token(self, connection) -> None:
        if (
            not settings.GOOGLE_CALENDAR_CLIENT_ID
            or not settings.GOOGLE_CALENDAR_CLIENT_SECRET
        ):
            raise CalendarProviderError(
                "Google Calendar OAuth client credentials are not configured."
            )

        payload = request_json(
            GOOGLE_TOKEN_URL,
            method="POST",
            form={
                "client_id": settings.GOOGLE_CALENDAR_CLIENT_ID,
                "client_secret": settings.GOOGLE_CALENDAR_CLIENT_SECRET,
                "refresh_token": token_text(connection.refresh_token),
                "grant_type": "refresh_token",
            },
        )

        self.store_refreshed_tokens(connection, payload)

    def get_busy_intervals(self, connection, date_range) -> list[TimeSlot]:
        token = self.access_token(connection)

        payload = request_json(
            GOOGLE_FREE_BUSY_URL,
            method="POST",
            access_token=token,
            payload={
                "timeMin": date_range.start.isoformat(),
                "timeMax": date_range.end.isoformat(),
                "timeZone": connection.tenant.timezone,
                "items": [{"id": connection.external_calendar_id}],
            },
        )

        calendars = payload.get("calendars") if isinstance(payload, dict) else None

        if not isinstance(calendars, dict):
            raise CalendarProviderError("Invalid Google Calendar free/busy response.")

        calendar_data = calendars.get(
            connection.external_calendar_id,
        )

        if (
            not isinstance(calendar_data, dict)
            or calendar_data.get("errors")
            or not isinstance(calendar_data.get("busy"), list)
        ):
            raise CalendarProviderError(
                "Google Calendar free/busy lookup failed for the calendar."
            )

        intervals = []

        for interval in calendar_data["busy"]:
            try:
                start = datetime.fromisoformat(interval["start"].replace("Z", "+00:00"))
                end = datetime.fromisoformat(interval["end"].replace("Z", "+00:00"))

                if start.utcoffset() is None or end.utcoffset() is None or end <= start:
                    raise ValueError("Invalid busy interval.")

                intervals.append(TimeSlot(start=start, end=end))

            except (KeyError, TypeError, ValueError, AttributeError):
                raise CalendarProviderError(
                    "Invalid Google Calendar busy interval."
                ) from None

        return intervals

    def create_event(
        self, connection, slot, summary, *, idempotency_key=None, retry_safe=True
    ) -> str:
        token = self.access_token(connection)
        calendar_id = quote(connection.external_calendar_id, safe="")

        event_payload = {
            "summary": summary,
            "start": {"dateTime": slot.start.isoformat()},
            "end": {"dateTime": slot.end.isoformat()},
        }

        if idempotency_key is not None:
            event_payload["id"] = hashlib.sha256(
                str(idempotency_key).encode("utf-8")
            ).hexdigest()[:32]

        events_url = f"{GOOGLE_CALENDAR_BASE_URL}/{calendar_id}/events"

        try:
            if idempotency_key is None:
                payload = request_json(
                    events_url,
                    method="POST",
                    access_token=token,
                    payload=event_payload,
                )
            else:
                payload = request_json(
                    events_url,
                    method="POST",
                    access_token=token,
                    payload=event_payload,
                    retry_safe=retry_safe,
                )
        except CalendarProviderError as exc:
            cause = exc.__cause__
            if (
                idempotency_key is None
                or not retry_safe
                or not isinstance(cause, HTTPError)
                or cause.code != 409
            ):
                raise

            expected_id = event_payload["id"]
            existing = request_json(
                f"{events_url}/{quote(expected_id, safe='')}",
                access_token=token,
            )

            if (
                existing.get("id") != expected_id
                or existing.get("summary") != event_payload["summary"]
                or existing.get("start", {}).get("dateTime")
                != event_payload["start"]["dateTime"]
                or existing.get("end", {}).get("dateTime")
                != event_payload["end"]["dateTime"]
            ):
                raise CalendarProviderError(
                    "Conflicting Google event did not match the booking."
                ) from exc

            return expected_id

        event_id = payload.get("id")
        if not event_id:
            raise CalendarProviderError(
                "Google Calendar create-event response did not include an ID."
            )

        return event_id

    def _existing_event_url(self, connection, event_id):
        if not isinstance(event_id, str) or not event_id.strip():
            raise CalendarProviderError("External event ID is required.")
        calendar_id = quote(connection.external_calendar_id, safe="")
        return f"{GOOGLE_CALENDAR_BASE_URL}/{calendar_id}/events/{quote(event_id, safe='')}"  # noqa: E501

    def get_event(self, connection, event_id):
        url = self._existing_event_url(connection, event_id)
        result = self._event_request(connection, request_json, url)
        if not isinstance(result, dict) or result.get("id") != event_id:
            raise CalendarProviderError("External event lookup identity mismatch.")
        return result

    def update_event(self, connection, event_id, slot, summary):
        if (
            slot.start.utcoffset() is None
            or slot.end.utcoffset() is None
            or slot.end <= slot.start
        ):
            raise CalendarProviderError("Invalid external event interval.")
        url = self._existing_event_url(connection, event_id)
        payload = {
            "summary": summary,
            "start": {"dateTime": slot.start.isoformat()},
            "end": {"dateTime": slot.end.isoformat()},
        }
        result = self._event_request(
            connection, request_json, url, method="PATCH", payload=payload
        )
        if not isinstance(result, dict) or result.get("id") != event_id:
            raise CalendarProviderError("External event update identity mismatch.")
        return event_id

    def delete_event(self, connection, event_id):
        url = self._existing_event_url(connection, event_id)
        self._event_request(connection, request_json, url, method="DELETE")
        # A 404 is not swallowed: the sync layer must distinguish a missing
        # event from inaccessible/deleted calendar and verify the desired state.

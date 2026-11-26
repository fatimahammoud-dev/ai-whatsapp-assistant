"""Google Calendar provider."""

from datetime import datetime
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

    def create_event(self, connection, slot, summary) -> str:
        token = self.access_token(connection)
        calendar_id = quote(connection.external_calendar_id, safe="")

        payload = request_json(
            f"{GOOGLE_CALENDAR_BASE_URL}/{calendar_id}/events",
            method="POST",
            access_token=token,
            payload={
                "summary": summary,
                "start": {"dateTime": slot.start.isoformat()},
                "end": {"dateTime": slot.end.isoformat()},
            },
        )

        event_id = payload.get("id")
        if not event_id:
            raise CalendarProviderError(
                "Google Calendar create-event response did not include an ID."
            )

        return event_id

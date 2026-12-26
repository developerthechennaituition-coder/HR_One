"""Calendar sync (Phase 5): put interviews on Google Workspace or Microsoft 365 calendars.

Off unless configured in backend/.env:

    RECRUITMENT_CALENDAR_PROVIDER=google | microsoft
    RECRUITMENT_CALENDAR_ORGANIZER=hr-interviews@yourcompany.com   # mailbox that owns the events
    RECRUITMENT_CALENDAR_AUTO_MEETING_LINK=true                    # create Meet / Teams links (default true)

    # Google Workspace: a service account with domain-wide delegation for the
    # https://www.googleapis.com/auth/calendar.events scope
    GOOGLE_SERVICE_ACCOUNT_FILE=C:/secure/hrms-calendar.json

    # Microsoft 365: an Entra app registration with the Calendars.ReadWrite
    # application permission (admin consent), ideally limited to the organizer
    # mailbox with an application access policy
    MS_TENANT_ID=...   MS_CLIENT_ID=...   MS_CLIENT_SECRET=...

One event per interview lives on the organizer's calendar with the panelists as
attendees; the provider sends them the invitations. The candidate keeps getting
the HRMS email invite. Any failure is recorded on the interview and the HRMS
falls back to its own email invites, so scheduling never fails because of it.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)
HTTP_TIMEOUT = 15
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.events"
GRAPH = "https://graph.microsoft.com/v1.0"


class CalendarSyncError(Exception):
    """A provider call failed; the message is safe to show to HR."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def provider_name() -> str:
    return os.getenv("RECRUITMENT_CALENDAR_PROVIDER", "").strip().casefold()


def organizer() -> str:
    return os.getenv("RECRUITMENT_CALENDAR_ORGANIZER", "").strip()


def missing_settings() -> list[str]:
    name = provider_name()
    if name not in {"google", "microsoft"}:
        return ["RECRUITMENT_CALENDAR_PROVIDER (google or microsoft)"]
    missing = [] if organizer() else ["RECRUITMENT_CALENDAR_ORGANIZER"]
    if name == "google":
        path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
        if not path or not os.path.isfile(path):
            missing.append("GOOGLE_SERVICE_ACCOUNT_FILE (path to the service-account JSON key)")
    else:
        missing += [key for key in ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET") if not os.getenv(key, "").strip()]
    return missing


def sync_enabled() -> bool:
    return not missing_settings()


def auto_meeting_link() -> bool:
    return sync_enabled() and os.getenv("RECRUITMENT_CALENDAR_AUTO_MEETING_LINK", "true").strip().casefold() not in {"false", "0", "off", "no"}


def status() -> dict:
    name = provider_name()
    return {
        "enabled": sync_enabled(),
        "provider": name if name in {"google", "microsoft"} else None,
        "provider_label": {"google": "Google Calendar", "microsoft": "Microsoft 365"}.get(name),
        "organizer": organizer() or None,
        "auto_meeting_link": auto_meeting_link(),
        "missing": missing_settings() if name else [],
    }


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------
def _request(method: str, url: str, *, token: str | None = None, body: Any = None, form: dict | None = None) -> dict:
    headers = {"Accept": "application/json"}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            payload = json.loads(error.read() or b"{}")
            inner = payload.get("error")
            # Google/Graph APIs: {"error": {"message": ...}}; OAuth endpoints: {"error": ..., "error_description": ...}
            detail = payload.get("error_description") or (inner.get("message") if isinstance(inner, dict) else inner) or ""
        except Exception:  # noqa: BLE001
            pass
        raise CalendarSyncError(f"Calendar service returned HTTP {error.code}{f': {detail}' if detail else ''}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CalendarSyncError("Could not reach the calendar service.") from error


_token_lock = threading.Lock()
_token_cache: dict[str, tuple[str, float]] = {}


def _cached_token(key: str, fetch) -> str:
    with _token_lock:
        token, expires = _token_cache.get(key, ("", 0.0))
        if token and expires - 60 > time.time():
            return token
    token, lifetime = fetch()
    with _token_lock:
        _token_cache[key] = (token, time.time() + lifetime)
    return token


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _google_token() -> str:
    def fetch():
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        with open(os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip(), encoding="utf-8") as handle:
            key = json.load(handle)
        now = int(time.time())
        claims = {"iss": key["client_email"], "sub": organizer(), "scope": GOOGLE_SCOPE,
                  "aud": key.get("token_uri", "https://oauth2.googleapis.com/token"), "iat": now, "exp": now + 3600}
        signing_input = f"{_b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())}.{_b64url(json.dumps(claims).encode())}"
        private_key = serialization.load_pem_private_key(key["private_key"].encode(), password=None)
        signature = private_key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        result = _request("POST", claims["aud"], form={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": f"{signing_input}.{_b64url(signature)}",
        })
        return result["access_token"], float(result.get("expires_in", 3600))

    return _cached_token("google", fetch)


def _microsoft_token() -> str:
    def fetch():
        tenant = urllib.parse.quote(os.getenv("MS_TENANT_ID", "").strip())
        result = _request("POST", f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", form={
            "grant_type": "client_credentials", "client_id": os.getenv("MS_CLIENT_ID", "").strip(),
            "client_secret": os.getenv("MS_CLIENT_SECRET", "").strip(), "scope": "https://graph.microsoft.com/.default",
        })
        return result["access_token"], float(result.get("expires_in", 3600))

    return _cached_token("microsoft", fetch)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _google_calendar_url(path: str = "", **params) -> str:
    base = f"https://www.googleapis.com/calendar/v3/calendars/{urllib.parse.quote(organizer())}/events{path}"
    return f"{base}?{urllib.parse.urlencode(params)}" if params else base


def _google_body(event: dict, *, create_meeting: bool) -> dict:
    body = {
        "summary": event["title"], "description": event["description"], "location": event.get("location") or "",
        "start": {"dateTime": _iso(event["start"]) + "Z"}, "end": {"dateTime": _iso(event["end"]) + "Z"},
        "attendees": [{"email": email} for email in event["attendees"]],
        "guestsCanSeeOtherGuests": True, "reminders": {"useDefault": True},
    }
    if create_meeting:
        body["conferenceData"] = {"createRequest": {"requestId": str(uuid.uuid4()), "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
    return body


def _graph_body(event: dict, *, create_meeting: bool) -> dict:
    body = {
        "subject": event["title"], "body": {"contentType": "text", "content": event["description"]},
        "start": {"dateTime": _iso(event["start"]), "timeZone": "UTC"}, "end": {"dateTime": _iso(event["end"]), "timeZone": "UTC"},
        "location": {"displayName": event.get("location") or ""},
        "attendees": [{"emailAddress": {"address": email}, "type": "required"} for email in event["attendees"]],
    }
    if create_meeting:
        body.update({"isOnlineMeeting": True, "onlineMeetingProvider": "teamsForBusiness"})
    return body


def upsert_event(event: dict, existing_id: str | None, *, create_meeting: bool) -> dict:
    """Create or update the organizer's event. Returns {"event_id", "join_url"}."""
    if provider_name() == "google":
        token = _google_token()
        params = {"sendUpdates": "all", "conferenceDataVersion": 1}
        body = _google_body(event, create_meeting=create_meeting)
        result = (_request("PATCH", _google_calendar_url(f"/{urllib.parse.quote(existing_id)}", **params), token=token, body=body)
                  if existing_id else _request("POST", _google_calendar_url(**params), token=token, body=body))
        join = result.get("hangoutLink") or next((point.get("uri") for point in (result.get("conferenceData") or {}).get("entryPoints", [])
                                                  if point.get("entryPointType") == "video"), None)
        return {"event_id": result["id"], "join_url": join}
    token = _microsoft_token()
    base = f"{GRAPH}/users/{urllib.parse.quote(organizer())}/events"
    body = _graph_body(event, create_meeting=create_meeting)
    result = (_request("PATCH", f"{base}/{urllib.parse.quote(existing_id)}", token=token, body=body)
              if existing_id else _request("POST", base, token=token, body=body))
    return {"event_id": result["id"], "join_url": ((result.get("onlineMeeting") or {}).get("joinUrl"))}


def cancel_event(event_id: str, reason: str) -> None:
    if provider_name() == "google":
        _request("DELETE", _google_calendar_url(f"/{urllib.parse.quote(event_id)}", sendUpdates="all"), token=_google_token())
        return
    _request("POST", f"{GRAPH}/users/{urllib.parse.quote(organizer())}/events/{urllib.parse.quote(event_id)}/cancel",
             token=_microsoft_token(), body={"comment": reason[:250]})


def test_connection() -> dict:
    """Fetch a token and read the organizer calendar, without changing anything."""
    if not sync_enabled():
        raise CalendarSyncError("Calendar sync is not configured: missing " + ", ".join(missing_settings()))
    if provider_name() == "google":
        # The calendar.events scope can list events (not read calendar settings).
        _request("GET", _google_calendar_url(maxResults=1), token=_google_token())
    else:
        _request("GET", f"{GRAPH}/users/{urllib.parse.quote(organizer())}/calendar", token=_microsoft_token())
    return {"ok": True, "provider": provider_name(), "organizer": organizer()}

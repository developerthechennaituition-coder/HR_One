"""Wake a silent WFH phone with a Firebase push message.

Android phone makers' battery managers sometimes close HR One during a WFH
shift, so GPS readings stop arriving. When a checked-in session has had no
contact from its phone for WFH_WAKE_AFTER_SECONDS, the server sends a
high-priority Firebase *data* message to that phone. The app's
WfhWakeMessagingService then restarts the location service, takes a fix and
uploads it. Android allows a high-priority push to start a foreground
service even from the background, which a normal app cannot do.

Switched off until configured: set FIREBASE_SERVICE_ACCOUNT_FILE to the
service-account JSON of the Firebase project whose google-services.json is
built into the Android app. Without it nothing is sent and the endpoint only
stores tokens. The push carries no personal data: only a type and session id.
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
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field

from app.db.mongodb import db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/attendance", tags=["WFH GPS wake push"])
wfh_tracking = db["wfh_gps_tracking_sessions"]

WAKE_AFTER_SECONDS = 300          # silent this long before the first push
WAKE_REPEAT_SECONDS = 600         # then at most one push per 10 minutes
WAKE_MAX_PER_SESSION = 12         # and never more than this per session
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


class PushTokenPayload(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    device_id: str = Field(min_length=1, max_length=128)
    push_token: str = Field(min_length=20, max_length=4096)


@router.post("/wfh/tracking/push-token")
def register_wfh_push_token(payload: PushTokenPayload, authorization: str | None = Header(default=None)):
    """Store the phone's Firebase token on the WFH session it is tracking."""
    from app.attendance import _require_wfh_employee

    user = _require_wfh_employee(authorization)
    result = wfh_tracking.update_one(
        {"user_id": str(user["_id"]), "session_id": payload.session_id,
         "device_id": payload.device_id, "tracking_status": {"$ne": "stopped"}},
        {"$set": {"push_token": payload.push_token, "push_token_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No active WFH tracking session for this device.")
    return {"registered": True, "wake_push_enabled": push_configured()}


# --- Firebase Cloud Messaging (HTTP v1) -----------------------------------

_token_lock = threading.Lock()
_cached_token: dict[str, Any] = {}
_warned = {"config": False}


def _service_account() -> dict[str, Any] | None:
    path = os.getenv("FIREBASE_SERVICE_ACCOUNT_FILE", "").strip()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            account = json.load(handle)
    except (OSError, ValueError):
        if not _warned["config"]:
            _warned["config"] = True
            logger.warning("FIREBASE_SERVICE_ACCOUNT_FILE cannot be read; WFH wake pushes are off.")
        return None
    if not all(account.get(key) for key in ("project_id", "client_email", "private_key")):
        if not _warned["config"]:
            _warned["config"] = True
            logger.warning("FIREBASE_SERVICE_ACCOUNT_FILE is not a service-account key; WFH wake pushes are off.")
        return None
    return account


def push_configured() -> bool:
    return _service_account() is not None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _access_token(account: dict[str, Any]) -> str:
    """OAuth2 access token for FCM from the service account (signed JWT grant)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    with _token_lock:
        if _cached_token.get("token") and _cached_token.get("expires", 0) > time.time() + 60:
            return _cached_token["token"]
        now = int(time.time())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64url(json.dumps({
            "iss": account["client_email"], "scope": FCM_SCOPE,
            "aud": account.get("token_uri") or "https://oauth2.googleapis.com/token",
            "iat": now, "exp": now + 3600,
        }).encode())
        key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
        signature = key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        assertion = f"{header}.{claims}.{_b64url(signature)}"
        body = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion,
        }).encode()
        request = urllib.request.Request(account.get("token_uri") or "https://oauth2.googleapis.com/token", data=body, method="POST")
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode())
        _cached_token.update({"token": data["access_token"], "expires": now + int(data.get("expires_in", 3600))})
        return _cached_token["token"]


def send_wake_push(push_token: str, session_id: str) -> str:
    """Send one wake message. Returns "sent", "invalid_token" or "failed"."""
    account = _service_account()
    if not account:
        return "failed"
    message = {"message": {
        "token": push_token,
        "data": {"type": "wfh_gps_wake", "session_id": session_id},
        "android": {"priority": "high", "ttl": "300s"},
    }}
    try:
        request = urllib.request.Request(
            f"https://fcm.googleapis.com/v1/projects/{account['project_id']}/messages:send",
            data=json.dumps(message).encode(), method="POST",
            headers={"Authorization": f"Bearer {_access_token(account)}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=15):
            return "sent"
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        if error.code == 404 or "UNREGISTERED" in detail or "INVALID_ARGUMENT" in detail:
            return "invalid_token"
        logger.warning("WFH wake push failed status=%s detail=%s", error.code, detail)
        return "failed"
    except Exception as error:  # network, token exchange
        logger.warning("WFH wake push failed: %s", error)
        return "failed"


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def due_for_wake(tracking: dict[str, Any], now: datetime) -> bool:
    """True when this session's phone has been silent long enough to wake it."""
    if tracking.get("tracking_status") == "stopped" or not tracking.get("push_token"):
        return False
    if int(tracking.get("wake_push_count") or 0) >= WAKE_MAX_PER_SESSION:
        return False
    contacts = [_aware(tracking.get(key)) for key in ("last_heartbeat_at", "last_update_at", "started_at")]
    last_contact = max((value for value in contacts if value), default=None)
    if last_contact is None or (now - last_contact).total_seconds() < WAKE_AFTER_SECONDS:
        return False
    last_push = _aware(tracking.get("last_wake_push_at"))
    # A push sent after the last contact that brought no answer: wait before the next.
    return last_push is None or (now - last_push).total_seconds() >= WAKE_REPEAT_SECONDS


def process_wfh_wake_pushes(now: datetime | None = None) -> int:
    """Send wake pushes to silent phones of open WFH sessions. Returns the count sent."""
    if not push_configured():
        return 0
    from app.attendance import _wfh_gps_tracked_user_check, attendance_collection, company_today

    is_gps_tracked = _wfh_gps_tracked_user_check()
    now = now or datetime.now(timezone.utc)
    today = company_today()
    recent_dates = [today.isoformat(), (today - timedelta(days=1)).isoformat()]
    sent = 0
    for tracking in wfh_tracking.find({
        "tracking_status": {"$ne": "stopped"}, "push_token": {"$exists": True, "$ne": None},
        "attendance_date": {"$in": recent_dates},
    }):
        if not due_for_wake(tracking, now) or not is_gps_tracked(str(tracking.get("user_id") or "")):
            continue
        # Only while the attendance session is really open (no missed check-out).
        if attendance_collection.find_one({
            "user_id": tracking.get("user_id"), "attendance_date": tracking.get("attendance_date"),
            "wfh_day_completed": {"$ne": True},
            "wfh_sessions": {"$elemMatch": {"session_id": tracking.get("session_id"), "check_out_at": None}},
        }, {"_id": 1}) is None:
            continue
        outcome = send_wake_push(str(tracking["push_token"]), str(tracking.get("session_id") or ""))
        if outcome == "invalid_token":
            wfh_tracking.update_one({"_id": tracking["_id"]}, {"$unset": {"push_token": ""}})
            continue
        wfh_tracking.update_one({"_id": tracking["_id"]}, {
            "$set": {"last_wake_push_at": now, "last_wake_push_outcome": outcome},
            "$inc": {"wake_push_count": 1},
        })
        if outcome == "sent":
            sent += 1
            logger.info("WFH wake push sent user_id=%s session_id=%s", tracking.get("user_id"), tracking.get("session_id"))
    return sent

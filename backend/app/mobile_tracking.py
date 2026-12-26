"""Authenticated native/background WFH GPS batch ingestion."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs
import logging
import re
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from pymongo import ASCENDING
import hashlib
import hmac

from app.db.mongodb import db
from app.session import authenticate_token, create_session, _expiry_hours

logger = logging.getLogger(__name__)

class GPSValidationRoute(APIRoute):
    """Return useful GPS field errors without echoing submitted credentials."""

    def get_route_handler(self):
        original_handler = super().get_route_handler()

        async def validation_safe_handler(request: Request):
            try:
                return await original_handler(request)
            except RequestValidationError as exc:
                safe_errors = [
                    {
                        "field": ".".join(str(part) for part in error.get("loc", ())[1:]),
                        "message": error.get("msg", "Invalid value"),
                        "type": error.get("type", "validation_error"),
                    }
                    for error in exc.errors()
                ]
                source = request.headers.get("x-gps-source", "unspecified_client")
                logger.warning(
                    "GPS payload validation failed source=%s status=422 error_count=%s fields=%s category=payload_validation",
                    source,
                    len(safe_errors),
                    [item["field"] for item in safe_errors],
                )
                return JSONResponse(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    content={"detail": {"message": "GPS payload validation failed.", "errors": safe_errors}},
                )

        return validation_safe_handler


router = APIRouter(
    prefix="/api/v1/tracking",
    tags=["Mobile GPS Tracking"],
    route_class=GPSValidationRoute,
)
mobile_gps_locations = db["mobile_gps_locations"]
wfh_tracking = db["wfh_gps_tracking_sessions"]
wfh_device_locks = db["wfh_gps_tracking_device_locks"]
mobile_gps_locations.create_index([("employee_id", ASCENDING), ("timestamp", ASCENDING)], name="ix_mobile_gps_employee_timestamp")
mobile_gps_locations.create_index([("employee_id", ASCENDING), ("event_id", ASCENDING)], unique=True, partialFilterExpression={"event_id": {"$type": "string"}}, name="uq_mobile_gps_employee_event")


class LocationSample(BaseModel):
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    timestamp: datetime | None = None
    battery: float | None = Field(default=None, ge=0, le=100)
    is_moving: bool = False
    event_id: str | None = Field(default=None, max_length=100)
    accuracy: float | None = Field(default=None, gt=0, le=10000)
    activity: Any = None
    is_mock: bool = False
    session_id: str | None = Field(default=None, max_length=100)
    device_id: str | None = Field(default=None, max_length=128)
    device_token: str | None = Field(default=None, max_length=256)
    employee_id: str | None = Field(default=None, max_length=100)
    extras: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalize_native_payload(cls, value: Any) -> Any:
        if not isinstance(value, dict): return value
        data = dict(value)
        # Accept both Transistorsoft Location objects and wrappers emitted by
        # native bridges / older clients: {location:{coords,...}}.
        nested_location = data.get("location")
        if isinstance(nested_location, dict) and not any(
            key in data for key in ("coords", "lat", "lng", "latitude", "longitude")
        ):
            outer = {key: item for key, item in data.items() if key != "location"}
            data = {**nested_location, **outer}
        coords = data.get("coords") if isinstance(data.get("coords"), dict) else {}

        # Native bridge serializers sometimes include a canonical key with a
        # null value alongside a populated alias. Prefer the first non-null
        # value instead of setdefault(), which treats an existing null as set.
        def first_present(*values: Any) -> Any:
            return next((item for item in values if item is not None and item != ""), None)

        data["lat"] = first_present(data.get("lat"), data.get("latitude"), coords.get("latitude"))
        data["lng"] = first_present(data.get("lng"), data.get("longitude"), data.get("lon"), coords.get("longitude"))
        data["accuracy"] = first_present(data.get("accuracy"), data.get("accuracy_m"), coords.get("accuracy"))
        # Android vendors and the native SDK can report 0, negative, NaN or
        # unusually large accuracy values while acquiring a fresh fix. Accuracy
        # is optional metadata; do not reject an otherwise valid GPS coordinate.
        try:
            accuracy_value = float(data["accuracy"]) if data["accuracy"] is not None else None
            data["accuracy"] = accuracy_value if accuracy_value is not None and 0 < accuracy_value <= 10000 else None
        except (TypeError, ValueError):
            data["accuracy"] = None
        data["timestamp"] = first_present(data.get("timestamp"), data.get("time"), data.get("recorded_at"))
        data["event_id"] = first_present(data.get("event_id"), data.get("uuid"), data.get("id"))
        if data.get("is_mock") is None:
            data["is_mock"] = first_present(data.get("isMock"), data.get("mock"), False)
        if data.get("is_moving") is None:
            data["is_moving"] = data.get("isMoving", False)
        battery = data.get("battery")
        if isinstance(battery, dict):
            battery = battery.get("level", battery.get("percentage"))
        if battery is not None:
            try:
                battery_value = float(battery)
                # Native SDKs may expose either a 0..1 fraction or 0..100 percent.
                if 0 <= battery_value <= 1:
                    battery_value *= 100
                data["battery"] = battery_value if 0 <= battery_value <= 100 else None
            except (TypeError, ValueError):
                data["battery"] = None
        extras = data.get("extras") if isinstance(data.get("extras"), dict) else {}
        for key in ("session_id", "device_id", "device_token", "employee_id"):
            if data.get(key) in (None, "") and extras.get(key) not in (None, ""):
                data[key] = extras.get(key)
        activity = data.get("activity")
        if isinstance(activity, dict):
            activity_type = str(activity.get("type") or activity.get("name") or "").strip().lower()
            if "is_moving" not in data:
                data["is_moving"] = activity_type in {"on_foot", "walking", "running", "in_vehicle", "on_bicycle", "cycling"}
        elif isinstance(activity, str) and "is_moving" not in data:
            data["is_moving"] = activity.strip().lower() in {"on_foot", "walking", "running", "in_vehicle", "on_bicycle", "cycling"}
        return data

    @field_validator("timestamp", mode="before")
    @classmethod
    def parse_timestamp(cls, value: Any) -> Any:
        # Transistorsoft emits ISO-8601 strings; queued clients may persist
        # Unix seconds or milliseconds. Normalize numeric epochs explicitly.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            epoch = float(value)
            if not (epoch > 0):
                raise ValueError("GPS timestamp must be a positive Unix timestamp")
            if epoch > 100_000_000_000:
                epoch /= 1000.0
            try:
                return datetime.fromtimestamp(epoch, tz=timezone.utc)
            except (OverflowError, OSError, ValueError) as exc:
                raise ValueError("GPS timestamp is outside the supported range") from exc
        if isinstance(value, str):
            raw = value.strip()
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
                epoch = float(raw)
                if epoch <= 0:
                    raise ValueError("GPS timestamp must be a positive Unix timestamp")
                if epoch > 100_000_000_000:
                    epoch /= 1000.0
                try:
                    return datetime.fromtimestamp(epoch, tz=timezone.utc)
                except (OverflowError, OSError, ValueError) as exc:
                    raise ValueError("GPS timestamp is outside the supported range") from exc
        return value

    @field_validator("timestamp")
    @classmethod
    def normalize_timestamp(cls, value: datetime | None) -> datetime:
        if value is None: raise ValueError("GPS timestamp is required")
        if value.tzinfo is None: value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if value > datetime.now(timezone.utc) + timedelta(minutes=2): raise ValueError("GPS timestamp cannot be more than two minutes in the future")
        return value


class LocationBatch(BaseModel):
    employee_id: str | None = Field(default=None, min_length=1, max_length=100)
    session_id: str | None = Field(default=None, min_length=8, max_length=100)
    device_id: str | None = Field(default=None, min_length=16, max_length=128)
    device_token: str | None = Field(default=None, min_length=32, max_length=256)
    locations: list[LocationSample] = Field(default_factory=list, max_length=500)
    location: LocationSample | None = None
    extras: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalize_batch(cls, value: Any) -> Any:
        if isinstance(value, list): return {"locations": value}
        if not isinstance(value, dict): return value
        data = dict(value)
        # Some native HTTP adapters wrap the complete body one level deeper.
        if "data" in data and isinstance(data.get("data"), dict) and not any(
            key in data for key in ("locations", "location", "coords", "lat", "latitude")
        ):
            data = {**data["data"], **{k: v for k, v in data.items() if k != "data"}}
        if "locations" not in data and "location" not in data and ("coords" in data or "lat" in data or "latitude" in data):
            data = {"location": data}
        extras = data.get("extras") if isinstance(data.get("extras"), dict) else {}
        for key in ("employee_id", "session_id", "device_id", "device_token"):
            if data.get(key) in (None, "") and extras.get(key) not in (None, ""):
                data[key] = extras.get(key)
        if data.get("location") is not None and not data.get("locations"):
            location = data.pop("location")
            data["locations"] = location if isinstance(location, list) else [location]
        if isinstance(data.get("locations"), dict):
            data["locations"] = [data["locations"]]
        # A native batch may contain one transient/incomplete sample among
        # otherwise good fixes. Drop only malformed samples instead of making
        # FastAPI reject the entire batch (which previously stopped later GPS
        # records from synchronizing after the first successful upload).
        normalized_samples = []
        for item in data.get("locations") or []:
            if not isinstance(item, dict):
                continue
            sample = dict(item)
            # Unwrap {location:{coords,timestamp}} samples the same way
            # LocationSample does, so they are not discarded as malformed.
            wrapped = sample.get("location")
            if isinstance(wrapped, dict) and not any(
                key in sample for key in ("coords", "lat", "lng", "latitude", "longitude")
            ):
                sample = {**wrapped, **{key: value for key, value in sample.items() if key != "location"}}
            nested = sample.get("coords") if isinstance(sample.get("coords"), dict) else {}
            latitude = sample.get("lat")
            if latitude is None: latitude = sample.get("latitude", nested.get("latitude"))
            longitude = sample.get("lng")
            if longitude is None: longitude = sample.get("longitude", sample.get("lon", nested.get("longitude")))
            try:
                latitude, longitude = float(latitude), float(longitude)
                if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                    continue
            except (TypeError, ValueError):
                continue
            if not any(sample.get(key) is not None for key in ("timestamp", "time", "recorded_at")):
                continue
            sample["lat"], sample["lng"] = latitude, longitude
            normalized_samples.append(sample)
        if "locations" in data:
            data["locations"] = normalized_samples
        return data


def _authenticated_user(authorization: str | None) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        logger.warning("GPS request refused status=401 category=missing_bearer_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    user = authenticate_token(authorization.split(" ", 1)[1].strip())
    if not user:
        # The phone then refreshes its token through /authorization/refresh.
        logger.warning("GPS request refused status=401 category=expired_or_invalid_token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    return user


def _group_by_session(
    payload: LocationBatch, samples: list[LocationSample],
) -> tuple[dict[tuple[str, str, str], list[LocationSample]], list[LocationSample]]:
    """Split a batch by the WFH session/device credentials each reading carries.

    The native queue uploads oldest-first and can hold readings from an earlier
    session of the same day (a break check-out while offline, or a fix taken
    between the final sync and the service stop). Each group is authorised on
    its own; a mixed batch must not be refused as a whole, or the old readings
    block every later upload.

    Readings without session/device credentials cannot belong to any session;
    they are returned separately so the caller can acknowledge them unstored.
    """
    groups: dict[tuple[str, str, str], list[LocationSample]] = {}
    uncredentialed: list[LocationSample] = []
    for sample in samples:
        session_id = sample.session_id or payload.session_id
        device_id = sample.device_id or payload.device_id
        device_token = sample.device_token or payload.device_token
        if not session_id or not device_id or not device_token:
            uncredentialed.append(sample)
            continue
        groups.setdefault((session_id, device_id, device_token), []).append(sample)
    return groups, uncredentialed


def _is_current_session_of_device(user_id: str, session_id: str, device_id: str) -> bool:
    """True when this group is the employee's open WFH session on this device.

    Only then does a failed authorisation mean wrong credentials that the
    employee must fix (403). Readings from another employee, an unknown
    session, a finished session or a device that lost the session are left
    over in the phone's queue: they are acknowledged unstored, because a 403
    would make the phone resend them first, forever, and block every later
    reading.
    """
    tracking = wfh_tracking.find_one({"user_id": user_id, "session_id": session_id})
    return bool(
        tracking
        and tracking.get("tracking_status") != "stopped"
        and str(tracking.get("device_id") or "") == device_id
    )


def _verify_device(user_id: str, session_id: str, device_id: str, device_token: str) -> tuple[str, dict]:
    """Authorise one session group. Returns (attendance_date, tracking)."""
    tracking = wfh_tracking.find_one({"user_id": user_id, "session_id": session_id})
    supplied_hash = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
    if (not tracking or
        str(tracking.get("device_id") or "") != device_id or
        not hmac.compare_digest(str(tracking.get("device_token_hash") or ""), supplied_hash)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "GPS batch device is not authorized for the active WFH session.")
    stopped = tracking.get("tracking_status") == "stopped"
    # An active session needs a live lock. After checkout the lock is released,
    # and the same device may still upload readings it queued during the
    # session; those are accepted only up to the stop time. A later check-in
    # replaces the lock, so a stopped session is authorised by its own
    # tracking record (same device id and credential hash) when no lock is left.
    lock_query = {"user_id": user_id, "device_id": device_id, "session_id": session_id, "revoked_at": None}
    if not stopped:
        lock_query["released_at"] = None
    lock = wfh_device_locks.find_one(lock_query)
    if lock and not hmac.compare_digest(str(lock.get("device_token_hash") or ""), supplied_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "GPS batch device is not authorized for the active WFH session.")
    if not lock and not stopped:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "GPS batch device is not authorized for the active WFH session.")
    now = datetime.now(timezone.utc)
    if lock:
        wfh_device_locks.update_one({"_id": lock["_id"]}, {"$set": {"last_seen_at": now}})
    if not stopped:
        wfh_tracking.update_one({"_id": tracking["_id"]}, {"$set": {"last_heartbeat_at": now, "last_seen_at": now, "native_heartbeat_at": now}})
    return str(tracking.get("attendance_date") or ""), tracking


def _device_tracking_active(user_id: str, device_id: str) -> bool:
    """True while this device still owns an unstopped WFH tracking session.

    The Android app reads this from every upload response: when it is false
    (checked out on another device, automatic absence, HR revoked the device)
    or GPS Track is off for the employee (see ingest_mobile_locations), the background service stops itself even if the app UI is closed.
    """
    # A missed check-out leaves its tracking record unstopped for good, so an
    # unstopped record counts only if its attendance session is still open
    # and belongs to today or yesterday (a shift that runs past midnight).
    from app.attendance import attendance_collection, company_today
    today = company_today()
    recent_dates = [today.isoformat(), (today - timedelta(days=1)).isoformat()]
    candidates = wfh_tracking.find(
        {"user_id": user_id, "device_id": device_id, "tracking_status": {"$ne": "stopped"},
         "attendance_date": {"$in": recent_dates}},
        {"_id": 0, "session_id": 1, "attendance_date": 1},
    )
    for candidate in candidates:
        if attendance_collection.find_one({
            "user_id": user_id,
            "attendance_date": candidate.get("attendance_date"),
            "wfh_day_completed": {"$ne": True},
            "wfh_sessions": {"$elemMatch": {"session_id": candidate.get("session_id"), "check_out_at": None}},
        }, {"_id": 1}) is not None:
            return True
    return False


def _revoked_after(user_id: str, device_id: str, tracking: dict) -> bool:
    """True when HR revoked this device after the given session stopped.

    Revocation flags only the session that held the lock, and a later
    registration deletes the revoked lock, so check the tracking records:
    readings for earlier sessions from a since-revoked device are not stored.
    """
    stopped_at = tracking.get("stopped_at")
    query: dict[str, Any] = {"user_id": user_id, "device_id": device_id, "device_revoked": True}
    if isinstance(stopped_at, datetime):
        # revoked_at is the revocation time; records revoked before it was
        # stored only have the stop time the revocation wrote.
        query["$or"] = [
            {"revoked_at": {"$gte": stopped_at}},
            {"revoked_at": {"$exists": False}, "stopped_at": {"$gte": stopped_at}},
        ]
    return wfh_tracking.find_one(query, {"_id": 1}) is not None


@router.post("/authorization/refresh")
async def refresh_native_tracking_access_token(request: Request):
    """Refresh an expired access token using the already-authorized WFH device.

    This is not an employee-ID fallback: the employee is derived exclusively
    from a live device-lock record whose SHA-256 token hash matches the supplied
    device refresh secret and whose WFH tracking session is still active.
    """
    try:
        form = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
    except (UnicodeDecodeError, ValueError):
        form = {}

    def form_value(name: str) -> str:
        values = form.get(name) or []
        return str(values[0]).strip() if values else ""

    session_id = form_value("session_id")
    device_id = form_value("device_id")
    device_token = form_value("refresh_token")
    if not session_id or not device_id or len(device_token) < 32:
        logger.warning(
            "Native GPS token refresh rejected status=403 category=missing_device_credentials"
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Registered WFH device credentials are required.")

    supplied_hash = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
    lock = wfh_device_locks.find_one({
        "device_id": device_id,
        "session_id": session_id,
        "revoked_at": None,
        "released_at": None,
    })
    if not lock or not hmac.compare_digest(
        str(lock.get("device_token_hash") or ""), supplied_hash
    ):
        logger.warning(
            "Native GPS token refresh rejected device_id=%s status=403 category=device_lock_validation",
            device_id,
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Registered WFH device is not authorized.")

    user_id = str(lock.get("user_id") or "")
    tracking = wfh_tracking.find_one({
        "user_id": user_id,
        "session_id": session_id,
        "device_id": device_id,
        "tracking_status": {"$ne": "stopped"},
    })
    if (
        not tracking
        or not hmac.compare_digest(
            str(tracking.get("device_token_hash") or ""), supplied_hash
        )
    ):
        logger.warning(
            "Native GPS token refresh rejected employee_id=%s session_found=%s status=403 category=inactive_session",
            user_id or "unknown",
            bool(tracking),
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The WFH tracking session is no longer active.")

    from bson import ObjectId
    user = db["users"].find_one({"_id": ObjectId(user_id), "is_active": True}) if ObjectId.is_valid(user_id) else None
    if not user:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The employee account is inactive or unavailable.")

    access_token = create_session(user_id)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=_expiry_hours())
    wfh_device_locks.update_one(
        {"_id": lock["_id"]},
        {"$set": {"last_seen_at": datetime.now(timezone.utc)}},
    )
    logger.info(
        "Native GPS token refreshed employee_id=%s session_found=true device_authorized=true status=200",
        user_id,
    )
    return JSONResponse(
        content={"accessToken": access_token, "expires": int(expires_at.timestamp())},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _record_device_state(
    employee_id: str, session_id: str, attendance_date: str, tracking: dict, samples: list[LocationSample],
) -> None:
    """Keep the latest battery / movement on the session, and flag fake GPS."""
    from app.wfh_incidents import MOCK_LOCATION, record_tamper_incident, resolve_tamper_incidents
    ordered = sorted((s for s in samples if s.timestamp), key=lambda s: s.timestamp)
    if not ordered:
        return
    latest = ordered[-1]
    snapshot: dict[str, Any] = {"last_is_moving": bool(latest.is_moving), "last_device_sample_at": latest.timestamp}
    with_battery = [s for s in ordered if s.battery is not None]
    if with_battery:
        snapshot["last_battery_pct"] = round(float(with_battery[-1].battery), 1)
        snapshot["last_battery_at"] = with_battery[-1].timestamp
    previous_sample_at = tracking.get("last_device_sample_at")
    if isinstance(previous_sample_at, datetime) and previous_sample_at.tzinfo is None:
        previous_sample_at = previous_sample_at.replace(tzinfo=timezone.utc)
    # Offline batches can arrive late; never let an older batch overwrite newer state.
    if not isinstance(previous_sample_at, datetime) or latest.timestamp >= previous_sample_at:
        wfh_tracking.update_one({"_id": tracking["_id"]}, {"$set": snapshot})
    mock = [s for s in ordered if s.is_mock]
    if mock:
        record_tamper_incident(
            user_id=employee_id, attendance_date=attendance_date, session_id=session_id,
            incident_type=MOCK_LOCATION, occurred_at=mock[0].timestamp,
            details={"latitude": mock[0].lat, "longitude": mock[0].lng, "mock_sample_count": len(mock)},
        )
    if not latest.is_mock:
        # Genuine readings are flowing again after the fake ones.
        resolve_tamper_incidents(employee_id, session_id, (MOCK_LOCATION,), latest.timestamp)


@router.post("/locations", status_code=status.HTTP_202_ACCEPTED)
def ingest_mobile_locations(
    payload: LocationBatch,
    authorization: str | None = Header(default=None),
    x_gps_source: str | None = Header(default=None),
):
    source = x_gps_source if x_gps_source in {
        "android_native", "android_native_uploader", "frontend_outbox",
    } else "unspecified_client"
    user = _authenticated_user(authorization)
    employee_id = str(user.get("_id") or "")
    if payload.employee_id and payload.employee_id != employee_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Employees may upload GPS samples only for their own account.")
    samples = payload.locations
    if not samples:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": "At least one GPS location is required.", "errors": [
                {"field": "locations", "message": "Provide at least one GPS sample.", "type": "empty_batch"}
            ]},
        )
    from app.attendance import _wfh_gps_tracking_enabled
    if not _wfh_gps_tracking_enabled(user):
        # HR Admin switched GPS Track off. Acknowledge the readings without
        # storing them, so the phone's queue clears, and tell the phone to stop:
        # the Android service obeys this even when the app is closed.
        logger.info(
            "GPS upload acknowledged without storing source=%s employee_id=%s batch_size=%s category=gps_track_off tracking_active=False status=202",
            source, employee_id, len(samples),
        )
        return {"accepted": 0, "duplicate": 0, "received": 0, "discarded_gps_track_off": len(samples),
                "tracking_active": False, "heartbeat_at": datetime.now(timezone.utc).isoformat()}
    # A shared phone can still queue readings recorded under another
    # employee's account. They are never stored for this account, and never
    # refused either: a refusal would block this employee's own readings.
    own_samples = [sample for sample in samples if not sample.employee_id or sample.employee_id == employee_id]
    discarded_other_employee = len(samples) - len(own_samples)
    groups, uncredentialed = _group_by_session(payload, own_samples)
    discarded_unauthorized = len(uncredentialed)
    # Device ids of every reading, leftovers included: a shared phone keeps one
    # device id across accounts, so it still identifies this phone.
    device_ids = {sample.device_id or payload.device_id for sample in samples} - {None, ""}
    verified = []
    for (session_id, device_id, device_token), group_samples in groups.items():
        try:
            attendance_date, tracking = _verify_device(employee_id, session_id, device_id, device_token)
        except HTTPException as exc:
            if _is_current_session_of_device(employee_id, session_id, device_id):
                logger.warning(
                    "GPS upload rejected source=%s employee_id=%s session_id=%s device_id=%s device_authorized=false batch_size=%s status=%s category=current_session_auth",
                    source, employee_id, session_id, device_id, len(samples), exc.status_code,
                )
                raise
            discarded_unauthorized += len(group_samples)
            logger.warning(
                "GPS readings discarded source=%s employee_id=%s session_id=%s device_id=%s count=%s category=leftover_queue_unauthorized",
                source, employee_id, session_id, device_id, len(group_samples),
            )
            continue
        verified.append((session_id, device_id, device_token, attendance_date, tracking, group_samples))
    if discarded_other_employee or uncredentialed:
        logger.warning(
            "GPS readings discarded source=%s employee_id=%s other_employee=%s missing_credentials=%s category=leftover_queue",
            source, employee_id, discarded_other_employee, len(uncredentialed),
        )
    received_at = datetime.now(timezone.utc)
    discarded_after_stop = 0
    discarded_revoked = 0
    kept_groups = []
    for session_id, device_id, device_token, attendance_date, tracking, group_samples in verified:
        session_stopped = tracking.get("tracking_status") == "stopped"
        if session_stopped and (tracking.get("device_revoked") or _revoked_after(employee_id, device_id, tracking)):
            # HR revoked this device: acknowledge (so the queue clears) but
            # never store readings from it.
            discarded_revoked += len(group_samples)
            continue
        if session_stopped:
            # Readings captured after checkout belong to no session: acknowledge
            # them (so the native queue is cleared) without storing them.
            stopped_at = tracking.get("stopped_at")
            if isinstance(stopped_at, datetime):
                stopped_at = stopped_at.replace(tzinfo=timezone.utc) if stopped_at.tzinfo is None else stopped_at
                kept = [sample for sample in group_samples if sample.timestamp and sample.timestamp <= stopped_at]
                discarded_after_stop += len(group_samples) - len(kept)
                group_samples = kept
        if group_samples:
            kept_groups.append((session_id, device_id, device_token, attendance_date, tracking, session_stopped, group_samples))
    # A batch can mix leftover groups with the current one: tracking stays
    # active if any device in it still owns an open session for this employee.
    tracking_active: bool | None = any(_device_tracking_active(employee_id, device_id) for device_id in sorted(device_ids))
    if not tracking_active and not verified:
        # Only leftover readings: they say nothing about this phone's current
        # session, so do not tell it to stop (the app ignores null).
        tracking_active = None
    discarded = {"discarded_after_checkout": discarded_after_stop, "discarded_revoked": discarded_revoked,
                 "discarded_unauthorized": discarded_unauthorized, "discarded_other_employee": discarded_other_employee}
    if not kept_groups:
        logger.info(
            "GPS upload acknowledged without storing source=%s employee_id=%s batch_size=%s %s tracking_active=%s status=202",
            source, employee_id, len(samples), " ".join(f"{key}={value}" for key, value in discarded.items()), tracking_active,
        )
        return {"accepted": 0, "duplicate": 0, "received": 0, **discarded, "tracking_active": tracking_active,
                "heartbeat_at": received_at.isoformat()}
    samples = [sample for group in kept_groups for sample in group[-1]]
    coordinate_errors = []
    for index, sample in enumerate(samples):
        if sample.lat is None:
            coordinate_errors.append({"field": f"locations.{index}.lat", "message": "Latitude is required.", "type": "missing"})
        if sample.lng is None:
            coordinate_errors.append({"field": f"locations.{index}.lng", "message": "Longitude is required.", "type": "missing"})
    if coordinate_errors:
        logger.warning(
            "GPS upload validation failed source=%s employee_id=%s session_found=true device_authorized=true batch_size=%s fields=%s category=missing_coordinates",
            source, employee_id, len(samples), [item["field"] for item in coordinate_errors],
        )
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": "GPS samples must include valid latitude and longitude.", "errors": coordinate_errors},
        )
    documents = []
    for session_id, device_id, _token, _date, _tracking, _stopped, group_samples in kept_groups:
        for sample in group_samples:
            documents.append({
                "employee_id": employee_id, "session_id": session_id, "device_id": device_id,
                "lat": sample.lat, "lng": sample.lng, "timestamp": sample.timestamp,
                "battery": sample.battery, "is_moving": sample.is_moving, "activity": sample.activity,
                "accuracy": sample.accuracy, "is_mock": bool(sample.is_mock),
                "received_at": received_at, "source": "transistorsoft_background_geolocation",
                **({"event_id": sample.event_id} if sample.event_id else {}),
            })
    try:
        result = mobile_gps_locations.insert_many(documents, ordered=False)
        accepted, duplicate = len(result.inserted_ids), 0
    except Exception as exc:
        details = getattr(exc, "details", None) or {}
        errors = details.get("writeErrors", [])
        if not errors: raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "GPS batch could not be stored. Retry the batch.") from exc
        accepted = max(0, len(documents) - len(errors))
        duplicate = sum(1 for item in errors if item.get("code") == 11000)
        if duplicate != len(errors): raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Some GPS samples could not be stored. Retry unsaved samples.") from exc
    # Route genuine, recent native fixes through the same authoritative WFH
    # geofence pipeline used by the WebView. This preserves existing incident,
    # notification, attendance-session and GPS-history semantics after the UI
    # process has been terminated. Mock samples are retained for audit but are
    # never used to update attendance/geofence state.
    from app.attendance import WfhTrackingUpdatePayload, update_wfh_tracking
    geofence_rejected = 0
    for session_id, device_id, device_token, attendance_date, tracking, session_stopped, group_samples in kept_groups:
        if not session_stopped:
            _record_device_state(employee_id, session_id, attendance_date, tracking, group_samples)
        for sample in sorted(group_samples, key=lambda item: item.timestamp or datetime.min.replace(tzinfo=timezone.utc)):
            if sample.is_mock or sample.lat is None or sample.lng is None or not sample.timestamp:
                continue
            age_ms = max(0.0, (received_at - sample.timestamp).total_seconds() * 1000.0)
            event_id = sample.event_id or hashlib.sha256(
                f"{session_id}|{sample.timestamp.isoformat()}|{sample.lat}|{sample.lng}".encode("utf-8")
            ).hexdigest()[:40]
            try:
                update_payload = WfhTrackingUpdatePayload(
                    latitude=sample.lat,
                    longitude=sample.lng,
                    accuracy_m=float(sample.accuracy or 9999),
                    # update_wfh_tracking expects epoch milliseconds (as sent by
                    # the app); seconds made every native reading look 1970-stale.
                    location_timestamp=sample.timestamp.timestamp() * 1000.0,
                    location_age_ms=age_ms,
                    speed=None,
                    session_id=session_id,
                    device_id=device_id,
                    device_token=device_token,
                    client_event_id=event_id,
                    offline_sync=session_stopped or age_ms > 120000,
                    attendance_date=attendance_date,
                    device_source="android_native_background_geolocation",
                )
            except ValidationError as exc:
                geofence_rejected += 1
                logger.info("GPS sample skipped for geofence employee_id=%s session_id=%s reason=%s",
                            employee_id, session_id, exc.errors()[:1])
                continue
            try:
                update_wfh_tracking(update_payload, authorization)
            except HTTPException as exc:
                # The raw sample is already stored above. One reading the geofence
                # pipeline rejects (stale, outside the session window, inaccurate)
                # must not fail the batch: a non-2xx response makes the device
                # retry the same batch forever and blocks every later reading.
                geofence_rejected += 1
                logger.info(
                    "GPS sample not applied to geofence employee_id=%s session_id=%s status=%s reason=%s",
                    employee_id, session_id, exc.status_code, exc.detail,
                )
    logger.info(
        "GPS upload processed source=%s employee_id=%s session_found=true device_authorized=true batch_size=%s sessions=%s accepted=%s duplicates=%s geofence_rejected=%s %s tracking_active=%s status=202",
        source, employee_id, len(documents), len(kept_groups), accepted, duplicate, geofence_rejected,
        " ".join(f"{key}={value}" for key, value in discarded.items()), tracking_active,
    )
    return {"accepted": accepted, "duplicate": duplicate, "received": len(documents),
            "geofence_rejected": geofence_rejected, **discarded, "tracking_active": tracking_active,
            "heartbeat_at": received_at.isoformat()}

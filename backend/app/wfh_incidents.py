"""WFH GPS incident register, tamper alerts and daily location compliance.

Rules agreed with the product owner (2026-12-23):
- Only an HR Admin marks an incident justified or unjustified. Reporting
  Managers, Line Managers and HODs who can monitor the employee may view
  incidents and add comments.
- Fake (mock) GPS, Location switched off and location permission revoked
  during a WFH session are recorded as incidents and alerted to the employee
  and the same authority chain as outside-area alerts. Nothing here changes
  attendance automatically.
- The daily compliance score is information only. It never changes
  attendance, half-days or payroll.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import DuplicateKeyError

from app.attendance import (
    _end_incident_gps_track_off,
    _wfh_gps_tracked_user_check,
    WFH_GPS_STALE_AFTER_SECONDS,
    _assert_wfh_email_scope,
    _current_user,
    _require_wfh_employee,
    _validate_date,
    _validate_tracking_device,
    _wfh_escalation_recipients,
    _wfh_ist_timestamp,
    _wfh_utc_iso,
    attendance_collection,
    company_today,
    employee_details_collection,
    users_collection,
    wfh_gps_points_collection,
    wfh_location_incidents_collection,
    wfh_tracking_collection,
    wfh_tracking_scope,
)

router = APIRouter(prefix="/api/attendance", tags=["WFH GPS Incidents"])
logger = logging.getLogger(__name__)

GEOFENCE = "geofence"
MOCK_LOCATION = "mock_location"
LOCATION_DISABLED = "location_disabled"
PERMISSION_REVOKED = "permission_revoked"
TAMPER_TYPES = (MOCK_LOCATION, LOCATION_DISABLED, PERMISSION_REVOKED)
INCIDENT_TYPES = (GEOFENCE, *TAMPER_TYPES)
INCIDENT_LABELS = {
    GEOFENCE: "Outside approved location",
    MOCK_LOCATION: "Fake GPS location detected",
    LOCATION_DISABLED: "Location switched off",
    PERMISSION_REVOKED: "Location permission revoked",
}
STAGE_LABELS = {0: "Employee", 1: "Reporting Manager", 2: "Line Manager", 3: "HOD", 4: "HR Admin"}
REVIEW_DECISIONS = ("justified", "unjustified")
# Location-off / permission incidents: employee at once, then one authority a
# minute, stopping as soon as location is restored.
TAMPER_STAGE_GAP_SECONDS = 60


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _type_of(incident: dict[str, Any]) -> str:
    return str(incident.get("incident_type") or GEOFENCE)


def _type_query(incident_type: str) -> Any:
    # Incidents created before incident_type existed are all geofence incidents.
    return {"$in": [None, GEOFENCE]} if incident_type == GEOFENCE else incident_type


def _employee_identity(user_id: str) -> tuple[str, str, str]:
    user = users_collection.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    details = employee_details_collection.find_one({"user_id": user_id}) or {}
    name = (user or {}).get("name") or (user or {}).get("full_name") or "Employee"
    code = details.get("employee_id") or (user or {}).get("employee_id") or ""
    department = details.get("department") or details.get("department_name") or ""
    return name, code, department


# ---------------------------------------------------------------------------
# Tamper incidents
# ---------------------------------------------------------------------------

def record_tamper_incident(
    *, user_id: str, attendance_date: str, session_id: str, incident_type: str,
    occurred_at: datetime, details: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Open (or refresh) the active incident of this type for the session.

    Returns the incident when it was newly created, otherwise None. Nothing is
    recorded or sent for an employee whose GPS Track is switched off.
    """
    if incident_type not in TAMPER_TYPES:
        raise ValueError(f"Unknown tamper incident type {incident_type!r}")
    if not _wfh_gps_tracked_user_check()(user_id):
        return None
    key = {"user_id": user_id, "session_id": session_id, "incident_type": incident_type, "status": "active"}
    existing = wfh_location_incidents_collection.find_one(key)
    if existing:
        wfh_location_incidents_collection.update_one(
            {"_id": existing["_id"]},
            {"$set": {"last_seen_at": occurred_at}, "$inc": {"occurrence_count": 1}},
        )
        return None
    tracking = wfh_tracking_collection.find_one(
        {"user_id": user_id, "attendance_date": attendance_date, "session_id": session_id},
        {"session_number": 1},
    ) or {}
    incident = {
        "incident_id": str(ObjectId()), "incident_type": incident_type,
        "user_id": user_id, "attendance_date": attendance_date, "session_id": session_id,
        "session_number": tracking.get("session_number") or 1,
        "started_at": occurred_at, "last_seen_at": occurred_at, "occurrence_count": 1,
        "status": "active", "notified_stages": [], "notified_recipients": {},
        "details": details or {},
    }
    try:
        wfh_location_incidents_collection.insert_one(incident)
    except DuplicateKeyError:
        return None
    if incident_type == MOCK_LOCATION:
        # A fake location is deliberate: everyone in the chain hears at once.
        for stage in STAGE_LABELS:
            _notify_tamper_stage(incident, stage)
    else:
        _notify_tamper_stage(incident, 0)
    return incident


def resolve_tamper_incidents(
    user_id: str, session_id: str, incident_types: tuple[str, ...], resolved_at: datetime,
) -> int:
    """Close active tamper incidents of the given types and tell those alerted."""
    resolved = 0
    for incident in list(wfh_location_incidents_collection.find({
        "user_id": user_id, "session_id": session_id,
        "incident_type": {"$in": list(incident_types)}, "status": "active",
    })):
        result = wfh_location_incidents_collection.update_one(
            {"_id": incident["_id"], "status": "active"},
            {"$set": {"status": "recovered", "recovered_at": resolved_at}},
        )
        if result.modified_count:
            resolved += 1
            _notify_tamper_recovery({**incident, "recovered_at": resolved_at})
    return resolved


def has_active_location_off_incident(user_id: str, session_id: str) -> bool:
    return wfh_location_incidents_collection.find_one({
        "user_id": user_id, "session_id": session_id, "status": "active",
        "incident_type": {"$in": [LOCATION_DISABLED, PERMISSION_REVOKED]},
    }, {"_id": 1}) is not None


def _tamper_message(incident: dict[str, Any], stage: int) -> tuple[str, str]:
    name, code, _ = _employee_identity(str(incident.get("user_id") or ""))
    incident_type = _type_of(incident)
    who = f"{name} (Employee ID: {code or 'N/A'})"
    when = _wfh_ist_timestamp(incident.get("started_at"))
    common = (f"Attendance date: {incident.get('attendance_date')}; session: {incident.get('session_number')}; "
              f"detected: {when}; notification stage: {STAGE_LABELS[stage]}.")
    if incident_type == MOCK_LOCATION:
        return ("Fake GPS Location Detected",
                f"The phone of {who} reported a fake (mock) GPS location during an active WFH session. "
                f"Fake readings are never used for attendance. {common} "
                f"HR Admin will review this in the WFH incident register.")
    if incident_type == LOCATION_DISABLED:
        return ("Location Switched Off During WFH",
                f"Location (GPS) was switched off on the phone of {who} during an active WFH session. "
                f"Location compliance cannot be verified until it is switched back on. {common}")
    return ("Location Permission Revoked During WFH",
            f"Location permission for HR One was revoked on the phone of {who} during an active WFH session. "
            f"Location compliance cannot be verified until permission is restored. {common}")


def _notify_tamper_stage(incident: dict[str, Any], stage: int) -> bool:
    from app.notifications import create_system_notification
    recipients = _wfh_escalation_recipients(str(incident.get("user_id") or "")).get(stage, [])
    recipients = list(dict.fromkeys(value for value in recipients if value))
    if not recipients:
        return False
    title, message = _tamper_message(incident, stage)
    create_system_notification(
        title=title, message=message, validity=timedelta(days=30),
        event_key=f"wfh-tamper:{incident['incident_id']}:{stage}",
        user_ids=recipients, notification_kind="leave",
    )
    wfh_location_incidents_collection.update_one(
        {"incident_id": incident["incident_id"], "notified_stages": {"$ne": stage}},
        {"$addToSet": {"notified_stages": stage},
         "$set": {"last_escalation_at": datetime.now(timezone.utc), f"notified_recipients.{stage}": recipients}},
    )
    return True


def _notify_tamper_recovery(incident: dict[str, Any]) -> int:
    from app.notifications import create_system_notification
    if _type_of(incident) == MOCK_LOCATION:
        return 0  # Genuine readings resuming does not undo a fake one.
    current = wfh_location_incidents_collection.find_one({"incident_id": incident["incident_id"]}) or incident
    name, code, _ = _employee_identity(str(incident.get("user_id") or ""))
    sent = 0
    for stage, recipients in (current.get("notified_recipients") or {}).items():
        if not recipients:
            continue
        create_system_notification(
            title="Location Restored During WFH",
            message=(f"Location is available again for {name} (Employee ID: {code or 'N/A'}). "
                     f"{INCIDENT_LABELS[_type_of(incident)]} at {_wfh_ist_timestamp(incident.get('started_at'))}; "
                     f"restored at {_wfh_ist_timestamp(incident.get('recovered_at'))}."),
            validity=timedelta(days=30),
            event_key=f"wfh-tamper:{incident['incident_id']}:restored:{stage}",
            user_ids=list(recipients), notification_kind="leave",
        )
        sent += 1
    return sent


def process_tamper_escalations(now: datetime | None = None) -> int:
    """Escalate open location-off / permission incidents one authority a minute."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    is_gps_tracked = _wfh_gps_tracked_user_check()
    for incident in wfh_location_incidents_collection.find({
        "status": "active", "incident_type": {"$in": [LOCATION_DISABLED, PERMISSION_REVOKED]},
    }):
        if not is_gps_tracked(str(incident.get("user_id") or "")):
            _end_incident_gps_track_off(incident, now)
            continue
        started = _aware(incident.get("started_at"))
        if not started:
            continue
        elapsed = (now - started).total_seconds()
        notified = set(incident.get("notified_stages") or [])
        recipients = _wfh_escalation_recipients(str(incident.get("user_id") or ""))
        threshold = 0
        for stage in sorted(STAGE_LABELS):
            if stage and not recipients.get(stage):
                continue
            if elapsed >= threshold and stage not in notified and _notify_tamper_stage(incident, stage):
                sent += 1
            threshold += TAMPER_STAGE_GAP_SECONDS
    return sent


class DeviceEventPayload(BaseModel):
    session_id: str = Field(min_length=8, max_length=100)
    device_id: str = Field(min_length=16, max_length=128)
    device_token: str = Field(min_length=32, max_length=256)
    event: Literal["location_disabled", "location_enabled", "permission_revoked", "permission_granted"]
    occurred_at: datetime | None = None

    @field_validator("occurred_at")
    @classmethod
    def _not_future(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        if value > now + timedelta(minutes=2) or value < now - timedelta(hours=24):
            raise ValueError("occurred_at must be within the last 24 hours.")
        return value


@router.post("/wfh/tracking/device-event")
def report_wfh_device_event(payload: DeviceEventPayload, authorization: str | None = Header(default=None)):
    """The phone reports Location or location permission changing mid-session."""
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    tracking = wfh_tracking_collection.find_one({"user_id": user_id, "session_id": payload.session_id})
    if not tracking:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "WFH tracking session was not found.")
    _validate_tracking_device(user_id, payload, tracking)  # type: ignore[arg-type]
    attendance_date = str(tracking.get("attendance_date") or "")
    open_session = attendance_collection.find_one({
        "user_id": user_id, "attendance_date": attendance_date,
        "wfh_sessions": {"$elemMatch": {"session_id": payload.session_id, "check_out_at": None}},
    }, {"_id": 1})
    if not open_session or tracking.get("tracking_status") == "stopped":
        return {"recorded": False, "reason": "session_not_active"}
    occurred_at = payload.occurred_at or datetime.now(timezone.utc)
    if payload.event in (LOCATION_DISABLED, PERMISSION_REVOKED):
        created = record_tamper_incident(
            user_id=user_id, attendance_date=attendance_date, session_id=payload.session_id,
            incident_type=payload.event, occurred_at=occurred_at,
        )
        return {"recorded": True, "incident_id": (created or {}).get("incident_id"), "new_incident": bool(created)}
    resolve_types = (LOCATION_DISABLED,) if payload.event == "location_enabled" else (PERMISSION_REVOKED,)
    resolved = resolve_tamper_incidents(user_id, payload.session_id, resolve_types, occurred_at)
    return {"recorded": True, "resolved": resolved}


# ---------------------------------------------------------------------------
# Compliance score
# ---------------------------------------------------------------------------

def compute_compliance(
    sessions: list[dict[str, Any]], points: list[dict[str, Any]], *, now: datetime, is_today: bool,
) -> dict[str, Any] | None:
    """Split WFH session time into inside / outside / no GPS.

    A reading covers the time until the next reading, up to the GPS stale
    window (120 s); anything beyond that, and the time before the first
    reading, counts as no GPS. Returns None when there is no session time.
    """
    by_session: dict[str, list[tuple[datetime, str]]] = {}
    for point in points:
        captured = _aware(point.get("captured_at"))
        status_value = str(point.get("status") or "")
        if captured and status_value in {"within_radius", "outside"}:
            by_session.setdefault(str(point.get("session_id") or ""), []).append((captured, status_value))
    totals = {"within_radius": 0.0, "outside": 0.0, "no_gps": 0.0}
    for session in sessions:
        start = _aware(session.get("check_in_at") or session.get("check_in_time"))
        end = _aware(session.get("check_out_at") or session.get("check_out_time"))
        session_points = sorted(by_session.get(str(session.get("session_id") or ""), []))
        if not start:
            continue
        if not end:
            if is_today:
                end = now
            elif session_points:
                end = session_points[-1][0]
            else:
                continue
        if end <= start:
            continue
        cursor, current_status = start, None
        for captured, status_value in session_points + [(end, None)]:
            captured = min(max(captured, start), end)
            gap = (captured - cursor).total_seconds()
            if gap > 0:
                covered = min(gap, WFH_GPS_STALE_AFTER_SECONDS) if current_status else 0.0
                if current_status:
                    totals[current_status] += covered
                totals["no_gps"] += gap - covered
            cursor = captured
            if status_value:
                current_status = status_value
    session_seconds = sum(totals.values())
    if session_seconds <= 0:
        return None

    def pct(value: float) -> float:
        return round(value * 100.0 / session_seconds, 1)

    return {
        "session_seconds": round(session_seconds),
        "inside_seconds": round(totals["within_radius"]),
        "outside_seconds": round(totals["outside"]),
        "no_gps_seconds": round(totals["no_gps"]),
        "inside_pct": pct(totals["within_radius"]),
        "outside_pct": pct(totals["outside"]),
        "no_gps_pct": pct(totals["no_gps"]),
    }


def gps_tracked_days(user_ids: list[str], start: str, end: str) -> dict[str, set[str]]:
    """Days on which each employee's WFH session was really GPS-tracked.

    Until 25 Dec 2026 every WFH check-in created a tracking record, also with
    GPS Track off. Such a record proves nothing by itself and would show the day
    as "100% No GPS". It counts only if it was made for a tracked employee, a
    device registered or reported on it, or GPS Track is on now (so a real
    outage of a tracked employee is never hidden).
    """
    period = {"user_id": {"$in": user_ids}, "attendance_date": {"$gte": start, "$lte": end}}
    is_gps_tracked = _wfh_gps_tracked_user_check()
    days: dict[str, set[str]] = {}
    for row in wfh_tracking_collection.find(period, {
        "user_id": 1, "attendance_date": 1, "gps_track_enabled": 1, "device_id": 1, "last_update_at": 1,
    }):
        user_id = str(row.get("user_id"))
        if (row.get("gps_track_enabled") or row.get("device_id") or row.get("last_update_at")
                or is_gps_tracked(user_id)):
            days.setdefault(user_id, set()).add(str(row.get("attendance_date")))
    for row in wfh_gps_points_collection.aggregate([
        {"$match": period}, {"$group": {"_id": {"user": "$user_id", "day": "$attendance_date"}}},
    ]):
        days.setdefault(str(row["_id"].get("user")), set()).add(str(row["_id"].get("day")))
    return days


def compliance_for_day(user_id: str, attendance_date: str) -> dict[str, Any] | None:
    attendance = attendance_collection.find_one(
        {"user_id": user_id, "attendance_date": attendance_date, "attendance_source": "WFH_FACE_GPS"},
        {"_id": 0, "wfh_sessions": 1},
    ) or {}
    sessions = attendance.get("wfh_sessions") or []
    if not sessions:
        return None
    points = list(wfh_gps_points_collection.find(
        {"user_id": user_id, "attendance_date": attendance_date},
        {"_id": 0, "session_id": 1, "captured_at": 1, "status": 1},
    ).sort("captured_at", 1).limit(20000))
    return compute_compliance(
        sessions, points, now=datetime.now(timezone.utc),
        is_today=attendance_date == company_today().isoformat(),
    )


def _assert_can_monitor(actor: dict[str, Any], employee_id: str) -> bool:
    allowed_ids, is_hr_admin = wfh_tracking_scope(actor)
    if employee_id not in set(allowed_ids):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not authorized to view this employee's WFH location records.")
    return is_hr_admin


@router.get("/wfh/compliance/{employee_id}")
def get_wfh_compliance(
    employee_id: str,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    """Daily inside / outside / no-GPS split. Information only."""
    actor = _current_user(authorization)
    _assert_can_monitor(actor, employee_id)
    end = _validate_date(date_to) if date_to else company_today()
    start = _validate_date(date_from) if date_from else end.replace(day=1)
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "date_from must be on or before date_to.")
    if (end - start).days > 62:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a range of at most 62 days.")
    tracked_days = gps_tracked_days([employee_id], start.isoformat(), end.isoformat()).get(employee_id, set())
    days = sorted(tracked_days & {
        str(row.get("attendance_date")) for row in attendance_collection.find(
            {"user_id": employee_id, "attendance_source": "WFH_FACE_GPS",
             "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()}},
            {"attendance_date": 1},
        )
    })
    items = []
    totals = {"session_seconds": 0, "inside_seconds": 0, "outside_seconds": 0, "no_gps_seconds": 0}
    for day in days:
        score = compliance_for_day(employee_id, day)
        if not score:
            continue
        items.append({"attendance_date": day, **score})
        for key in totals:
            totals[key] += score[key]
    summary = None
    if totals["session_seconds"]:
        summary = {**totals, **{
            f"{name}_pct": round(totals[f"{name}_seconds"] * 100.0 / totals["session_seconds"], 1)
            for name in ("inside", "outside", "no_gps")
        }}
    name, code, department = _employee_identity(employee_id)
    return {
        "employee": {"user_id": employee_id, "name": name, "employee_id": code, "department": department},
        "date_from": start.isoformat(), "date_to": end.isoformat(),
        "items": items, "summary": summary,
        "note": "Information only. This score never changes attendance, half-days or payroll.",
    }


# ---------------------------------------------------------------------------
# Incident register
# ---------------------------------------------------------------------------

def _incident_end(incident: dict[str, Any]) -> datetime | None:
    return _aware(incident.get("recovered_at") or incident.get("ended_at"))


def _serialize_incident(incident: dict[str, Any], identities: dict[str, tuple[str, str, str]], *, detail: bool = False) -> dict[str, Any]:
    user_id = str(incident.get("user_id") or "")
    name, code, department = identities.get(user_id) or _employee_identity(user_id)
    started, ended = _aware(incident.get("started_at")), _incident_end(incident)
    active = incident.get("status") == "active"
    duration_end = datetime.now(timezone.utc) if active else ended
    review = incident.get("review") or {}
    item = {
        "incident_id": incident.get("incident_id"),
        "incident_type": _type_of(incident),
        "incident_label": INCIDENT_LABELS.get(_type_of(incident), _type_of(incident)),
        "user_id": user_id, "employee_name": name, "employee_id": code, "department": department,
        "attendance_date": incident.get("attendance_date"),
        "session_number": incident.get("session_number"),
        "status": "active" if active else "closed",
        "closed_reason": None if active else (
            "returned" if incident.get("recovered_at") else str(incident.get("status") or "").replace("ended_", "") or None
        ),
        "started_at": _wfh_utc_iso(started), "ended_at": _wfh_utc_iso(ended),
        "duration_seconds": round((duration_end - started).total_seconds()) if started and duration_end else None,
        "distance_m": incident.get("distance_m"), "radius_m": incident.get("radius_m"),
        "occurrence_count": incident.get("occurrence_count"),
        "alerted": [STAGE_LABELS.get(int(stage), str(stage)) for stage in sorted(incident.get("notified_stages") or [])],
        "review_status": review.get("decision") or "pending",
        "review": {
            "decision": review.get("decision"), "note": review.get("note"),
            "reviewed_by_name": review.get("reviewed_by_name"),
            "reviewed_at": _wfh_utc_iso(review.get("reviewed_at")),
        } if review else None,
        "comment_count": len(incident.get("comments") or []),
    }
    if detail:
        item["comments"] = [
            {"author_name": c.get("author_name"),
             "author_role": "Employee explanation" if c.get("kind") == "employee_explanation" else c.get("author_role"),
             "is_employee_explanation": c.get("kind") == "employee_explanation",
             "text": c.get("text"), "created_at": _wfh_utc_iso(c.get("created_at"))}
            for c in incident.get("comments") or []
        ]
        item["review_history"] = [
            {"decision": r.get("decision"), "note": r.get("note"), "reviewed_by_name": r.get("reviewed_by_name"),
             "reviewed_at": _wfh_utc_iso(r.get("reviewed_at"))}
            for r in incident.get("review_history") or []
        ]
    return item


def _register_filters(
    actor: dict[str, Any], date_from: str | None, date_to: str | None,
    incident_type: str | None, review_status: str | None, employee_id: str | None,
) -> dict[str, Any]:
    """Scope and filters shared by the register and its export."""
    allowed_ids, is_hr_admin = wfh_tracking_scope(actor)
    end = _validate_date(date_to) if date_to else company_today()
    start = _validate_date(date_from) if date_from else end - timedelta(days=30)
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "date_from must be on or before date_to.")
    scope_ids = allowed_ids
    if employee_id:
        scope_ids = [employee_id] if employee_id in set(allowed_ids) else []
    query: dict[str, Any] = {
        "user_id": {"$in": scope_ids},
        "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    }
    if incident_type:
        if incident_type not in INCIDENT_TYPES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown incident type.")
        query["incident_type"] = _type_query(incident_type)
    counts_query = dict(query)
    if review_status == "pending":
        query["review.decision"] = None
        query["status"] = {"$ne": "active"}
    elif review_status in REVIEW_DECISIONS:
        query["review.decision"] = review_status
    elif review_status == "active":
        query["status"] = "active"
    elif review_status:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown review status.")
    return {"query": query, "counts_query": counts_query, "scope_ids": scope_ids,
            "is_hr_admin": is_hr_admin, "start": start, "end": end}


@router.get("/wfh/incidents")
def list_wfh_incidents(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    incident_type: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    employee_id: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    f = _register_filters(actor, date_from, date_to, incident_type, review_status, employee_id)
    query, counts_query, is_hr_admin, start, end = f["query"], f["counts_query"], f["is_hr_admin"], f["start"], f["end"]
    total = wfh_location_incidents_collection.count_documents(query)
    rows = list(wfh_location_incidents_collection.find(query, {"_id": 0})
                .sort([("started_at", -1)]).skip((page - 1) * page_size).limit(page_size))
    identities = {uid: _employee_identity(uid) for uid in {str(r.get("user_id") or "") for r in rows}}
    counts = {
        "total": wfh_location_incidents_collection.count_documents(counts_query),
        "active": wfh_location_incidents_collection.count_documents({**counts_query, "status": "active"}),
        "pending_review": wfh_location_incidents_collection.count_documents(
            {**counts_query, "status": {"$ne": "active"}, "review.decision": None}),
        "justified": wfh_location_incidents_collection.count_documents({**counts_query, "review.decision": "justified"}),
        "unjustified": wfh_location_incidents_collection.count_documents({**counts_query, "review.decision": "unjustified"}),
    }
    return {
        "items": [_serialize_incident(row, identities) for row in rows],
        "total": total, "page": page, "page_size": page_size,
        "counts": counts, "date_from": start.isoformat(), "date_to": end.isoformat(),
        "can_review": is_hr_admin,
        "types": [{"value": key, "label": INCIDENT_LABELS[key]} for key in INCIDENT_TYPES],
    }


def _load_incident_for(actor: dict[str, Any], incident_id: str) -> tuple[dict[str, Any], bool]:
    incident = wfh_location_incidents_collection.find_one({"incident_id": incident_id})
    if not incident:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Incident was not found.")
    allowed_ids, is_hr_admin = wfh_tracking_scope(actor)
    if str(incident.get("user_id") or "") not in set(allowed_ids):
        # Same answer as a missing incident, so IDs can't be probed.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Incident was not found.")
    return incident, is_hr_admin


class IncidentComment(BaseModel):
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Comment cannot be empty.")
        return value


# --- Employee's own incidents ------------------------------------------------
# The employee sees the facts, the HR decision and its reason, and their own
# explanations. Manager / HR comments stay internal.

def _serialize_own_incident(incident: dict[str, Any]) -> dict[str, Any]:
    item = _serialize_incident(incident, {}, detail=False)
    for key in ("comment_count", "alerted", "department"):
        item.pop(key, None)
    explanations = [c for c in incident.get("comments") or [] if c.get("kind") == "employee_explanation"]
    item["explanations"] = [
        {"text": c.get("text"), "created_at": _wfh_utc_iso(c.get("created_at"))} for c in explanations
    ]
    item["can_explain"] = not (incident.get("review") or {}).get("decision")
    return item


@router.get("/wfh/incidents/mine")
def list_my_wfh_incidents(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    end = _validate_date(date_to) if date_to else company_today()
    start = _validate_date(date_from) if date_from else end - timedelta(days=90)
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "date_from must be on or before date_to.")
    query = {
        "user_id": str(actor["_id"]),
        "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    }
    total = wfh_location_incidents_collection.count_documents(query)
    rows = list(wfh_location_incidents_collection.find(query, {"_id": 0})
                .sort([("started_at", -1)]).skip((page - 1) * page_size).limit(page_size))
    return {
        "items": [_serialize_own_incident(row) for row in rows],
        "total": total, "page": page, "page_size": page_size,
        "date_from": start.isoformat(), "date_to": end.isoformat(),
    }


def _own_incident(actor: dict[str, Any], incident_id: str) -> dict[str, Any]:
    incident = wfh_location_incidents_collection.find_one(
        {"incident_id": incident_id, "user_id": str(actor["_id"])}, {"_id": 0})
    if not incident:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Incident was not found.")
    return incident


@router.post("/wfh/incidents/mine/{incident_id}/explanation", status_code=status.HTTP_201_CREATED)
def add_my_wfh_incident_explanation(
    incident_id: str, payload: IncidentComment, authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    incident = _own_incident(actor, incident_id)
    if (incident.get("review") or {}).get("decision"):
        raise HTTPException(status.HTTP_409_CONFLICT, "HR Admin has already reviewed this incident.")
    if sum(1 for c in incident.get("comments") or [] if c.get("kind") == "employee_explanation") >= 5:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can add at most 5 explanations to one incident.")
    explanation = {
        "kind": "employee_explanation", "author_id": str(actor["_id"]),
        "author_name": actor.get("name") or actor.get("full_name") or "Employee",
        "author_role": actor.get("role") or "",
        "text": payload.text, "created_at": datetime.now(timezone.utc),
    }
    wfh_location_incidents_collection.update_one({"incident_id": incident_id}, {"$push": {"comments": explanation}})
    return _serialize_own_incident(_own_incident(actor, incident_id))


@router.get("/wfh/incidents/{incident_id}")
def get_wfh_incident(incident_id: str, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    incident, is_hr_admin = _load_incident_for(actor, incident_id)
    item = _serialize_incident(incident, {}, detail=True)
    item["can_review"] = (
        is_hr_admin and incident.get("status") != "active"
        and str(incident.get("user_id")) != str(actor["_id"])
    )
    return item


@router.post("/wfh/incidents/{incident_id}/comments", status_code=status.HTTP_201_CREATED)
def add_wfh_incident_comment(incident_id: str, payload: IncidentComment, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    incident, _ = _load_incident_for(actor, incident_id)
    if str(incident.get("user_id")) == str(actor["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot comment on your own incident.")
    comment = {
        "author_id": str(actor["_id"]),
        "author_name": actor.get("name") or actor.get("full_name") or "User",
        "author_role": actor.get("role") or "",
        "text": payload.text, "created_at": datetime.now(timezone.utc),
    }
    wfh_location_incidents_collection.update_one({"incident_id": incident_id}, {"$push": {"comments": comment}})
    return get_wfh_incident(incident_id, authorization)


class IncidentReview(BaseModel):
    decision: Literal["justified", "unjustified"]
    note: str = Field(min_length=3, max_length=1000)

    @field_validator("note")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("Add a short reason (at least 3 characters).")
        return value


@router.post("/wfh/incidents/{incident_id}/review")
def review_wfh_incident(incident_id: str, payload: IncidentReview, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    incident, is_hr_admin = _load_incident_for(actor, incident_id)
    if not is_hr_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only HR Admin can mark an incident justified or unjustified.")
    if str(incident.get("user_id")) == str(actor["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot review your own incident.")
    if incident.get("status") == "active":
        raise HTTPException(status.HTTP_409_CONFLICT, "This incident is still in progress. Review it after it closes.")
    review = {
        "decision": payload.decision, "note": payload.note,
        "reviewed_by": str(actor["_id"]),
        "reviewed_by_name": actor.get("name") or actor.get("full_name") or "HR Admin",
        "reviewed_at": datetime.now(timezone.utc),
    }
    # Earlier decisions stay in review_history so a change of mind is auditable.
    wfh_location_incidents_collection.update_one(
        {"incident_id": incident_id}, {"$set": {"review": review}, "$push": {"review_history": review}},
    )
    previous = (incident.get("review") or {}).get("decision")
    try:
        _notify_employee_of_review(incident, review, len(incident.get("review_history") or []) + 1, previous)
    except Exception:  # The decision is saved; a failed notification must not undo it.
        logger.exception("WFH incident review notification failed incident_id=%s", incident_id)
    return get_wfh_incident(incident_id, authorization)


def _notify_employee_of_review(
    incident: dict[str, Any], review: dict[str, Any], review_number: int, previous_decision: str | None,
) -> None:
    """Tell the employee about HR's decision. Each decision (including a change) is one notification."""
    from app.notifications import create_system_notification
    decision = "Justified" if review["decision"] == "justified" else "Unjustified"
    changed = previous_decision and previous_decision != review["decision"]
    label = INCIDENT_LABELS.get(_type_of(incident), "Location incident")
    title = f"WFH incident decision {'changed' if changed else 'recorded'}: {decision}"
    message = (
        f"HR Admin {'changed the decision on' if changed else 'reviewed'} your WFH location incident "
        f"({label}, {incident.get('attendance_date')}, session {incident.get('session_number') or 1}, "
        f"started {_wfh_ist_timestamp(incident.get('started_at'))}). "
        f"Decision: {decision}. Reason: {review['note']} "
        f"This decision does not change your attendance. You can see the details under My location incidents "
        f"on the WFH Attendance page."
    )
    create_system_notification(
        title=title, message=message, validity=timedelta(days=30),
        event_key=f"wfh-incident-review:{incident['incident_id']}:{review_number}",
        user_ids=[str(incident.get("user_id") or "")],
        action_url="/attendance/wfh-attendance",
    )

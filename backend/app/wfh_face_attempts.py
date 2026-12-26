"""Per-employee record of WFH face verification attempts.

One document per attempt: an employee pressing Continue on the face
verification screen starts one attempt and the client sends the same
``attempt_id`` with every request of it. The server records the failing step
(location, liveness, face match, ...) or the success; the client reports the
steps that never reach the server (GPS, camera, network).

No images or face embeddings are stored: only the step, the message shown,
and the match distances, so HR Admin can see who struggles and why.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.db.mongodb import db
from app.timezone import ORG_TIMEZONE

logger = logging.getLogger(__name__)

wfh_face_attempts_collection = db["wfh_face_attempts"]

RETENTION_DAYS = 180
MAX_CLIENT_EVENTS_PER_DAY = 60
ATTEMPT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
CLIENT_PLATFORMS = {"android-app", "ios-app", "web-mobile", "web-desktop"}
CAPTURE_MODES = {"guided", "timed"}
# Steps the client may report (they never reach the server).
CLIENT_STAGES = {"gps", "camera", "capture", "network", "timeout", "client_error"}
# Every step an attempt can fail at, in the order of the check-in flow.
STAGES = (
    "eligibility",
    "gps",
    "location",
    "camera",
    "capture",
    "network",
    "timeout",
    "challenge_expired",
    "face_not_detected",
    "multiple_faces",
    "liveness",
    "face_match",
    # The face check passed but the punch could not be saved (for example
    # "already checked in").
    "save",
    "server",
    "client_error",
)


def ensure_wfh_face_attempt_indexes() -> None:
    wfh_face_attempts_collection.create_index(
        [("user_id", 1), ("attempt_id", 1)],
        unique=True,
        name="uq_wfh_face_attempt",
    )
    wfh_face_attempts_collection.create_index([("attendance_date", -1), ("user_id", 1)])
    wfh_face_attempts_collection.create_index("expire_at", expireAfterSeconds=0)


def normalize_attempt_id(value: Any) -> str:
    """The client's attempt id, or a new one for older clients."""
    if isinstance(value, str) and ATTEMPT_ID_PATTERN.fullmatch(value):
        return value
    return f"srv-{secrets.token_urlsafe(12)}"


def _platform(value: Any) -> str | None:
    return value if isinstance(value, str) and value in CLIENT_PLATFORMS else None


def _elapsed_ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value < 0:  # NaN or negative
        return None
    return int(min(value, 30 * 60 * 1000))


def record_attempt_event(
    *,
    user: dict[str, Any],
    purpose: str,
    attempt_id: Any,
    result: str,
    stage: str,
    reason: str | None = None,
    metrics: dict[str, Any] | None = None,
    client_elapsed_ms: Any = None,
    client_platform: Any = None,
    capture_mode: Any = None,
    source: str = "server",
    now: datetime | None = None,
) -> None:
    """Add one step outcome to the attempt. Never raises: tracking must not
    break attendance."""
    try:
        now = now or datetime.now(timezone.utc)
        user_id = str(user["_id"])
        attempt = normalize_attempt_id(attempt_id)
        elapsed = _elapsed_ms(client_elapsed_ms)
        started_at = now - timedelta(milliseconds=elapsed) if elapsed is not None else now
        event = {
            "stage": stage if stage in STAGES or stage == "verified" else "server",
            "result": result,
            "reason": (str(reason)[:300] if reason else None),
            "source": source,
            "at": now,
        }
        if metrics:
            event["metrics"] = metrics
        update: dict[str, Any] = {
            "$setOnInsert": {
                "attempt_id": attempt,
                "user_id": user_id,
                "employee_id": user.get("employee_id", ""),
                "purpose": purpose,
                "attendance_date": started_at.astimezone(ORG_TIMEZONE).date().isoformat(),
                "started_at": started_at,
                "expire_at": now + timedelta(days=RETENTION_DAYS),
            },
            "$push": {"events": {"$each": [event], "$slice": -20}},
            "$set": {"updated_at": now},
            "$max": {},
        }
        if elapsed is not None:
            update["$max"]["client_elapsed_ms"] = elapsed
        platform = _platform(client_platform)
        if platform:
            update["$set"]["client_platform"] = platform
        if capture_mode in CAPTURE_MODES:
            update["$set"]["capture_mode"] = capture_mode
        if metrics:
            update["$set"]["face_metrics"] = metrics
        if not update["$max"]:
            del update["$max"]
        # A success is final: a late client failure report for the same
        # attempt must not turn it back into a failure.
        if result == "success":
            update["$set"].update({"result": "success", "failed_stage": None, "reason": None, "completed_at": now})
            wfh_face_attempts_collection.update_one(
                {"user_id": user_id, "attempt_id": attempt}, update, upsert=True
            )
            return
        update["$set"].update({"failed_stage": event["stage"], "reason": event["reason"]})
        filter_ = {"user_id": user_id, "attempt_id": attempt, "result": {"$ne": "success"}}
        update["$set"]["result"] = "failed"
        try:
            wfh_face_attempts_collection.update_one(filter_, update, upsert=True)
        except Exception as exc:  # noqa: BLE001
            # Duplicate key: the attempt already succeeded; keep it a success.
            if "duplicate key" not in str(exc).lower() and "E11000" not in str(exc):
                raise
    except Exception:  # noqa: BLE001 - tracking is best effort
        logger.warning("Could not record a WFH face verification attempt.", exc_info=True)


def client_events_today(user_id: str, today: date) -> int:
    """How many client-reported events the employee has sent today."""
    rows = wfh_face_attempts_collection.aggregate([
        {"$match": {"user_id": user_id, "attendance_date": today.isoformat()}},
        {"$unwind": "$events"},
        {"$match": {"events.source": "client"}},
        {"$count": "n"},
    ])
    for row in rows:
        return int(row.get("n", 0))
    return 0


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    value = _aware(value)
    return value.isoformat() if value else None


def summarize_attempts(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """Group attempts by employee, day and action.

    A "session" is one employee trying to check in (or out) on one day: the
    attempts until the first success, and the minutes from the first
    attempt's start to that success.
    """
    sessions: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for attempt in attempts:
        key = (attempt.get("user_id", ""), attempt.get("attendance_date", ""), attempt.get("purpose", ""))
        sessions.setdefault(key, []).append(attempt)

    employees: dict[str, dict[str, Any]] = {}
    totals = {"attempts": 0, "successes": 0, "failures": 0, "sessions": 0, "first_try": 0, "unresolved": 0}
    total_stages: dict[str, int] = {}
    # Success rate per capture mode, to compare the live face guide with the
    # timed capture. Only attempts that reached the camera have a mode.
    modes: dict[str, dict[str, int]] = {}
    for (user_id, day, purpose), items in sessions.items():
        items.sort(key=lambda item: _aware(item.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc))
        first_success = next((index for index, item in enumerate(items) if item.get("result") == "success"), None)
        tries = items if first_success is None else items[: first_success + 1]
        minutes = None
        if first_success is not None:
            start = _aware(items[0].get("started_at"))
            done = _aware(items[first_success].get("completed_at")) or _aware(items[first_success].get("updated_at"))
            if start and done:
                minutes = round(max(0.0, (done - start).total_seconds()) / 60, 1)

        row = employees.setdefault(user_id, {
            "user_id": user_id,
            "employee_id": items[0].get("employee_id", ""),
            "attempts": 0, "successes": 0, "failures": 0,
            "sessions": 0, "first_try": 0, "unresolved": 0,
            "failed_stages": {}, "platforms": {},
            "max_attempts_in_session": 0, "max_minutes_to_success": None,
            "worst_session": None, "last_attempt_at": None,
        })
        row["sessions"] += 1
        totals["sessions"] += 1
        if first_success == 0:
            row["first_try"] += 1
            totals["first_try"] += 1
        if first_success is None:
            row["unresolved"] += 1
            totals["unresolved"] += 1
        for item in items:
            mode = item.get("capture_mode")
            if mode:
                bucket = modes.setdefault(mode, {"attempts": 0, "successes": 0})
                bucket["attempts"] += 1
                bucket["successes"] += 1 if item.get("result") == "success" else 0
            row["attempts"] += 1
            totals["attempts"] += 1
            platform = item.get("client_platform") or "unknown"
            row["platforms"][platform] = row["platforms"].get(platform, 0) + 1
            if item.get("result") == "success":
                row["successes"] += 1
                totals["successes"] += 1
            else:
                row["failures"] += 1
                totals["failures"] += 1
                stage = item.get("failed_stage") or "unknown"
                row["failed_stages"][stage] = row["failed_stages"].get(stage, 0) + 1
                total_stages[stage] = total_stages.get(stage, 0) + 1
            last = _iso(item.get("updated_at"))
            if last and (row["last_attempt_at"] is None or last > row["last_attempt_at"]):
                row["last_attempt_at"] = last
        if len(tries) > row["max_attempts_in_session"]:
            row["max_attempts_in_session"] = len(tries)
            row["worst_session"] = {
                "attendance_date": day, "purpose": purpose,
                "attempts": len(tries), "succeeded": first_success is not None,
                "minutes_to_success": minutes,
            }
        if minutes is not None and (row["max_minutes_to_success"] is None or minutes > row["max_minutes_to_success"]):
            row["max_minutes_to_success"] = minutes

    rows = list(employees.values())
    for row in rows:
        row["first_try_success_pct"] = round(100 * row["first_try"] / row["sessions"]) if row["sessions"] else None
        row["avg_attempts_per_session"] = round(row["attempts"] / row["sessions"], 1) if row["sessions"] else None
    rows.sort(key=lambda row: (-(row["failures"]), -(row["max_attempts_in_session"])))
    totals["first_try_success_pct"] = round(100 * totals["first_try"] / totals["sessions"]) if totals["sessions"] else None
    totals["failed_stages"] = total_stages
    for bucket in modes.values():
        bucket["success_pct"] = round(100 * bucket["successes"] / bucket["attempts"]) if bucket["attempts"] else None
    totals["capture_modes"] = modes
    return {"summary": totals, "employees": rows}


def attempt_detail(attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        "attempt_id": attempt.get("attempt_id"),
        "purpose": attempt.get("purpose"),
        "attendance_date": attempt.get("attendance_date"),
        "result": attempt.get("result"),
        "failed_stage": attempt.get("failed_stage"),
        "reason": attempt.get("reason"),
        "started_at": _iso(attempt.get("started_at")),
        "updated_at": _iso(attempt.get("updated_at")),
        "client_elapsed_ms": attempt.get("client_elapsed_ms"),
        "client_platform": attempt.get("client_platform"),
        "capture_mode": attempt.get("capture_mode"),
        "face_metrics": attempt.get("face_metrics"),
        "events": [
            {
                "stage": event.get("stage"),
                "result": event.get("result"),
                "reason": event.get("reason"),
                "source": event.get("source"),
                "at": _iso(event.get("at")),
                "metrics": event.get("metrics"),
            }
            for event in attempt.get("events") or []
        ],
    }

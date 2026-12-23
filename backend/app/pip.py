"""Performance Improvement Plans (PIP).

Workflow
    Reporting Manager initiates -> assigned HR Admin reviews -> plan goes live
    (the employee is notified and may acknowledge) -> manager check-ins ->
    manager recommends an outcome on or after the end date -> HR Admin closes.

Rules
    * Only the employee's assigned HR Admin approves; when that HR Admin starts
      the plan themselves it goes live immediately.
    * Durations are 30, 60 or 90 days, counted from the go-live date (IST).
    * Acknowledgement never blocks the plan: after ACK_GRACE_DAYS without a
      response the plan is marked "not acknowledged"; a late acknowledgement is
      still accepted.
    * Goals are locked once the plan is live. Every action is appended to an
      audit trail.
    * Confidential: only the employee (once live), the initiator, the managing
      Reporting Manager, the assigned HR Admin and the assigned HOD can see it.
    * At final review the HR Admin may extend a plan once, by up to 30 days.
    * Attendance is attached as evidence only (a 90-day baseline when the plan
      starts and a during-plan summary at final review). Nothing here ever
      starts a plan automatically.
    * Reminders: check-ins overdue (14 days), plan past its end date, plan not
      acknowledged, final review waiting on HR Admin.
"""

from __future__ import annotations

import inspect
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.attendance import record_effective_status
from app.db.mongodb import db
from app.notifications import create_system_notification
from app.reporting_manager import _current_user, _stored_reporting_manager_id, _team_member_for_manager
from app.timezone import ORG_TIMEZONE

logger = logging.getLogger(__name__)

# Older versions of the notification service cannot store a link; notify without one there.
_NOTIFICATIONS_SUPPORT_LINKS = "action_url" in inspect.signature(create_system_notification).parameters

router = APIRouter(prefix="/api/pip", tags=["Performance Improvement Plans"])

pip_collection = db["pip_plans"]
pip_sequences_collection = db["pip_sequences"]
users_collection = db["users"]
employee_details_collection = db["employee_details"]
attendance_collection = db["attendance"]

HR_ADMIN_ROLE = "hr admin"
ALLOWED_DURATIONS = (30, 60, 90)
ACK_GRACE_DAYS = 3
NOTIFICATION_VALIDITY = timedelta(days=14)
ACTION_URL = "/performance-plans"
MAX_EXTENSION_DAYS = 30
CHECK_IN_INTERVAL_DAYS = 14
EVIDENCE_WINDOW_DAYS = 90
FINAL_REVIEW_REMINDER_DAYS = 3
ENDING_SOON_DAYS = 7

# Statuses
PENDING_HR_REVIEW = "pending_hr_review"
CHANGES_REQUESTED = "changes_requested"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
ACTIVE = "active"
PENDING_FINAL_REVIEW = "pending_final_review"
CLOSED = "closed"

OPEN_STATUSES = (PENDING_HR_REVIEW, CHANGES_REQUESTED, ACTIVE, PENDING_FINAL_REVIEW)
# The employee sees a plan only once HR has issued it.
EMPLOYEE_VISIBLE_STATUSES = (ACTIVE, PENDING_FINAL_REVIEW, CLOSED)
CHECK_IN_STATUSES = (ACTIVE,)

Rating = Literal["on_track", "at_risk", "off_track"]
Outcome = Literal["successful", "not_met"]
Recommendation = Literal["successful", "not_met", "extend"]


def company_now() -> datetime:
    """Current UTC time; patched in tests."""
    return datetime.now(timezone.utc)


def _today() -> date:
    return company_now().astimezone(ORG_TIMEZONE).date()


def ensure_pip_indexes() -> None:
    pip_collection.create_index([("pip_id", ASCENDING)], unique=True, name="pip_id_unique")
    # `open_for` holds the employee id while a plan is open, so at most one
    # open plan per employee, even under concurrent requests.
    pip_collection.create_index(
        [("open_for", ASCENDING)], unique=True, name="one_open_pip_per_employee",
        partialFilterExpression={"open_for": {"$type": "string"}},
    )
    for field in ("employee_id", "initiator_id", "manager_id", "hr_admin_id", "hod_id"):
        pip_collection.create_index([(field, ASCENDING), ("created_at", ASCENDING)])
    pip_collection.create_index([("status", ASCENDING), ("acknowledgement.due_at", ASCENDING)])


# ============================================================
# MODELS
# ============================================================

def _clean(value: str) -> str:
    value = str(value).strip()
    if not value:
        raise ValueError("must not be blank")
    return value


class GoalPayload(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    measure: str = Field(min_length=1, max_length=500)
    target: str = Field(min_length=1, max_length=300)

    @field_validator("title", "measure", "target")
    @classmethod
    def _text(cls, value: str) -> str:
        return _clean(value)


class PipCreatePayload(BaseModel):
    employee_id: str = Field(min_length=1)
    reason: str = Field(min_length=10, max_length=3000)
    duration_days: int
    goals: list[GoalPayload] = Field(min_length=2, max_length=5)
    support: str | None = Field(default=None, max_length=2000)
    include_attendance_evidence: bool = True

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str) -> str:
        return _clean(value)

    @field_validator("support")
    @classmethod
    def clean_support(cls, value: str | None) -> str | None:
        return value.strip() or None if value else None

    @field_validator("duration_days")
    @classmethod
    def valid_duration(cls, value: int) -> int:
        if value not in ALLOWED_DURATIONS:
            raise ValueError("Duration must be 30, 60 or 90 days")
        return value


class PipUpdatePayload(BaseModel):
    reason: str = Field(min_length=10, max_length=3000)
    duration_days: int
    goals: list[GoalPayload] = Field(min_length=2, max_length=5)
    support: str | None = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        return _clean(value)

    @field_validator("support")
    @classmethod
    def _support(cls, value: str | None) -> str | None:
        return value.strip() or None if value else None

    @field_validator("duration_days")
    @classmethod
    def _duration(cls, value: int) -> int:
        if value not in ALLOWED_DURATIONS:
            raise ValueError("Duration must be 30, 60 or 90 days")
        return value


class ReviewPayload(BaseModel):
    decision: Literal["approve", "reject", "request_changes"]
    comment: str | None = Field(default=None, max_length=2000)


class CommentPayload(BaseModel):
    comment: str | None = Field(default=None, max_length=2000)


class GoalRating(BaseModel):
    goal_id: str = Field(min_length=1)
    rating: Rating


class CheckInPayload(BaseModel):
    ratings: list[GoalRating] = Field(min_length=1)
    note: str = Field(min_length=1, max_length=3000)

    @field_validator("note")
    @classmethod
    def _note(cls, value: str) -> str:
        return _clean(value)


class ResponsePayload(BaseModel):
    response: str = Field(min_length=1, max_length=3000)

    @field_validator("response")
    @classmethod
    def _response(cls, value: str) -> str:
        return _clean(value)


class RecommendPayload(BaseModel):
    outcome: Recommendation
    summary: str = Field(min_length=1, max_length=3000)

    @field_validator("summary")
    @classmethod
    def _summary(cls, value: str) -> str:
        return _clean(value)


class ClosePayload(BaseModel):
    outcome: Outcome
    comment: str | None = Field(default=None, max_length=2000)


class ExtendPayload(BaseModel):
    days: int = Field(ge=1, le=MAX_EXTENSION_DAYS)
    comment: str = Field(min_length=1, max_length=2000)

    @field_validator("comment")
    @classmethod
    def _comment(cls, value: str) -> str:
        return _clean(value)


# ============================================================
# HELPERS
# ============================================================

def _uid(user: dict[str, Any]) -> str:
    return str(user["_id"])


def _role(user: dict[str, Any] | None) -> str:
    return str((user or {}).get("role", "")).strip().casefold()


def _user(user_id: str | None) -> dict[str, Any] | None:
    if not user_id or not ObjectId.is_valid(str(user_id)):
        return None
    return users_collection.find_one({"_id": ObjectId(str(user_id))})


def _summary(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user:
        return None
    return {
        "id": str(user["_id"]),
        "name": user.get("name"),
        "employee_id": user.get("employee_id"),
        "role": user.get("role"),
    }


def _next_pip_id() -> str:
    sequence = pip_sequences_collection.find_one_and_update(
        {"_id": "pip"}, {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER,
    )
    return f"PIP-{int(sequence['value']):04d}"


def _event(action: str, actor: dict[str, Any] | None, comment: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "action": action,
        "by": _uid(actor) if actor else "system",
        "by_name": actor.get("name") if actor else "HRMS",
        "at": company_now(),
        "comment": comment or None,
        **extra,
    }


def _utc(value: Any) -> Any:
    """MongoDB returns naive UTC datetimes; mark them as UTC (recursively) before they leave the API."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, dict):
        return {key: _utc(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_utc(item) for item in value]
    return value


def _goals(payload_goals: list[GoalPayload]) -> list[dict[str, Any]]:
    return [{"goal_id": uuid4().hex[:12], **goal.model_dump()} for goal in payload_goals]


def _notify(plan: dict[str, Any], event: str, title: str, message: str, recipients: list[str | None],
            event_key: str | None = None) -> bool:
    """Notify only plan participants. A notification failure never undoes the workflow step."""
    user_ids = [value for value in dict.fromkeys(recipients) if value]
    if not user_ids:
        return False
    try:
        create_system_notification(
            title=title,
            message=message,
            validity=NOTIFICATION_VALIDITY,
            event_key=event_key or f"pip:{plan['pip_id']}:{event}:{len(plan.get('history') or [])}",
            user_ids=user_ids,
            **({"action_url": ACTION_URL} if _NOTIFICATIONS_SUPPORT_LINKS else {}),
        )
        return True
    except Exception:  # pragma: no cover - logged, not fatal
        logger.exception("PIP notification failed for %s (%s)", plan.get("pip_id"), event)
        return False


def _department(user: dict[str, Any]) -> str:
    details = employee_details_collection.find_one({"user_id": _uid(user)}, {"department": 1}) or {}
    return str(details.get("department") or user.get("department") or "").strip() or "Unassigned"


ATTENDANCE_BUCKETS = {
    "present": "present", "half-day present": "half_day", "absent": "absent",
    # A Permission is a short absence inside a working day: the employee attended.
    "permission": "present",
    "leave": "leave", "medical leave": "leave", "casual leave (cl)": "leave", "medical leave (ml)": "leave",
    "attendance issue": "attendance_issue", "not marked": "not_marked",
    "weekly off": "non_working", "holiday": "non_working", "not applicable": "non_working",
}


def attendance_summary(user_id: str, start: date, end: date) -> dict[str, Any]:
    """Count attendance days by status for evidence. Uses the same effective status as attendance views."""
    by_day: dict[str, dict[str, Any]] = {}
    for record in attendance_collection.find(
        {"user_id": user_id, "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()}}
    ).sort("updated_at", ASCENDING):
        by_day[str(record.get("attendance_date"))[:10]] = record
    counts = {key: 0 for key in ("present", "half_day", "absent", "leave", "attendance_issue", "not_marked", "non_working", "other")}
    for record in by_day.values():
        try:
            status = record_effective_status(record)
        except Exception:  # never let one odd record break the snapshot
            status = str(record.get("status") or "")
        counts[ATTENDANCE_BUCKETS.get(status.strip().casefold(), "other")] += 1
    working = sum(value for key, value in counts.items() if key not in ("non_working", "other"))
    attended = counts["present"] + counts["half_day"] * 0.5
    return {
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "days_recorded": len(by_day),
        "counts": counts,
        "attendance_rate": round(attended * 100 / working, 1) if working else None,
        "captured_at": company_now(),
    }


def _direct_report_ids(manager_ids: list[str]) -> set[str]:
    found = {
        str(item["_id"])
        for item in users_collection.find(
            {"reporting_manager_id": {"$in": manager_ids}, "is_active": True}, {"_id": 1}
        )
    }
    found.update(
        str(item.get("user_id"))
        for item in employee_details_collection.find(
            {"reporting_manager_id": {"$in": manager_ids}}, {"user_id": 1}
        )
        if item.get("user_id")
    )
    return found


def _team_ids(manager_id: str) -> set[str]:
    """All active people whose reporting chain leads to this manager."""
    team: set[str] = set()
    frontier = [manager_id]
    for _ in range(100):
        nxt = _direct_report_ids(frontier) - team - {manager_id}
        if not nxt:
            break
        team |= nxt
        frontier = list(nxt)
    if not team:
        return team
    active = users_collection.find(
        {"_id": {"$in": [ObjectId(v) for v in team if ObjectId.is_valid(v)]}, "is_active": True}, {"_id": 1}
    )
    return {str(item["_id"]) for item in active}


def _can_initiate_for(actor: dict[str, Any], employee: dict[str, Any]) -> bool:
    actor_id = _uid(actor)
    if _uid(employee) == actor_id:
        return False
    if str(employee.get("hr_admin_id") or "") == actor_id and _role(actor) == HR_ADMIN_ROLE:
        return True
    return _team_member_for_manager(actor, _uid(employee)) is not None


def _viewer_roles(plan: dict[str, Any], user_id: str) -> set[str]:
    roles = set()
    if plan.get("employee_id") == user_id:
        # The employee never holds a managing role on their own plan, whatever the stored ids say.
        if plan.get("status") in EMPLOYEE_VISIBLE_STATUSES:
            roles.add("employee")
        return roles
    if plan.get("manager_id") == user_id:
        roles.add("manager")
    if plan.get("hr_admin_id") == user_id:
        roles.add("hr_admin")
    if plan.get("hod_id") == user_id:
        roles.add("hod")
    # Fix 6: once a plan is issued, the person who started it keeps access only while they
    # still manage it; before that they need it to edit or withdraw.
    if plan.get("initiator_id") == user_id and (
        plan.get("status") in (PENDING_HR_REVIEW, CHANGES_REQUESTED) or roles & {"manager", "hr_admin"}
    ):
        roles.add("initiator")
    return roles


def _load(plan_id: str, actor: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    if not ObjectId.is_valid(plan_id):
        raise HTTPException(status_code=404, detail="Performance plan not found")
    # Every action sees current assignments and acknowledgement status.
    _refresh()
    plan = pip_collection.find_one({"_id": ObjectId(plan_id)})
    roles = _viewer_roles(plan, _uid(actor)) if plan else set()
    # Not found and not allowed look the same, so a plan's existence stays private.
    if not plan or not roles:
        raise HTTPException(status_code=404, detail="Performance plan not found")
    return plan, roles


def _require(roles: set[str], *allowed: str, detail: str) -> None:
    if not roles.intersection(allowed):
        raise HTTPException(status_code=403, detail=detail)


def _transition(plan: dict[str, Any], from_statuses: tuple[str, ...], update: dict[str, Any],
                extra_filter: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply an update only if the plan is still in an expected status."""
    result = pip_collection.find_one_and_update(
        {"_id": plan["_id"], "status": {"$in": list(from_statuses)}, **(extra_filter or {})},
        update,
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        raise HTTPException(status_code=409, detail="This performance plan was changed by someone else. Refresh and try again.")
    return result


def _valid_assignee(user_id: str | None, employee_id: str, role: str | None = None) -> str | None:
    user = _user(user_id)
    if not user or not user.get("is_active") or _uid(user) == employee_id:
        return None
    if role and _role(user) != role:
        return None
    return _uid(user)


def sync_open_plan_assignments() -> int:
    """Move open plans to the employee's current HR Admin, HOD and Reporting Manager.

    Plans store who manages them; without this a reassigned HR Admin could not act on an
    open plan and the previous one would keep access to it. Closed plans keep their record.
    """
    changed = 0
    for plan in pip_collection.find({"open_for": {"$type": "string"}}, {"history": 0, "check_ins": 0}):
        employee = _user(plan["employee_id"])
        if not employee:
            continue
        employee_id = plan["employee_id"]
        updates: dict[str, Any] = {}
        # Keep the current HR Admin if the employee has none (someone must be able to close the plan).
        hr_admin_id = _valid_assignee(employee.get("hr_admin_id"), employee_id, HR_ADMIN_ROLE)
        if hr_admin_id and hr_admin_id != plan.get("hr_admin_id"):
            updates["hr_admin_id"] = hr_admin_id
        hod_id = _valid_assignee(employee.get("hod_id"), employee_id)
        if hod_id != plan.get("hod_id"):
            updates["hod_id"] = hod_id
        current_rm = _valid_assignee(_stored_reporting_manager_id(employee), employee_id)
        if "reporting_manager_snapshot" not in plan:
            updates["reporting_manager_snapshot"] = current_rm
        elif current_rm != plan.get("reporting_manager_snapshot"):
            # The employee moved to another Reporting Manager: the new one manages the plan.
            updates["reporting_manager_snapshot"] = current_rm
            if current_rm:
                updates["manager_id"] = current_rm
        if not updates:
            continue
        visible = {key: value for key, value in updates.items() if key != "reporting_manager_snapshot"}
        update: dict[str, Any] = {"$set": {**updates, "updated_at": company_now()}}
        if visible:
            update["$push"] = {"history": _event("reassigned", None, "Assignments updated to match the employee's record", **visible)}
        result = pip_collection.find_one_and_update(
            {"_id": plan["_id"], "open_for": {"$type": "string"}}, update, return_document=ReturnDocument.AFTER,
        )
        if result and visible:
            changed += 1
            _notify(result, "reassigned", "Performance Improvement Plan assigned to you",
                    f"{result['pip_id']} is now assigned to you after a change in the employee's assignments.",
                    [visible.get("hr_admin_id"), visible.get("manager_id")])
    return changed


def _refresh() -> None:
    sync_open_plan_assignments()
    sweep_unacknowledged_plans()


def sweep_unacknowledged_plans() -> int:
    """Mark live plans the employee has not acknowledged within the grace period."""
    now = company_now()
    result = pip_collection.update_many(
        {"status": ACTIVE, "acknowledgement.status": "pending", "acknowledgement.due_at": {"$lte": now}},
        {
            "$set": {"acknowledgement.status": "not_acknowledged", "acknowledgement.marked_at": now, "updated_at": now},
            "$push": {"history": _event("marked_not_acknowledged", None, f"No acknowledgement within {ACK_GRACE_DAYS} days")},
        },
    )
    return result.modified_count


def _go_live_fields(duration_days: int) -> dict[str, Any]:
    start = _today()
    now = company_now()
    return {
        "status": ACTIVE,
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=duration_days - 1)).isoformat(),
        "goals_locked": True,
        "acknowledgement": {
            "status": "pending",
            "due_at": now + timedelta(days=ACK_GRACE_DAYS),
            "acknowledged_at": None,
            "comment": None,
            "late": False,
        },
    }


def _notify_live(plan: dict[str, Any]) -> None:
    _notify(
        plan, "issued", "Performance Improvement Plan issued",
        f"A Performance Improvement Plan ({plan['pip_id']}) has been shared with you for "
        f"{plan['start_date']} to {plan['end_date']}. Please review and acknowledge it.",
        [plan["employee_id"]],
    )
    _notify(
        plan, "issued-team", "Performance Improvement Plan is live",
        f"{plan['pip_id']} is now active until {plan['end_date']}.",
        [plan.get("initiator_id"), plan.get("manager_id"), plan.get("hod_id")],
    )


# ============================================================
# SERIALIZER
# ============================================================

def _serialize(plan: dict[str, Any], roles: set[str], people: dict[str, dict[str, Any]] | None = None, detail: bool = True) -> dict[str, Any]:
    people = people or {}

    def person(user_id: str | None):
        if not user_id:
            return None
        if user_id not in people:
            people[user_id] = _summary(_user(user_id))
        return people[user_id]

    is_employee_only = roles == {"employee"}
    today = _today().isoformat()
    data: dict[str, Any] = {
        "id": str(plan["_id"]),
        "pip_id": plan["pip_id"],
        "status": plan["status"],
        "employee": person(plan.get("employee_id")),
        "initiator": person(plan.get("initiator_id")),
        "manager": person(plan.get("manager_id")),
        "hr_admin": person(plan.get("hr_admin_id")),
        "hod": person(plan.get("hod_id")),
        "duration_days": plan.get("duration_days"),
        "start_date": plan.get("start_date"),
        "end_date": plan.get("end_date"),
        "acknowledgement": plan.get("acknowledgement"),
        "outcome": plan.get("outcome"),
        "extension": plan.get("extension"),
        "department": plan.get("department"),
        "check_in_count": len(plan.get("check_ins") or []),
        "last_check_in_date": ((plan.get("check_ins") or [{}])[-1] or {}).get("date"),
        "created_at": plan.get("created_at"),
        "updated_at": plan.get("updated_at"),
        "viewer_roles": sorted(roles),
    }
    if not detail:
        return _utc(data)

    status = plan["status"]
    manages = bool(roles & {"manager", "hr_admin"})
    data.update({
        "reason": plan.get("reason"),
        "support": plan.get("support"),
        "goals": plan.get("goals") or [],
        "goals_locked": bool(plan.get("goals_locked")),
        "check_ins": [
            {**check_in, "by": person(check_in.get("by"))} for check_in in (plan.get("check_ins") or [])
        ],
        "recommendation": plan.get("recommendation"),
        "evidence": plan.get("evidence") or {},
        # HR review notes are between the manager and HR; the employee does not see them.
        "review": None if is_employee_only else plan.get("review"),
        "history": [
            event for event in (plan.get("history") or [])
            if not is_employee_only or event.get("action") not in {"submitted", "resubmitted", "changes_requested", "rejected"}
        ],
        "actions": {
            "can_edit": "initiator" in roles and status == CHANGES_REQUESTED,
            "can_withdraw": "initiator" in roles and status in (PENDING_HR_REVIEW, CHANGES_REQUESTED),
            "can_review": "hr_admin" in roles and status == PENDING_HR_REVIEW,
            "can_acknowledge": "employee" in roles and status in (ACTIVE, PENDING_FINAL_REVIEW)
                and (plan.get("acknowledgement") or {}).get("status") != "acknowledged",
            "can_check_in": manages and status in CHECK_IN_STATUSES,
            "can_respond": "employee" in roles and status in (ACTIVE, PENDING_FINAL_REVIEW),
            "can_recommend": manages and status == ACTIVE and bool(plan.get("end_date")) and today >= plan["end_date"],
            "can_close": "hr_admin" in roles and status == PENDING_FINAL_REVIEW,
            "can_extend": "hr_admin" in roles and status == PENDING_FINAL_REVIEW and not plan.get("extension"),
            "max_extension_days": MAX_EXTENSION_DAYS,
            "can_download_pdf": status in (ACTIVE, PENDING_FINAL_REVIEW, CLOSED),
        },
    })
    return _utc(data)


# ============================================================
# ROUTES
# ============================================================

@router.get("/context")
def pip_context(authorization: str | None = Header(default=None)):
    """What the signed-in user can do with PIPs, for the frontend tabs."""
    actor = _current_user(authorization)
    actor_id = _uid(actor)
    # Candidates from either manager field, kept only if the authoritative chain check agrees.
    eligible_ids = {member_id for member_id in _team_ids(actor_id) if _team_member_for_manager(actor, member_id)}
    if _role(actor) == HR_ADMIN_ROLE:
        eligible_ids |= {
            str(item["_id"]) for item in users_collection.find({"hr_admin_id": actor_id, "is_active": True}, {"_id": 1})
        }
    eligible_ids.discard(actor_id)
    open_ids = {
        item["open_for"] for item in pip_collection.find({"open_for": {"$in": list(eligible_ids)}}, {"open_for": 1})
    }
    eligible = []
    for user in users_collection.find(
        {"_id": {"$in": [ObjectId(v) for v in eligible_ids]}, "is_active": True}
    ).sort("name", ASCENDING):
        eligible.append({
            **_summary(user),
            "has_open_pip": str(user["_id"]) in open_ids,
            "has_hr_admin": bool(user.get("hr_admin_id")),
        })
    return {
        "can_initiate": bool(eligible),
        "eligible_employees": eligible,
        "has_own_pip": pip_collection.count_documents(
            {"employee_id": actor_id, "status": {"$in": list(EMPLOYEE_VISIBLE_STATUSES)}}, limit=1) > 0,
        "manages_pips": pip_collection.count_documents(
            {"$or": [{"initiator_id": actor_id}, {"manager_id": actor_id}]}, limit=1) > 0,
        "is_hr_reviewer": _role(actor) == HR_ADMIN_ROLE or pip_collection.count_documents(
            {"$or": [{"hr_admin_id": actor_id}, {"hod_id": actor_id}]}, limit=1) > 0,
        "allowed_durations": list(ALLOWED_DURATIONS),
    }


@router.get("")
def list_pips(
    scope: Literal["my", "team", "hr"] = Query(default="my"),
    status: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    _refresh()
    actor_id = _uid(actor)
    if scope == "my":
        query: dict[str, Any] = {"employee_id": actor_id, "status": {"$in": list(EMPLOYEE_VISIBLE_STATUSES)}}
    elif scope == "team":
        query = {"$or": [{"initiator_id": actor_id}, {"manager_id": actor_id}]}
    else:
        query = {"$or": [{"hr_admin_id": actor_id}, {"hod_id": actor_id}]}
    if status:
        if scope == "my" and status not in EMPLOYEE_VISIBLE_STATUSES:
            return {"items": []}
        query = {"$and": [query, {"status": status}]}
    people: dict[str, dict[str, Any]] = {}
    items = []
    for plan in pip_collection.find(query, {"history": 0}).sort("created_at", -1).limit(500):
        roles = _viewer_roles(plan, actor_id)
        if roles:
            items.append(_serialize(plan, roles, people, detail=False))
    return {"items": items}


def _attention(plan: dict[str, Any], today: date) -> list[str]:
    flags = []
    status = plan["status"]
    if status == PENDING_HR_REVIEW:
        flags.append("awaiting_hr_review")
    if status == PENDING_FINAL_REVIEW:
        flags.append("awaiting_final_review")
    if status == ACTIVE:
        ack = (plan.get("acknowledgement") or {}).get("status")
        if ack == "not_acknowledged":
            flags.append("not_acknowledged")
        last = ((plan.get("check_ins") or [{}])[-1] or {}).get("date") or plan.get("start_date")
        if last and (today - date.fromisoformat(last)).days >= CHECK_IN_INTERVAL_DAYS:
            flags.append("check_in_overdue")
        if plan.get("end_date"):
            days_left = (date.fromisoformat(plan["end_date"]) - today).days
            if days_left < 0:
                flags.append("past_end_date")
            elif days_left <= ENDING_SOON_DAYS:
                flags.append("ending_soon")
    return flags


@router.get("/dashboard")
def pip_dashboard(authorization: str | None = Header(default=None)):
    """Summary for the HR Admin / HOD of the plans assigned to them."""
    actor = _current_user(authorization)
    actor_id = _uid(actor)
    _refresh()
    plans = list(pip_collection.find({"$or": [{"hr_admin_id": actor_id}, {"hod_id": actor_id}]}, {"history": 0}))
    if not plans and _role(actor) != HR_ADMIN_ROLE:
        raise HTTPException(status_code=403, detail="Only the assigned HR Admin or HOD can view the PIP dashboard")
    today = _today()
    by_status: dict[str, int] = {}
    departments: dict[str, dict[str, int]] = {}
    attention = []
    outcomes = {"successful": 0, "not_met": 0}
    people: dict[str, dict[str, Any]] = {}
    for plan in plans:
        status = plan["status"]
        by_status[status] = by_status.get(status, 0) + 1
        department = plan.get("department") or "Unassigned"
        bucket = departments.setdefault(department, {"open": 0, "active": 0, "closed_successful": 0, "closed_not_met": 0})
        if plan.get("open_for"):
            bucket["open"] += 1
        if status == ACTIVE:
            bucket["active"] += 1
        if status == CLOSED:
            result = (plan.get("outcome") or {}).get("result")
            if result in outcomes:
                outcomes[result] += 1
                bucket[f"closed_{result}"] += 1
        flags = _attention(plan, today)
        if flags:
            attention.append({**_serialize(plan, _viewer_roles(plan, actor_id), people, detail=False), "flags": flags})
    closed = outcomes["successful"] + outcomes["not_met"]
    return {
        "totals": {
            "open": sum(1 for plan in plans if plan.get("open_for")),
            "active": by_status.get(ACTIVE, 0),
            "by_status": by_status,
            "outcomes": outcomes,
            "success_rate": round(outcomes["successful"] * 100 / closed, 1) if closed else None,
        },
        "departments": [
            {"department": name, **values}
            for name, values in sorted(departments.items(), key=lambda item: (-item[1]["open"], item[0]))
        ],
        "attention": sorted(attention, key=lambda item: item.get("end_date") or "9999"),
    }


@router.get("/{plan_id}")
def get_pip(plan_id: str, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    _refresh()
    plan, roles = _load(plan_id, actor)
    return _serialize(plan, roles)


@router.post("", status_code=201)
def create_pip(payload: PipCreatePayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    employee = _user(payload.employee_id)
    if not employee or not employee.get("is_active"):
        raise HTTPException(status_code=404, detail="Active employee not found")
    if not _can_initiate_for(actor, employee):
        raise HTTPException(status_code=403, detail="Only the employee's Reporting Manager or assigned HR Admin can start a Performance Improvement Plan")

    hr_admin_id = str(employee.get("hr_admin_id") or "")
    hr_admin = _user(hr_admin_id) if hr_admin_id != _uid(employee) else None
    if not hr_admin or not hr_admin.get("is_active") or _role(hr_admin) != HR_ADMIN_ROLE:
        raise HTTPException(status_code=400, detail="Assign an active HR Admin to this employee before starting a Performance Improvement Plan")

    actor_id = _uid(actor)
    employee_id = _uid(employee)
    self_approved = actor_id == hr_admin_id
    if self_approved:
        manager_id = _valid_assignee(_stored_reporting_manager_id(employee), employee_id)
    else:
        manager_id = actor_id
    hod_id = _valid_assignee(employee.get("hod_id"), employee_id)

    now = company_now()
    evidence: dict[str, Any] = {}
    if payload.include_attendance_evidence:
        today = _today()
        evidence["attendance_baseline"] = attendance_summary(
            employee_id, today - timedelta(days=EVIDENCE_WINDOW_DAYS), today - timedelta(days=1))
    document: dict[str, Any] = {
        "pip_id": _next_pip_id(),
        "employee_id": employee_id,
        "initiator_id": actor_id,
        "manager_id": manager_id,
        "hr_admin_id": hr_admin_id,
        "hod_id": hod_id,
        "department": _department(employee),
        "reporting_manager_snapshot": _valid_assignee(_stored_reporting_manager_id(employee), employee_id),
        "reason": payload.reason,
        "support": payload.support,
        "duration_days": payload.duration_days,
        "goals": _goals(payload.goals),
        "goals_locked": False,
        "check_ins": [],
        "status": PENDING_HR_REVIEW,
        "open_for": employee_id,
        "start_date": None,
        "end_date": None,
        "acknowledgement": None,
        "review": None,
        "recommendation": None,
        "outcome": None,
        "extension": None,
        "evidence": evidence,
        "reminder_keys": [],
        "created_at": now,
        "updated_at": now,
        "history": [_event("submitted", actor)],
    }
    if self_approved:
        document.update(_go_live_fields(payload.duration_days))
        document["review"] = {"decision": "approve", "by": actor_id, "at": now, "comment": "Started by the assigned HR Admin"}
        document["history"] = [_event("created_and_issued", actor)]
    try:
        document["_id"] = pip_collection.insert_one(document).inserted_id
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="This employee already has an open Performance Improvement Plan")

    if self_approved:
        _notify_live(document)
    else:
        _notify(
            document, "submitted", "Performance Improvement Plan awaiting review",
            f"{actor.get('name') or 'A manager'} submitted {document['pip_id']} for {employee.get('name') or 'an employee'}. Your review is needed.",
            [hr_admin_id],
        )
    return _serialize(document, _viewer_roles(document, actor_id))


@router.put("/{plan_id}")
def update_pip(plan_id: str, payload: PipUpdatePayload, authorization: str | None = Header(default=None)):
    """Edit and resubmit a plan HR sent back for changes."""
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "initiator", detail="Only the person who started this plan can edit it")
    if plan["status"] != CHANGES_REQUESTED:
        raise HTTPException(status_code=409, detail="A plan can be edited only after HR Admin requests changes")
    updated = _transition(plan, (CHANGES_REQUESTED,), {
        "$set": {
            "reason": payload.reason,
            "support": payload.support,
            "duration_days": payload.duration_days,
            "goals": _goals(payload.goals),
            "status": PENDING_HR_REVIEW,
            "updated_at": company_now(),
        },
        "$push": {"history": _event("resubmitted", actor)},
    })
    _notify(updated, "resubmitted", "Performance Improvement Plan resubmitted",
            f"{updated['pip_id']} was updated and is ready for your review.", [updated["hr_admin_id"]])
    return _serialize(updated, roles)


@router.post("/{plan_id}/withdraw")
def withdraw_pip(plan_id: str, payload: CommentPayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "initiator", detail="Only the person who started this plan can withdraw it")
    updated = _transition(plan, (PENDING_HR_REVIEW, CHANGES_REQUESTED), {
        "$set": {"status": WITHDRAWN, "updated_at": company_now()},
        "$unset": {"open_for": ""},
        "$push": {"history": _event("withdrawn", actor, payload.comment)},
    })
    return _serialize(updated, roles)


@router.post("/{plan_id}/review")
def review_pip(plan_id: str, payload: ReviewPayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "hr_admin", detail="Only the assigned HR Admin can review this plan")
    comment = (payload.comment or "").strip() or None
    if payload.decision != "approve" and not comment:
        raise HTTPException(status_code=400, detail="Add a comment explaining the decision")
    now = company_now()
    review = {"decision": payload.decision, "by": _uid(actor), "at": now, "comment": comment}
    if payload.decision == "approve":
        update = {"$set": {**_go_live_fields(plan["duration_days"]), "review": review, "updated_at": now},
                  "$push": {"history": _event("approved_and_issued", actor, comment)}}
    elif payload.decision == "reject":
        update = {"$set": {"status": REJECTED, "review": review, "updated_at": now}, "$unset": {"open_for": ""},
                  "$push": {"history": _event("rejected", actor, comment)}}
    else:
        update = {"$set": {"status": CHANGES_REQUESTED, "review": review, "updated_at": now},
                  "$push": {"history": _event("changes_requested", actor, comment)}}
    updated = _transition(plan, (PENDING_HR_REVIEW,), update)

    if payload.decision == "approve":
        _notify_live(updated)
    else:
        label = "rejected" if payload.decision == "reject" else "sent back for changes"
        _notify(updated, payload.decision, f"Performance Improvement Plan {label}",
                f"HR Admin {label} {updated['pip_id']}: {comment}", [updated["initiator_id"]])
    return _serialize(updated, roles)


@router.post("/{plan_id}/acknowledge")
def acknowledge_pip(plan_id: str, payload: CommentPayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    sweep_unacknowledged_plans()
    plan, roles = _load(plan_id, actor)
    _require(roles, "employee", detail="Only the employee can acknowledge this plan")
    ack = plan.get("acknowledgement") or {}
    if ack.get("status") == "acknowledged":
        raise HTTPException(status_code=409, detail="You have already acknowledged this plan")
    now = company_now()
    comment = (payload.comment or "").strip() or None
    updated = _transition(plan, (ACTIVE, PENDING_FINAL_REVIEW), {
        "$set": {
            "acknowledgement.status": "acknowledged",
            "acknowledgement.acknowledged_at": now,
            "acknowledgement.comment": comment,
            "acknowledgement.late": ack.get("status") == "not_acknowledged",
            "updated_at": now,
        },
        "$push": {"history": _event("acknowledged", actor, comment)},
    }, extra_filter={"acknowledgement.status": {"$ne": "acknowledged"}})
    _notify(updated, "acknowledged", "Performance Improvement Plan acknowledged",
            f"{actor.get('name') or 'The employee'} acknowledged {updated['pip_id']}.",
            [updated.get("manager_id"), updated["hr_admin_id"]])
    return _serialize(updated, roles)


@router.post("/{plan_id}/check-ins", status_code=201)
def add_check_in(plan_id: str, payload: CheckInPayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "manager", "hr_admin", detail="Only the managing Reporting Manager or HR Admin can record check-ins")
    goal_ids = {goal["goal_id"] for goal in plan.get("goals") or []}
    ratings = {rating.goal_id: rating.rating for rating in payload.ratings}
    if set(ratings) != goal_ids or len(payload.ratings) != len(goal_ids):
        raise HTTPException(status_code=400, detail="Rate every goal exactly once")
    check_in = {
        "check_in_id": uuid4().hex[:12],
        "date": _today().isoformat(),
        "by": _uid(actor),
        "at": company_now(),
        "ratings": [{"goal_id": goal_id, "rating": ratings[goal_id]} for goal_id in ratings],
        "note": payload.note,
        "employee_response": None,
        "employee_responded_at": None,
    }
    updated = _transition(plan, CHECK_IN_STATUSES, {
        "$push": {"check_ins": check_in, "history": _event("check_in", actor, check_in_id=check_in["check_in_id"])},
        "$set": {"updated_at": company_now()},
    })
    _notify(updated, "check-in", "New PIP check-in",
            f"A check-in was recorded on {updated['pip_id']}. You can add your response.", [updated["employee_id"]])
    return _serialize(updated, roles)


@router.post("/{plan_id}/check-ins/{check_in_id}/response")
def respond_to_check_in(plan_id: str, check_in_id: str, payload: ResponsePayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "employee", detail="Only the employee can respond to a check-in")
    if plan["status"] not in (ACTIVE, PENDING_FINAL_REVIEW):
        raise HTTPException(status_code=409, detail="This plan is closed")
    now = company_now()
    result = pip_collection.find_one_and_update(
        {"_id": plan["_id"], "status": {"$in": [ACTIVE, PENDING_FINAL_REVIEW]},
         "check_ins": {"$elemMatch": {"check_in_id": check_in_id, "employee_response": None}}},
        {"$set": {"check_ins.$.employee_response": payload.response, "check_ins.$.employee_responded_at": now, "updated_at": now},
         "$push": {"history": _event("check_in_response", actor, check_in_id=check_in_id)}},
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        raise HTTPException(status_code=409, detail="Check-in not found or already answered")
    _notify(result, "response", "Employee responded to a PIP check-in",
            f"The employee responded to a check-in on {result['pip_id']}.", [result.get("manager_id"), result["hr_admin_id"]])
    return _serialize(result, roles)


@router.post("/{plan_id}/recommend")
def recommend_outcome(plan_id: str, payload: RecommendPayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "manager", "hr_admin", detail="Only the managing Reporting Manager or HR Admin can recommend an outcome")
    if plan.get("end_date") and _today().isoformat() < plan["end_date"]:
        raise HTTPException(status_code=409, detail=f"An outcome can be recommended on or after the end date ({plan['end_date']})")
    now = company_now()
    if payload.outcome == "extend" and plan.get("extension"):
        raise HTTPException(status_code=409, detail="This plan has already been extended once")
    during: dict[str, Any] = {}
    if (plan.get("evidence") or {}).get("attendance_baseline") and plan.get("start_date"):
        end = min(_today(), date.fromisoformat(plan["end_date"]))
        during["evidence.attendance_during_plan"] = attendance_summary(
            plan["employee_id"], date.fromisoformat(plan["start_date"]), end)
    updated = _transition(plan, (ACTIVE,), {
        "$set": {"status": PENDING_FINAL_REVIEW, "updated_at": now, **during,
                 "recommendation": {"outcome": payload.outcome, "summary": payload.summary, "by": _uid(actor), "at": now}},
        "$push": {"history": _event("outcome_recommended", actor, payload.summary, outcome=payload.outcome)},
    })
    _notify(updated, "recommended", "PIP final review needed",
            f"An outcome was recommended for {updated['pip_id']}. Please close the plan.", [updated["hr_admin_id"]])
    return _serialize(updated, roles)


@router.post("/{plan_id}/close")
def close_pip(plan_id: str, payload: ClosePayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "hr_admin", detail="Only the assigned HR Admin can close this plan")
    now = company_now()
    comment = (payload.comment or "").strip() or None
    updated = _transition(plan, (PENDING_FINAL_REVIEW,), {
        "$set": {"status": CLOSED, "updated_at": now,
                 "outcome": {"result": payload.outcome, "by": _uid(actor), "at": now, "comment": comment}},
        "$unset": {"open_for": ""},
        "$push": {"history": _event("closed", actor, comment, outcome=payload.outcome)},
    })
    label = "completed successfully" if payload.outcome == "successful" else "closed: goals not met"
    _notify(updated, "closed", "Performance Improvement Plan closed",
            f"{updated['pip_id']} has been {label}.",
            [updated["employee_id"], updated.get("manager_id"), updated.get("initiator_id"), updated.get("hod_id")])
    return _serialize(updated, roles)


@router.post("/{plan_id}/extend")
def extend_pip(plan_id: str, payload: ExtendPayload, authorization: str | None = Header(default=None)):
    """HR Admin extends a plan once, by up to MAX_EXTENSION_DAYS, instead of closing it."""
    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    _require(roles, "hr_admin", detail="Only the assigned HR Admin can extend this plan")
    if plan.get("extension"):
        raise HTTPException(status_code=409, detail="This plan has already been extended once")
    previous_end = date.fromisoformat(plan["end_date"])
    # Extend from the later of the old end date and yesterday, so the extra days are real days ahead.
    base = max(previous_end, _today() - timedelta(days=1))
    new_end = base + timedelta(days=payload.days)
    now = company_now()
    extension = {
        "days": payload.days, "previous_end_date": previous_end.isoformat(), "new_end_date": new_end.isoformat(),
        "by": _uid(actor), "at": now, "comment": payload.comment,
    }
    updated = _transition(plan, (PENDING_FINAL_REVIEW,), {
        "$set": {"status": ACTIVE, "end_date": new_end.isoformat(), "extension": extension,
                 "recommendation": None, "updated_at": now},
        "$push": {"history": _event("extended", actor, payload.comment, days=payload.days, new_end_date=new_end.isoformat())},
    })
    _notify(updated, "extended", "Performance Improvement Plan extended",
            f"{updated['pip_id']} has been extended by {payload.days} days, until {new_end.isoformat()}.",
            [updated["employee_id"], updated.get("manager_id"), updated.get("initiator_id"), updated.get("hod_id")])
    return _serialize(updated, roles)


@router.get("/{plan_id}/pdf")
def download_pip_pdf(plan_id: str, authorization: str | None = Header(default=None)):
    from fastapi.responses import Response

    from app.pip_pdf import build_pip_pdf

    actor = _current_user(authorization)
    plan, roles = _load(plan_id, actor)
    if plan["status"] not in (ACTIVE, PENDING_FINAL_REVIEW, CLOSED):
        raise HTTPException(status_code=409, detail="A PDF is available once the plan has been issued")
    data = _serialize(plan, roles)
    employee = _user(plan["employee_id"]) or {}
    content = build_pip_pdf(data, employee_business_id=employee.get("employee_id"))
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{plan["pip_id"]}.pdf"', "Cache-Control": "no-store"},
    )


# ============================================================
# REMINDERS (run by the backend scheduler)
# ============================================================

def _remind_once(plan: dict[str, Any], key: str, title: str, message: str, recipients: list[str | None]) -> bool:
    """Send a reminder at most once per key. The key is claimed first so parallel workers cannot double-send."""
    claimed = pip_collection.update_one(
        {"_id": plan["_id"], "reminder_keys": {"$ne": key}}, {"$addToSet": {"reminder_keys": key}},
    )
    if not claimed.modified_count:
        return False
    return _notify(plan, "reminder", title, message, recipients, event_key=f"pip:{plan['pip_id']}:{key}")


def send_pip_reminders() -> dict[str, int]:
    _refresh()
    today = _today()
    sent = {"check_in_overdue": 0, "past_end_date": 0, "not_acknowledged": 0, "awaiting_final_review": 0}
    for plan in pip_collection.find({"status": {"$in": [ACTIVE, PENDING_FINAL_REVIEW]}}, {"history": 0}):
        managers = [plan.get("manager_id") or plan["hr_admin_id"]]
        pip_id = plan["pip_id"]
        if plan["status"] == ACTIVE:
            last = ((plan.get("check_ins") or [{}])[-1] or {}).get("date") or plan["start_date"]
            gap = (today - date.fromisoformat(last)).days
            if gap >= CHECK_IN_INTERVAL_DAYS and today.isoformat() <= plan["end_date"]:
                # One reminder per overdue week since the last check-in.
                key = f"check-in:{last}:{gap // 7}"
                if _remind_once(plan, key, "PIP check-in overdue",
                                f"No check-in has been recorded on {pip_id} for {gap} days. Please meet the employee and record one.",
                                managers):
                    sent["check_in_overdue"] += 1
            if today.isoformat() > plan["end_date"]:
                if _remind_once(plan, f"past-end:{plan['end_date']}", "PIP has reached its end date",
                                f"{pip_id} ended on {plan['end_date']}. Please recommend a final outcome.",
                                managers + [plan["hr_admin_id"]]):
                    sent["past_end_date"] += 1
            if (plan.get("acknowledgement") or {}).get("status") == "not_acknowledged":
                if _remind_once(plan, "not-acknowledged", "PIP not acknowledged",
                                f"The employee has not acknowledged {pip_id}. The plan continues; consider discussing it with them.",
                                managers + [plan["hr_admin_id"]]):
                    sent["not_acknowledged"] += 1
        else:
            at = (plan.get("recommendation") or {}).get("at")
            if at:
                at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
                waited = (company_now() - at).days
                if waited >= FINAL_REVIEW_REMINDER_DAYS:
                    if _remind_once(plan, f"final-review:{at.date().isoformat()}:{waited // 7}", "PIP awaiting your final review",
                                    f"{pip_id} has been waiting {waited} days for you to close or extend it.",
                                    [plan["hr_admin_id"]]):
                        sent["awaiting_final_review"] += 1
    return sent

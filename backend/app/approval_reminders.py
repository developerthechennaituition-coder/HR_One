"""Reminders and escalation for approvals that wait too long.

Runs from the backend scheduler every minute, but only acts once the
organization's local clock passes the configured send hour, and each
notification has a stable event key, so it is sent at most once:

* Reminder: one daily summary per approver listing their requests that have
  waited longer than ``reminder_after_days`` at their current stage.
* Escalation: once per request, approver and stage, when a request has waited
  ``escalate_after_days``. The employee's assigned HR Admin is told; when that
  HR Admin is the one holding the request (or none is assigned), the
  Administrators are told instead. The approver gets a note that it was
  escalated. Escalation never changes the approver: approval authority stays
  with the approval chain.

"Waiting" is measured from when the request reached its current stage (the
last approval-history entry), not from submission, so a request forwarded
yesterday does not count as overdue for the new approver.
"""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.timezone import ORG_TIMEZONE

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/approvals", tags=["Approval Reminders"])

settings_collection = db["approval_reminder_settings"]
escalations_collection = db["approval_escalations"]
users_collection = db["users"]

SETTINGS_ID = "default"
DEFAULT_SETTINGS = {
    "enabled": True,
    "reminder_after_days": 2,
    "escalate_after_days": 4,
    "send_hour": 10,
}
TYPE_LABELS = {
    "leave": "Leave",
    "permission": "Permission",
    "attendance_request": "Attendance",
    "time_adjustment": "Time Adjustment",
    "weekly_off": "Weekly Off",
    "wfh_manual": "Manual WFH Attendance",
}
STAGE_LABELS = {"reporting_manager": "Reporting Manager", "line_manager": "Line Manager", "hod": "HOD", "hr_admin": "HR Admin"}
HR_ADMIN_ROLES = {"hr admin", "administrator"}
NOTIFICATION_VALIDITY = timedelta(days=3)
# The scheduler ticks every minute; a full pass every 15 minutes is plenty.
MIN_RUN_INTERVAL = timedelta(minutes=15)
_last_run_at: datetime | None = None


class ReminderSettings(BaseModel):
    enabled: bool = True
    reminder_after_days: int = Field(ge=1, le=30)
    escalate_after_days: int = Field(ge=1, le=60)
    send_hour: int = Field(ge=0, le=23)

    @model_validator(mode="after")
    def _order(self) -> "ReminderSettings":
        if self.escalate_after_days <= self.reminder_after_days:
            raise ValueError("Escalate after (days) must be more than Remind after (days).")
        return self


def ensure_approval_reminder_indexes() -> None:
    escalations_collection.create_index("key", unique=True)
    escalations_collection.create_index([("type", 1), ("request_id", 1)])


def get_settings() -> dict[str, Any]:
    stored = settings_collection.find_one({"_id": SETTINGS_ID}) or {}
    return {**DEFAULT_SETTINGS, **{key: stored[key] for key in DEFAULT_SETTINGS if key in stored},
            "updated_at": stored.get("updated_at"), "updated_by_name": stored.get("updated_by_name")}


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def waiting_since(record: dict[str, Any]) -> datetime | None:
    """When the request reached its current stage."""
    reached = None
    for entry in reversed(record.get("approval_history") or []):
        if isinstance(entry, dict):
            moment = _aware(entry.get("at") or entry.get("decided_at"))
            if moment:
                reached = moment
                break
    reached = reached or _aware(record.get("submitted_at") or record.get("created_at"))
    # Time Adjustment logs re-routing apart from its decisions: a new approver
    # starts waiting when the request was assigned to them, not before.
    for entry in reversed(record.get("routing_history") or []):
        if isinstance(entry, dict) and entry.get("action") == "reassigned":
            moment = _aware(entry.get("at"))
            if moment and (reached is None or moment > reached):
                reached = moment
            break
    return reached


def _stage_label(value: Any) -> str:
    text = str(value or "").strip()
    return STAGE_LABELS.get(text.lower(), text.replace("_", " ").title() or "Approver")


# ---------------------------------------------------------------------------
# Pending items across modules (system-wide; no per-user authorization)
# ---------------------------------------------------------------------------


def _pending(type_: str, record: dict[str, Any], approver_id: Any, stage: Any) -> dict[str, Any] | None:
    approver_id = str(approver_id or "")
    since = waiting_since(record)
    if not ObjectId.is_valid(approver_id) or not since:
        return None
    return {
        "type": type_,
        "request_id": str(record.get("request_id") or record["_id"]),
        "approver_id": approver_id,
        "stage": _stage_label(stage),
        "employee_user_id": str(record.get("user_id") or record.get("employee_user_id") or ""),
        # Leave and permission records do not store these; filled in from users later.
        "employee_name": record.get("employee_name") or "",
        "employee_id": record.get("employee_id") or "",
        "since": since,
    }


def collect_pending_items() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for record in db["leave_requests"].find({"status": {"$in": ["pending", "pending_hr_admin"]}, "approver_id": {"$nin": [None, ""]}}):
        items.append(_pending("leave", record, record.get("approver_id"), record.get("approval_stage")))
    for record in db["permission_requests"].find({"status": "pending"}):
        if record.get("routing_problem") and not record.get("approver_id"):
            continue  # Unassigned by re-routing: no one can act until HR Admin fixes it.
        items.append(_pending("permission", record, record.get("approver_id") or record.get("reporting_manager_id"), record.get("approval_stage") or "reporting_manager"))
    for record in db["attendance_requests"].find({"status": "pending"}):
        if record.get("request_type") == "weekly_off_selection":
            items.append(_pending("weekly_off", record, record.get("approver_id"), record.get("approval_stage")))
        else:
            items.append(_pending("attendance_request", record, record.get("current_approver_id"), record.get("current_approver_stage")))
    for record in db["time_adjustment_requests"].find({"status": "pending"}):
        chain = record.get("approval_chain") or []
        index = int(record.get("approval_stage_index") or 0)
        stage = (chain[index] if 0 <= index < len(chain) else {}).get("label") or "Approver"
        items.append(_pending("time_adjustment", record, record.get("current_approver_id") or record.get("assigned_manager_id"), stage))
    for record in db["wfh_manual_attendance_requests"].find({"status": "pending", "approver_id": {"$nin": [None, ""]}}):
        items.append(_pending("wfh_manual", record, record.get("approver_id"), record.get("approval_stage")))
    # Ignore an applicant who is somehow their own approver.
    return [item for item in items if item and item["approver_id"] != item["employee_user_id"]]


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _active_users(ids: list[str]) -> dict[str, dict[str, Any]]:
    object_ids = [ObjectId(value) for value in set(ids) if ObjectId.is_valid(value)]
    return {str(user["_id"]): user for user in users_collection.find({"_id": {"$in": object_ids}, "is_active": True},
                                                                    {"name": 1, "role": 1, "hr_admin_id": 1, "employee_id": 1})}


def _escalation_recipients(item: dict[str, Any], employee: dict[str, Any] | None) -> list[str]:
    approver_id = item["approver_id"]
    hr_admin_id = str((employee or {}).get("hr_admin_id") or "")
    if ObjectId.is_valid(hr_admin_id) and hr_admin_id != approver_id and hr_admin_id != item["employee_user_id"]:
        if users_collection.count_documents({"_id": ObjectId(hr_admin_id), "is_active": True}, limit=1):
            return [hr_admin_id]
    exclude = {approver_id, item["employee_user_id"]}
    # Roles are compared like the rest of the app: trimmed and case-insensitive.
    for role_pattern in (r"^\s*administrator\s*$", r"^\s*hr\s+admin\s*$"):
        recipients = [str(user["_id"]) for user in users_collection.find(
                          {"role": {"$regex": role_pattern, "$options": "i"}, "is_active": True}, {"_id": 1})
                      if str(user["_id"]) not in exclude]
        if recipients:
            return recipients
    return []


def _days(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds() // 86400))


def run_approval_reminders(now: datetime | None = None, force: bool = False) -> dict[str, int]:
    """Send due reminders and escalations. Safe to call repeatedly."""
    global _last_run_at
    from app.notifications import create_system_notification  # imported late: heavy module

    settings = get_settings()
    summary = {"pending": 0, "reminders": 0, "escalations": 0}
    if not settings["enabled"]:
        return summary
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone(ORG_TIMEZONE)
    if local_now.hour < int(settings["send_hour"]) and not force:
        return summary
    if not force and _last_run_at and now - _last_run_at < MIN_RUN_INTERVAL:
        return summary
    _last_run_at = now
    today = local_now.date().isoformat()
    remind_after = timedelta(days=int(settings["reminder_after_days"]))
    escalate_after = timedelta(days=int(settings["escalate_after_days"]))

    items = collect_pending_items()
    summary["pending"] = len(items)
    users = _active_users([item["approver_id"] for item in items] + [item["employee_user_id"] for item in items])
    for item in items:
        employee = users.get(item["employee_user_id"]) or {}
        item["employee_name"] = item["employee_name"] or employee.get("name") or "Employee"
        item["employee_id"] = item["employee_id"] or employee.get("employee_id") or ""

    # 1) Daily reminder digest per approver.
    overdue_by_approver: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        if now - item["since"] >= remind_after and item["approver_id"] in users:
            overdue_by_approver[item["approver_id"]].append(item)
    for approver_id, overdue in overdue_by_approver.items():
        event_key = f"approval-reminder:{approver_id}:{today}"
        if db["notifications"].find_one({"event_key": event_key}, {"_id": 1}):
            continue  # today's reminder was already sent
        overdue.sort(key=lambda item: item["since"])
        oldest = overdue[0]
        per_type = defaultdict(int)
        for item in overdue:
            per_type[TYPE_LABELS[item["type"]]] += 1
        breakdown = ", ".join(f"{count} {label}" for label, count in sorted(per_type.items()))
        try:
            created = create_system_notification(
                title=f"{len(overdue)} approval{'s' if len(overdue) != 1 else ''} waiting for you",
                message=(f"You have {len(overdue)} request{'s' if len(overdue) != 1 else ''} waiting more than "
                         f"{settings['reminder_after_days']} days for your decision ({breakdown}). The oldest, "
                         f"{oldest['employee_name']}'s {TYPE_LABELS[oldest['type']]} request, has waited "
                         f"{_days(now - oldest['since'])} days. Open Approval Inbox to review them."),
                validity=NOTIFICATION_VALIDITY,
                event_key=event_key,
                user_ids=[approver_id],
                action_url="/approvals",
            )
            if created:
                summary["reminders"] += 1
        except DuplicateKeyError:
            pass
        except Exception:  # noqa: BLE001 - one recipient must not stop the sweep
            logger.exception("Approval reminder failed for approver %s", approver_id)

    # 2) Escalation, once per request + approver + stage. Escalations due in
    # the same pass are sent as ONE summary per recipient (so the first run
    # after deployment cannot flood HR Admin), and a request is marked
    # escalated only after its notifications were created; otherwise it stays
    # "pending" and is retried on the next pass.
    due: list[dict[str, Any]] = []
    for item in items:
        if now - item["since"] < escalate_after:
            continue
        key = f"{item['type']}:{item['request_id']}:{item['approver_id']}:{item['since'].isoformat()}"
        existing = escalations_collection.find_one({"key": key}, {"status": 1})
        if existing and existing.get("status", "sent") == "sent":
            continue
        if not existing:
            try:
                escalations_collection.insert_one({
                    "key": key, "type": item["type"], "request_id": item["request_id"], "approver_id": item["approver_id"],
                    "stage": item["stage"], "waiting_since": item["since"], "status": "pending", "created_at": now,
                })
            except DuplicateKeyError:
                pass  # another worker is escalating it; the shared event keys keep notifications single
        employee = users_collection.find_one({"_id": ObjectId(item["employee_user_id"])}, {"hr_admin_id": 1}) \
            if ObjectId.is_valid(item["employee_user_id"]) else None
        due.append({**item, "key": key, "recipients": _escalation_recipients(item, employee),
                    "approver_name": (users.get(item["approver_id"]) or {}).get("name") or "the assigned approver",
                    "waited": _days(now - item["since"]), "label": TYPE_LABELS[item["type"]]})

    by_recipient: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_approver: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in due:
        for recipient in entry["recipients"]:
            by_recipient[recipient].append(entry)
        if entry["approver_id"] in users:
            by_approver[entry["approver_id"]].append(entry)

    failed: set[str] = set()
    for recipient, group in by_recipient.items():
        try:
            _send_escalation_summary(create_system_notification, recipient, group, settings, for_approver=False)
        except Exception:  # noqa: BLE001 - retried next pass
            logger.exception("Approval escalation summary failed for recipient %s", recipient)
            failed.update(entry["key"] for entry in group)
    for approver_id, group in by_approver.items():
        try:
            _send_escalation_summary(create_system_notification, approver_id, group, settings, for_approver=True)
        except Exception:  # noqa: BLE001
            logger.exception("Approval escalation note failed for approver %s", approver_id)
            failed.update(entry["key"] for entry in group)
    for entry in due:
        if entry["key"] in failed:
            continue
        escalations_collection.update_one({"key": entry["key"]}, {"$set": {
            "status": "sent", "escalated_at": now, "recipient_ids": entry["recipients"],
            "approver_name": entry["approver_name"], "days_waiting": entry["waited"],
        }})
        summary["escalations"] += 1
    return summary


def _send_escalation_summary(send: Any, user_id: str, group: list[dict[str, Any]], settings: dict[str, Any],
                             *, for_approver: bool) -> None:
    """One notification listing every request escalated to (or from) this person in this pass."""
    group = sorted(group, key=lambda entry: entry["since"])
    digest = hashlib.sha1("|".join(sorted(entry["key"] for entry in group)).encode()).hexdigest()[:20]
    count = len(group)
    if count == 1:
        entry = group[0]
        if for_approver:
            title = f"{entry['label']} request escalated"
            message = (f"{entry['employee_name']}'s {entry['label']} request has waited {entry['waited']} days for your decision "
                       "and has been escalated. Please review it in Approval Inbox.")
        else:
            title = f"Escalation: {entry['label']} request waiting {entry['waited']} days"
            message = (f"{entry['employee_name']} ({entry['employee_id'] or '—'})'s {entry['label']} request has waited "
                       f"{entry['waited']} days for {entry['approver_name']} ({entry['stage']}). Please follow up with the "
                       "approver, or update the employee's approver assignment if they are unavailable.")
    else:
        lines = [
            f"• {entry['employee_name']} ({entry['employee_id'] or '—'}) · {entry['label']} · {entry['waited']} days"
            + ("" if for_approver else f" with {entry['approver_name']} ({entry['stage']})")
            for entry in group[:10]
        ]
        if count > 10:
            lines.append(f"• and {count - 10} more")
        if for_approver:
            title = f"{count} of your approvals were escalated"
            intro = f"These requests have waited more than {settings['escalate_after_days']} days for your decision and were escalated:"
            outro = "Please review them in Approval Inbox."
        else:
            title = f"Escalation: {count} requests waiting more than {settings['escalate_after_days']} days"
            intro = f"These requests have waited more than {settings['escalate_after_days']} days at their current approval stage:"
            outro = "Please follow up with the approvers, or update approver assignments if they are unavailable."
        message = "\n".join([intro, *lines, outro])
    send(
        title=title,
        message=message,
        validity=timedelta(days=7),
        event_key=f"approval-escalation{'-approver' if for_approver else ''}:{user_id}:{digest}",
        user_ids=[user_id],
        action_url="/approvals",
    )


def escalations_for(keys: list[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Latest escalation per (type, request_id), for the Approval Inbox."""
    if not keys:
        return {}
    query = {"$or": [{"type": type_, "request_id": request_id} for type_, request_id in keys]}
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    query = {"$and": [query, {"status": {"$ne": "pending"}}]}  # only escalations that were actually sent
    for record in escalations_collection.find(query).sort("escalated_at", 1):
        latest[(record["type"], record["request_id"])] = record
    return latest


# ---------------------------------------------------------------------------
# HR Admin settings
# ---------------------------------------------------------------------------


def _require_hr_admin(authorization: str | None) -> dict[str, Any]:
    from app.attendance_requests import _current_user

    user = _current_user(authorization)
    if str(user.get("role") or "").strip().lower() not in HR_ADMIN_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only HR Admin can manage approval reminders.")
    return user


@router.get("/reminder-settings")
def read_reminder_settings(authorization: str | None = Header(default=None)):
    _require_hr_admin(authorization)
    return get_settings()


@router.put("/reminder-settings")
def update_reminder_settings(payload: ReminderSettings, authorization: str | None = Header(default=None)):
    user = _require_hr_admin(authorization)
    settings_collection.update_one(
        {"_id": SETTINGS_ID},
        {"$set": {**payload.model_dump(), "updated_at": datetime.now(timezone.utc),
                  "updated_by": str(user["_id"]), "updated_by_name": user.get("name")}},
        upsert=True,
    )
    db["audit_logs"].insert_one({"user_id": str(user["_id"]), "action": "APPROVAL_REMINDER_SETTINGS_UPDATED",
                                 "entity": "approval_reminders", "entity_id": SETTINGS_ID,
                                 "details": payload.model_dump(), "created_at": datetime.now(timezone.utc)})
    return get_settings()


@router.post("/reminders/run")
def run_reminders_now(authorization: str | None = Header(default=None)):
    """Send any due reminders and escalations now, ignoring the send hour."""
    _require_hr_admin(authorization)
    if not get_settings()["enabled"]:
        raise HTTPException(status.HTTP_409_CONFLICT, "Approval reminders are turned off. Turn them on to send reminders.")
    return run_approval_reminders(force=True)

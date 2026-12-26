"""One approval inbox: everything waiting for the current user's decision.

The inbox gathers Leave, Permission / WFH late check-in, Attendance, Time
Adjustment and Weekly Off items. It reuses each module's own "pending for me"
query, so the approval scope (assigned approver, approval stage, HR Admin
final stage) is exactly the same as on the module screens.

Items of kind "request" can be approved or rejected in bulk through the
modules' bulk endpoints. Cancellations and medical document reviews are
listed too, but they are decided individually on their module screen.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Callable

from fastapi import APIRouter, Header, HTTPException

from app import attendance_requests, leave, time_adjustments, weekly_off_selection, wfh_manual_attendance
from app.db.mongodb import db
from app.approval_reminders import escalations_for, waiting_since

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/approvals", tags=["Approval Inbox"])

TYPES = ("leave", "permission", "attendance_request", "time_adjustment", "weekly_off", "wfh_manual")
HR_ADMIN_ROLES = {"hr admin", "administrator"}


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value) if value else None


STAGE_LABELS = {"reporting_manager": "Reporting Manager", "line_manager": "Line Manager", "hod": "HOD",
                "hr_admin": "HR Admin", "hr_manager": "HR Manager"}


def _stage(value: Any) -> str:
    text = str(value or "").strip()
    if text.lower() in STAGE_LABELS:
        return STAGE_LABELS[text.lower()]
    return text if " " in text or not text else text.replace("_", " ").title()


def _item(type_: str, record: dict[str, Any], *, kind: str = "request", title: str, details: str = "",
          from_date: Any = None, to_date: Any = None, submitted_at: Any = None, stage: Any = "",
          reason: Any = "", request_number: Any = None) -> dict[str, Any]:
    record_id = str(record.get("id") or record.get("request_id") or "")
    return {
        "key": f"{type_}:{kind}:{record_id}",
        "type": type_,
        "kind": kind,
        "id": record_id,
        "bulk": kind == "request",
        "employee_name": record.get("employee_name") or "Employee",
        "employee_id": record.get("employee_id") or "",
        "department": record.get("department_name") or record.get("department") or "",
        "title": title,
        "details": details,
        "from_date": _iso(from_date),
        "to_date": _iso(to_date or from_date),
        "submitted_at": _iso(submitted_at),
        # When it reached the current stage; reminders and escalation use this too.
        "waiting_since": _iso(waiting_since(record) if kind == "request" else None) or _iso(submitted_at),
        "escalated": None,
        "stage": _stage(stage),
        "reason": str(reason or ""),
        "request_number": request_number or "",
    }


def _leave_items(authorization: str | None, _user: dict[str, Any]) -> list[dict[str, Any]]:
    data = leave.pending_leave_requests(authorization)
    items = []
    for r in data.get("requests") or []:
        items.append(_item("leave", r, title=f"{r.get('leave_type_code') or 'Leave'} · {r.get('leave_type_name') or ''}".strip(" ·"),
                           details=f"{float(r.get('days') or 0):g} day(s){' · ' + r['day_part_label'] if r.get('day_part_label') else ''}",
                           from_date=r.get("from_date"), to_date=r.get("to_date"), submitted_at=r.get("created_at"),
                           stage=r.get("approval_level") or r.get("approval_stage"), reason=r.get("reason")))
    for r in data.get("cancellation_requests") or []:
        items.append(_item("leave", r, kind="cancellation", title=f"Cancel {r.get('leave_type_code') or 'leave'}",
                           details=f"{float(r.get('days') or 0):g} approved day(s)", from_date=r.get("from_date"), to_date=r.get("to_date"),
                           submitted_at=(r.get("cancellation") or {}).get("requested_at") or r.get("updated_at"),
                           stage="Cancellation", reason=(r.get("cancellation") or {}).get("reason")))
    for key, label in (("document_reviews", "Medical document submitted"), ("expired_document_reviews", "Medical document deadline expired")):
        for r in data.get(key) or []:
            items.append(_item("leave", r, kind="document_review", title=label, details=f"{r.get('leave_type_code') or 'ML'} · {float(r.get('days') or 0):g} day(s)",
                               from_date=r.get("from_date"), to_date=r.get("to_date"), submitted_at=r.get("updated_at") or r.get("created_at"),
                               stage="Document review", reason=r.get("reason")))
    return items


def _permission_items(authorization: str | None, _user: dict[str, Any]) -> list[dict[str, Any]]:
    data = leave.pending_permission_requests(authorization)
    items = []
    for r in data.get("requests") or []:
        late = r.get("request_type") == "wfh_late_check_in"
        item = _item("permission", r, title="WFH Late Check-In" if late else "Permission",
                     details=f"{r.get('start_time')} – {r.get('end_time')}", from_date=r.get("permission_date"),
                     submitted_at=r.get("created_at"), stage=r.get("approval_level") or r.get("approval_stage") or "reporting_manager",
                     reason=r.get("reason"))
        if late:
            # Same current-month count as the employee's Permission page.
            item["late_permission_month_summary"] = r.get("late_permission_month_summary")
        items.append(item)
    for r in data.get("cancellation_requests") or []:
        items.append(_item("permission", r, kind="cancellation", title="Cancel permission",
                           details=f"{r.get('start_time')} – {r.get('end_time')}", from_date=r.get("permission_date"),
                           submitted_at=(r.get("cancellation") or {}).get("requested_at") or r.get("updated_at"),
                           stage="Cancellation", reason=(r.get("cancellation") or {}).get("reason")))
    return items


def _is_hr_admin(user: dict[str, Any]) -> bool:
    return str(user.get("role") or "").strip().lower() in HR_ADMIN_ROLES


def scope_queries(user: dict[str, Any]) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    """Mongo queries for everything waiting for this user, per inbox type.

    They mirror each module's own "pending for me" query and are used both to
    count (sidebar badge, no side effects) and, for attendance and time
    adjustments, to read the inbox items oldest first without the module
    lists' newest-first caps.
    """
    me = str(user["_id"])
    hr_admin = _is_hr_admin(user)
    attendance_scope: list[dict[str, Any]] = [{"current_approver_id": me}]
    if hr_admin:
        # Any HR Admin may make the final decision once a request reaches that stage.
        attendance_scope += [{"current_approver_stage": "hr_admin"}, {"approval_chain": {"$in": [None, []]}},
                             {"approval_chain": {"$exists": False}}]
    weekly_off_scope: list[dict[str, Any]] = [
        {"status": "pending", "approver_id": me},
        {"status": "approved", "cancellation.status": "pending", "cancellation.approver_id": me},
    ]
    if hr_admin:
        weekly_off_scope += [
            {"status": "pending", "approver_id": {"$exists": False}},
            {"status": "approved", "cancellation.status": "pending", "cancellation.approver_id": {"$exists": False}},
        ]
    leave_queries = [
        ("leave_requests", {"status": {"$in": list(leave.PENDING_STATUSES)}, "approver_id": me, "user_id": {"$ne": me}}),
        ("leave_requests", {"status": "partially_approved", "approver_id": me, "supporting_document_status": "submitted", "user_id": {"$ne": me}}),
        ("leave_requests", {"status": "approved", "cancellation.status": "pending", "cancellation.approver_id": me}),
    ]
    if leave._is_hr_admin(user):
        leave_queries.append(("leave_requests", {"status": "partially_approved", "supporting_document_status": "expired"}))
    return {
        "leave": leave_queries,
        "permission": [
            ("permission_requests", {"status": "pending", "user_id": {"$ne": me}, "$or": [
                {"approver_id": me}, {"approver_id": {"$exists": False}, "reporting_manager_id": me}]}),
            ("permission_requests", {"status": "approved", "cancellation.status": "pending", "cancellation.approver_id": me}),
        ],
        "attendance_request": [
            ("attendance_requests", {"request_type": {"$ne": "weekly_off_selection"}, "status": "pending",
                                     "user_id": {"$ne": me}, "$or": attendance_scope}),
        ],
        "time_adjustment": [
            ("time_adjustment_requests", {"status": "pending", "$or": [
                {"current_approver_id": me}, {"current_approver_id": {"$exists": False}, "assigned_manager_id": me}]}),
            ("time_adjustment_requests", {"cancellation_request.status": "pending", "$or": [
                {"cancellation_request.current_approver_id": me}, {"cancellation_request.approver_id": me}]}),
        ],
        "weekly_off": [
            ("attendance_requests", {"request_type": "weekly_off_selection", "user_id": {"$ne": me}, "$or": weekly_off_scope}),
        ],
        "wfh_manual": [
            ("wfh_manual_attendance_requests", {"status": "pending", "approver_id": me, "user_id": {"$ne": me}}),
        ],
    }


def _attendance_items(authorization: str | None, user: dict[str, Any]) -> list[dict[str, Any]]:
    collection, query = scope_queries(user)["attendance_request"][0]
    records = [attendance_requests._serialize(r) for r in db[collection].find(query).sort("submitted_at", 1)]
    items = []
    for r in records:
        dates = sorted(item.get("attendance_date") for item in r.get("dates") or [] if item.get("attendance_date"))
        statuses = sorted({str(item.get("requested_status")) for item in r.get("dates") or [] if item.get("requested_status")})
        items.append(_item("attendance_request", r, title="Attendance correction",
                           details=f"{len(dates)} date(s){': ' + ', '.join(statuses) if statuses else ''}",
                           from_date=dates[0] if dates else None, to_date=dates[-1] if dates else None,
                           submitted_at=r.get("submitted_at"), stage=r.get("current_approver_stage") or "hr_admin",
                           reason=r.get("reason") or r.get("remarks"), request_number=r.get("request_number")))
    return items


def _time_adjustment_items(authorization: str | None, user: dict[str, Any]) -> list[dict[str, Any]]:
    (collection, pending_query), (_, cancellation_query) = scope_queries(user)["time_adjustment"]
    items = []
    for r in (time_adjustments._public(doc) for doc in db[collection].find(pending_query).sort("submitted_at", 1)):
        items.append(_item("time_adjustment", r, title="Check-in / check-out adjustment",
                           details=f"{r.get('requested_check_in')} – {r.get('requested_check_out')}",
                           from_date=r.get("attendance_date"), submitted_at=r.get("submitted_at"),
                           stage=((r.get("approval_chain") or [{}])[int(r.get("approval_stage_index") or 0)] or {}).get("label") or "Approver",
                           reason=r.get("reason")))
    for r in (time_adjustments._public(doc) for doc in db[collection].find(cancellation_query).sort("cancellation_request.submitted_at", 1)):
        cancellation = r.get("cancellation_request") or {}
        items.append(_item("time_adjustment", r, kind="cancellation", title="Cancel time adjustment",
                           details=f"{r.get('approved_check_in') or r.get('requested_check_in')} – {r.get('approved_check_out') or r.get('requested_check_out')}",
                           from_date=r.get("attendance_date"), submitted_at=cancellation.get("submitted_at"),
                           stage="Cancellation", reason=cancellation.get("reason")))
    return items


def _weekly_off_items(authorization: str | None, _user: dict[str, Any]) -> list[dict[str, Any]]:
    items = []
    for r in weekly_off_selection.pending_weekly_off_selections(authorization):
        cancellation = r.get("status") == "approved" and (r.get("cancellation") or {}).get("status") == "pending"
        items.append(_item("weekly_off", r, kind="cancellation" if cancellation else "request",
                           title="Cancel Weekly Off" if cancellation else "Weekly Off",
                           details=f"Current attendance: {r.get('original_status') or '—'}",
                           from_date=r.get("attendance_date"), submitted_at=r.get("submitted_at"),
                           stage="Cancellation" if cancellation else (r.get("approval_stage") or "reporting_manager"),
                           reason=r.get("approval_reason"), request_number=r.get("request_number")))
    return items


def _wfh_manual_items(_authorization: str | None, user: dict[str, Any]) -> list[dict[str, Any]]:
    items = []
    for r in wfh_manual_attendance.pending_for(user):
        item = _item("wfh_manual", r, title=f"Manual WFH {r.get('purpose_label') or ''}".strip(),
                     details=f"Recorded at {r.get('event_time')} · {len(r.get('failed_attempts') or [])} failed face attempts",
                     from_date=r.get("attendance_date"), submitted_at=r.get("created_at"),
                     stage=r.get("approval_stage"), reason=r.get("reason"))
        # Decided on its own screen, after looking at the photo and location.
        item["bulk"] = False
        items.append(item)
    return items


SECTIONS: dict[str, Callable[[str | None, dict[str, Any]], list[dict[str, Any]]]] = {
    "leave": _leave_items,
    "permission": _permission_items,
    "attendance_request": _attendance_items,
    "time_adjustment": _time_adjustment_items,
    "weekly_off": _weekly_off_items,
    "wfh_manual": _wfh_manual_items,
}


@router.get("/inbox")
def approval_inbox(authorization: str | None = Header(default=None)):
    """All items waiting for the current user's decision, oldest first."""
    user = attendance_requests._current_user(authorization)
    items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for type_, collect in SECTIONS.items():
        try:
            items.extend(collect(authorization, user))
        except HTTPException as exc:
            if exc.status_code == 401:
                raise
            if exc.status_code != 403:  # 403 = this user has no queue of that type
                errors.append({"type": type_, "error": str(exc.detail)})
        except Exception:  # noqa: BLE001 - one module failing must not empty the whole inbox
            logger.exception("Approval inbox could not load %s items", type_)
            errors.append({"type": type_, "error": "Could not load these items. Open the module screen instead."})
    requests = [item for item in items if item["kind"] == "request"]
    escalations = escalations_for([(item["type"], item["id"]) for item in requests])
    for item in requests:
        record = escalations.get((item["type"], item["id"]))
        # Only an escalation of the stage the request is at now still applies.
        if record and _iso(record.get("waiting_since")) == item["waiting_since"]:
            item["escalated"] = {"at": _iso(record.get("escalated_at")), "days_waiting": record.get("days_waiting")}
    items.sort(key=lambda item: item["waiting_since"] or item["submitted_at"] or "")
    counts = {type_: sum(1 for item in items if item["type"] == type_) for type_ in TYPES}
    counts["total"] = len(items)
    counts["bulk"] = sum(1 for item in items if item["bulk"])
    counts["escalated"] = sum(1 for item in items if item["escalated"])
    return {"items": items, "counts": counts, "errors": errors}


@router.get("/inbox/summary")
def approval_inbox_summary(authorization: str | None = Header(default=None)):
    """Counts only, for the sidebar badge: count queries, no side effects."""
    user = attendance_requests._current_user(authorization)
    counts = {type_: sum(db[collection].count_documents(query) for collection, query in queries)
              for type_, queries in scope_queries(user).items()}
    counts["total"] = sum(counts.values())
    return {"counts": counts}

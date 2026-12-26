"""Call logs, follow-up tasks, the recruiter "Today" dashboard and reminder sweep."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING, ReturnDocument

from app.recruitment.common import (
    CALL_OUTCOMES, FOLLOWUP_TYPES, RECRUITER_ROLES, STAGE_KEYS, STAGE_LABELS, UNANSWERED_CALL_FLAG_THRESHOLD,
    _aware, active_user_ids_with_roles, applications_collection, as_utc, calls_collection, candidates_collection,
    clean_text, followups_collection, is_recruiter, jobs_collection, org_day_bounds, org_today, parse_oid,
    recruitment_manager, recruitment_reader, serialize, user_brief, user_id_of, utc_now, visible_job_ids,
)
from app.recruitment.applications import get_visible_application, public_application

router = APIRouter()
logger = logging.getLogger(__name__)

# A follow-up may be logged a little in the past (e.g. typed after the fact),
# but not arbitrarily: anything older is almost certainly a data-entry error.
FOLLOWUP_PAST_GRACE = timedelta(minutes=10)


class FollowupFields(BaseModel):
    due_at: datetime
    type: Literal["call", "whatsapp", "email", "other"] = "call"
    note: str | None = Field(default=None, max_length=1000)
    assigned_to: str | None = None


class CallPayload(BaseModel):
    outcome: Literal[
        "connected_interested", "connected_not_interested", "call_back", "no_answer",
        "busy", "switched_off", "not_reachable", "wrong_number",
    ]
    called_at: datetime | None = None
    duration_minutes: int | None = Field(default=None, ge=0, le=600)
    notes: str | None = Field(default=None, max_length=2000)
    complete_pending_followups: bool = True
    next_followup: FollowupFields | None = None


class FollowupClosePayload(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class FollowupReschedulePayload(BaseModel):
    due_at: datetime
    note: str | None = Field(default=None, max_length=1000)


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------
def _context_maps(records: list[dict]) -> tuple[dict, dict, dict]:
    app_ids = list({record["application_id"] for record in records})
    applications = {app["_id"]: app for app in applications_collection.find({"_id": {"$in": app_ids}}, {"timeline": 0})}
    candidates = {
        record["_id"]: record for record in candidates_collection.find(
            {"_id": {"$in": list({app["candidate_id"] for app in applications.values()})}},
            {"name": 1, "mobile": 1, "email": 1, "current_company": 1},
        )
    }
    jobs = {
        record["_id"]: record for record in jobs_collection.find(
            {"_id": {"$in": list({app["job_id"] for app in applications.values()})}}, {"title": 1, "job_code": 1},
        )
    }
    return applications, candidates, jobs


def _with_context(data: dict, record: dict, maps: tuple[dict, dict, dict] | None) -> dict:
    if maps is None:
        maps = _context_maps([record])
    applications, candidates, jobs = maps
    app = applications.get(record["application_id"])
    if app:
        candidate = candidates.get(app["candidate_id"], {})
        job = jobs.get(app["job_id"], {})
        data["application"] = {
            "id": str(app["_id"]), "stage": app.get("stage"), "stage_label": STAGE_LABELS.get(app.get("stage")),
            "status": app.get("status"),
            "unanswered_calls": app.get("unanswered_calls", 0),
        }
        data["candidate"] = {
            "id": str(app["candidate_id"]), "name": candidate.get("name"), "mobile": candidate.get("mobile"),
            "email": candidate.get("email"), "current_company": candidate.get("current_company"),
        }
        data["job"] = {"id": str(app["job_id"]), "title": job.get("title"), "job_code": job.get("job_code")}
    return data


def public_call(call: dict, cache: dict | None = None, maps=None, with_context: bool = False) -> dict:
    data = serialize(call)
    data["outcome_label"] = CALL_OUTCOMES.get(call.get("outcome"), {}).get("label", call.get("outcome"))
    data["called_by_user"] = user_brief(call.get("called_by"), cache)
    return _with_context(data, call, maps) if with_context else data


def public_followup(item: dict, cache: dict | None = None, maps=None, with_context: bool = False) -> dict:
    data = serialize(item)
    data["type_label"] = FOLLOWUP_TYPES.get(item.get("type"), item.get("type"))
    data["assigned_to_user"] = user_brief(item.get("assigned_to"), cache)
    due = _aware(item.get("due_at"))
    data["is_overdue"] = item.get("status") == "pending" and due is not None and due < utc_now()
    return _with_context(data, item, maps) if with_context else data


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _validate_assignee(assigned_to: str | None, user: dict) -> str:
    assignee = assigned_to or user_id_of(user)
    if not active_user_ids_with_roles([assignee], RECRUITER_ROLES):
        raise HTTPException(422, "Follow-ups can only be assigned to an active HR Admin user.")
    return assignee


def _validate_due(due_at: datetime) -> datetime:
    due = as_utc(due_at)
    if due < utc_now() - FOLLOWUP_PAST_GRACE:
        raise HTTPException(422, "Follow-up date and time must be in the future.")
    if due > utc_now() + timedelta(days=366):
        raise HTTPException(422, "Follow-up must be within the next year.")
    return due


def refresh_next_followup(application_id: ObjectId) -> None:
    pending = followups_collection.find_one(
        {"application_id": application_id, "status": "pending"}, sort=[("due_at", ASCENDING)],
    )
    applications_collection.update_one(
        {"_id": application_id}, {"$set": {"next_followup_at": pending["due_at"] if pending else None}},
    )


def _insert_followup(app: dict, fields: FollowupFields, user: dict, source: str) -> dict:
    now = utc_now()
    document = {
        "application_id": app["_id"],
        "candidate_id": app["candidate_id"],
        "job_id": app["job_id"],
        "assigned_to": _validate_assignee(fields.assigned_to, user),
        "due_at": _validate_due(fields.due_at),
        "type": fields.type,
        "note": clean_text(fields.note, 1000) or None,
        "status": "pending",
        "source": source,
        "reminded_at": None,
        "created_by": user_id_of(user),
        "created_at": now,
        "closed_at": None,
        "closed_by": None,
        "close_note": None,
    }
    document["_id"] = followups_collection.insert_one(document).inserted_id
    return document


def _require_active(app: dict) -> None:
    if app.get("status") in {"rejected", "withdrawn"}:
        raise HTTPException(409, "This application is closed. Reactivate it first.")


def _get_followup(followup_id: str, user: dict) -> dict:
    item = followups_collection.find_one({"_id": parse_oid(followup_id, "Follow-up")})
    if not item:
        raise HTTPException(404, "Follow-up not found")
    get_visible_application(str(item["application_id"]), user)
    return item


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------
@router.post("/applications/{application_id}/calls", status_code=201)
def log_call(application_id: str, payload: CallPayload, user: dict = Depends(recruitment_manager)):
    app, job = get_visible_application(application_id, user)
    _require_active(app)
    if payload.outcome == "call_back" and not payload.next_followup:
        raise HTTPException(422, "Set the call-back date and time for a call-back request.")
    called_at = as_utc(payload.called_at) if payload.called_at else utc_now()
    if called_at > utc_now() + timedelta(minutes=5):
        raise HTTPException(422, "Call time cannot be in the future.")
    # Validate the follow-up before writing anything so a bad date leaves no partial call.
    if payload.next_followup:
        _validate_due(payload.next_followup.due_at)
        _validate_assignee(payload.next_followup.assigned_to, user)

    outcome = CALL_OUTCOMES[payload.outcome]
    call = {
        "application_id": app["_id"],
        "candidate_id": app["candidate_id"],
        "job_id": app["job_id"],
        "outcome": payload.outcome,
        "connected": outcome["connected"],
        "called_at": called_at,
        "duration_minutes": payload.duration_minutes,
        "notes": (payload.notes or "").strip() or None,
        "called_by": user_id_of(user),
        "created_at": utc_now(),
    }
    call["_id"] = calls_collection.insert_one(call).inserted_id

    now = utc_now()
    if payload.complete_pending_followups:
        followups_collection.update_many(
            {"application_id": app["_id"], "status": "pending", "due_at": {"$lte": now + timedelta(days=1)}},
            {"$set": {"status": "done", "closed_at": now, "closed_by": user_id_of(user), "close_note": "Completed by call log", "call_id": call["_id"]}},
        )
    followup = _insert_followup(app, payload.next_followup, user, "call") if payload.next_followup else None

    update: dict = {
        "$set": {"last_call_at": called_at, "last_call_outcome": payload.outcome, "last_activity_at": now, "updated_at": now},
        "$inc": {"call_count": 1},
    }
    if outcome["connected"]:
        update["$set"]["unanswered_calls"] = 0
    else:
        update["$inc"]["unanswered_calls"] = 1
    auto_move = outcome["connected"] and app.get("stage") == "applied" and app.get("status") == "active"
    if auto_move:
        # The first conversation with the candidate is the screening call.
        update["$set"]["stage"] = "screening"
        update["$push"] = {"timeline": {
            "type": "move", "by": user_id_of(user), "at": now, "from_stage": "applied", "to_stage": "screening",
            "from_status": "active", "to_status": "active", "remark": "Moved automatically after a connected call",
        }}
    applications_collection.update_one({"_id": app["_id"]}, update)
    refresh_next_followup(app["_id"])

    updated_app = applications_collection.find_one({"_id": app["_id"]})
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]})
    response = public_application(updated_app, candidate=candidate, job=job, include_timeline=True)
    return {
        "call": public_call(call),
        "followup": public_followup(followup) if followup else None,
        "application": response,
        "suggest_on_hold": response["needs_attention"],
    }


@router.get("/applications/{application_id}/calls")
def list_calls(application_id: str, user: dict = Depends(recruitment_reader)):
    app, _job = get_visible_application(application_id, user)
    cache: dict = {}
    return {"items": [public_call(call, cache) for call in calls_collection.find({"application_id": app["_id"]}).sort("called_at", DESCENDING)]}


# ---------------------------------------------------------------------------
# Follow-ups
# ---------------------------------------------------------------------------
@router.post("/applications/{application_id}/followups", status_code=201)
def create_followup(application_id: str, payload: FollowupFields, user: dict = Depends(recruitment_manager)):
    app, _job = get_visible_application(application_id, user)
    _require_active(app)
    followup = _insert_followup(app, payload, user, "manual")
    applications_collection.update_one({"_id": app["_id"]}, {"$set": {"last_activity_at": utc_now()}})
    refresh_next_followup(app["_id"])
    return public_followup(followup, with_context=True)


def _followup_bucket_query(bucket: str) -> dict:
    _start, end = org_day_bounds(org_today())
    now = utc_now()
    if bucket == "overdue":
        return {"status": "pending", "due_at": {"$lt": now}}
    if bucket == "today":
        return {"status": "pending", "due_at": {"$gte": now, "$lt": end}}
    if bucket == "upcoming":
        return {"status": "pending", "due_at": {"$gte": end}}
    if bucket == "done":
        return {"status": {"$in": ["done", "cancelled"]}}
    if bucket == "pending":
        return {"status": "pending"}
    raise HTTPException(422, "Unknown follow-up bucket.")


@router.get("/followups")
def list_followups(
    bucket: Literal["overdue", "today", "upcoming", "done", "pending"] = Query(default="pending"),
    scope: Literal["mine", "all"] = Query(default="mine"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    user: dict = Depends(recruitment_manager),
):
    query = _followup_bucket_query(bucket)
    if scope == "mine":
        query["assigned_to"] = user_id_of(user)
    sort = [("closed_at", DESCENDING)] if bucket == "done" else [("due_at", ASCENDING)]
    total = followups_collection.count_documents(query)
    records = list(followups_collection.find(query).sort(sort).skip((page - 1) * page_size).limit(page_size))
    maps = _context_maps(records)
    cache: dict = {}
    return {
        "items": [public_followup(record, cache, maps, with_context=True) for record in records],
        "total": total, "page": page, "page_size": page_size,
    }


def _close_followup(followup_id: str, user: dict, status: str, note: str | None) -> dict:
    item = _get_followup(followup_id, user)
    if item.get("status") != "pending":
        raise HTTPException(409, "This follow-up is already closed.")
    updated = followups_collection.find_one_and_update(
        {"_id": item["_id"], "status": "pending"},
        {"$set": {"status": status, "closed_at": utc_now(), "closed_by": user_id_of(user), "close_note": clean_text(note, 1000) or None}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This follow-up is already closed.")
    refresh_next_followup(item["application_id"])
    return public_followup(updated, with_context=True)


@router.post("/followups/{followup_id}/complete")
def complete_followup(followup_id: str, payload: FollowupClosePayload, user: dict = Depends(recruitment_manager)):
    return _close_followup(followup_id, user, "done", payload.note)


@router.post("/followups/{followup_id}/cancel")
def cancel_followup(followup_id: str, payload: FollowupClosePayload, user: dict = Depends(recruitment_manager)):
    return _close_followup(followup_id, user, "cancelled", payload.note)


@router.post("/followups/{followup_id}/reschedule")
def reschedule_followup(followup_id: str, payload: FollowupReschedulePayload, user: dict = Depends(recruitment_manager)):
    item = _get_followup(followup_id, user)
    if item.get("status") != "pending":
        raise HTTPException(409, "Only a pending follow-up can be rescheduled.")
    due = _validate_due(payload.due_at)
    history = {"from": item.get("due_at"), "to": due, "by": user_id_of(user), "at": utc_now(), "note": clean_text(payload.note, 1000) or None}
    updated = followups_collection.find_one_and_update(
        {"_id": item["_id"], "status": "pending"},
        {"$set": {"due_at": due, "reminded_at": None}, "$push": {"reschedules": history}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "Only a pending follow-up can be rescheduled.")
    refresh_next_followup(item["application_id"])
    return public_followup(updated, with_context=True)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
@router.get("/dashboard")
def recruitment_dashboard(
    scope: Literal["mine", "all"] = Query(default="mine"),
    user: dict = Depends(recruitment_reader),
):
    visible = visible_job_ids(user)
    job_filter: dict = {} if visible is None else {"_id": {"$in": visible}}
    app_filter: dict = {} if visible is None else {"job_id": {"$in": visible}}
    today_start, today_end = org_day_bounds(org_today())
    month_start, _ = org_day_bounds(org_today().replace(day=1))
    now = utc_now()

    funnel_counts = {
        row["_id"]: row["count"] for row in applications_collection.aggregate([
            {"$match": {**app_filter, "status": "active"}},
            {"$group": {"_id": "$stage", "count": {"$sum": 1}}},
        ])
    }
    stats = {
        "open_jobs": jobs_collection.count_documents({**job_filter, "status": "open"}),
        "open_positions": sum(
            max(int(job.get("openings") or 0) - int(job.get("filled") or 0), 0)
            for job in jobs_collection.find({**job_filter, "status": "open"}, {"openings": 1, "filled": 1})
        ),
        "active_applications": applications_collection.count_documents({**app_filter, "status": "active"}),
        "new_this_week": applications_collection.count_documents({**app_filter, "created_at": {"$gte": now - timedelta(days=7)}}),
        "joined_this_month": applications_collection.count_documents({**app_filter, "stage": "joined", "updated_at": {"$gte": month_start}}),
        "needs_attention": applications_collection.count_documents({**app_filter, "status": "active", "unanswered_calls": {"$gte": UNANSWERED_CALL_FLAG_THRESHOLD}}),
        "awaiting_hod_decision": applications_collection.count_documents({**app_filter, "status": "active", "stage": "hr_round"}),
    }
    data: dict = {
        "scope": scope,
        "funnel": [{"key": key, "label": STAGE_LABELS[key], "count": funnel_counts.get(key, 0)} for key in STAGE_KEYS],
        "stats": stats,
        "is_recruiter": is_recruiter(user),
    }
    cache: dict = {}
    if is_recruiter(user):
        owner_filter = {"assigned_to": user_id_of(user)} if scope == "mine" else {}
        call_filter = {"called_by": user_id_of(user)} if scope == "mine" else {}
        stats["calls_today"] = calls_collection.count_documents({**call_filter, "called_at": {"$gte": today_start, "$lt": today_end}})
        overdue = list(followups_collection.find({**owner_filter, "status": "pending", "due_at": {"$lt": now}}).sort("due_at", ASCENDING).limit(50))
        due_today = list(followups_collection.find({**owner_filter, "status": "pending", "due_at": {"$gte": now, "$lt": today_end}}).sort("due_at", ASCENDING).limit(50))
        stats["overdue_followups"] = followups_collection.count_documents({**owner_filter, "status": "pending", "due_at": {"$lt": now}})
        stats["today_followups"] = followups_collection.count_documents({**owner_filter, "status": "pending", "due_at": {"$gte": now, "$lt": today_end}})
        stats["upcoming_followups"] = followups_collection.count_documents({**owner_filter, "status": "pending", "due_at": {"$gte": today_end}})
        maps = _context_maps(overdue + due_today)
        data["overdue_followups"] = [public_followup(item, cache, maps, with_context=True) for item in overdue]
        data["today_followups"] = [public_followup(item, cache, maps, with_context=True) for item in due_today]
        attention = list(applications_collection.find(
            {**app_filter, "status": "active", "unanswered_calls": {"$gte": UNANSWERED_CALL_FLAG_THRESHOLD}}, {"timeline": 0},
        ).sort("last_call_at", DESCENDING).limit(20))
    else:
        attention = []
    pending_decisions = list(applications_collection.find(
        {**app_filter, "status": "active", "stage": "hr_round"}, {"timeline": 0},
    ).sort("last_activity_at", ASCENDING).limit(50))
    related = attention + pending_decisions
    candidates = {
        record["_id"]: record for record in candidates_collection.find({"_id": {"$in": [app["candidate_id"] for app in related]}})
    }
    jobs = {record["_id"]: record for record in jobs_collection.find({"_id": {"$in": [app["job_id"] for app in related]}})}
    data["needs_attention"] = [
        public_application(app, candidate=candidates.get(app["candidate_id"]), job=jobs.get(app["job_id"]), cache=cache) for app in attention
    ]
    data["awaiting_hod_decision"] = [
        public_application(app, candidate=candidates.get(app["candidate_id"]), job=jobs.get(app["job_id"]), cache=cache) for app in pending_decisions
    ]

    # Interviews (Phase 2): today's schedule and feedback still owed.
    from app.recruitment.common import interviews_collection
    from app.recruitment.interviews import _decorate_list

    interview_filter: dict = {} if visible is None else {"job_id": {"$in": visible}}
    if scope == "mine" and is_recruiter(user):
        my_apps = applications_collection.distinct("_id", {**app_filter, "owner_id": user_id_of(user)})
        interview_filter = {"$or": [{"application_id": {"$in": my_apps}}, {"panel.user_id": user_id_of(user)}]}
    todays = list(interviews_collection.find(
        {**interview_filter, "status": {"$in": ["scheduled", "completed"]}, "scheduled_start": {"$gte": today_start, "$lt": today_end}},
    ).sort("scheduled_start", ASCENDING).limit(50))
    data["interviews_today"] = _decorate_list(todays, user)
    stats["interviews_today"] = len(todays)
    stats["feedback_pending"] = interviews_collection.count_documents({
        **interview_filter, "status": "scheduled", "scheduled_end": {"$lt": now}, "panel.feedback_status": "pending",
    })
    # Offers & joining (Phase 3)
    from app.recruitment.common import offers_collection, preboarding_collection

    offer_filter: dict = {} if visible is None else {"job_id": {"$in": visible}}
    pending_offers = list(offers_collection.find({**offer_filter, "status": "pending_approval"}).sort("created_at", ASCENDING).limit(20))
    offer_candidates = {record["_id"]: record for record in candidates_collection.find({"_id": {"$in": [item["candidate_id"] for item in pending_offers]}}, {"name": 1})}
    offer_jobs = {record["_id"]: record for record in jobs_collection.find({"_id": {"$in": [item["job_id"] for item in pending_offers]}}, {"title": 1, "hod_id": 1, "budget_max": 1})}
    data["offers_pending_approval"] = [{
        "id": str(item["_id"]), "application_id": str(item["application_id"]), "candidate_id": str(item["candidate_id"]),
        "candidate_name": offer_candidates.get(item["candidate_id"], {}).get("name"), "job_title": offer_jobs.get(item["job_id"], {}).get("title"),
        "annual_ctc": item.get("annual_ctc"), "budget_max": item.get("budget_max"),
        "is_my_approval": offer_jobs.get(item["job_id"], {}).get("hod_id") == user_id_of(user),
    } for item in pending_offers]
    stats["offers_pending_approval"] = len(pending_offers)
    stats["offers_out"] = offers_collection.count_documents({**offer_filter, "status": "sent"})
    stats["documents_to_verify"] = preboarding_collection.count_documents({**offer_filter, "status": "submitted"})
    stats["results_pending"] = interviews_collection.count_documents({
        **interview_filter, "status": "scheduled", "scheduled_end": {"$lt": now},
    })
    return data


# ---------------------------------------------------------------------------
# Reminder sweep (called from the backend scheduler loop)
# ---------------------------------------------------------------------------
def process_due_followup_reminders(limit: int = 200) -> dict:
    """Send one in-app reminder per follow-up when it falls due."""
    from app.notifications import create_system_notification

    now = utc_now()
    sent = 0
    due = list(followups_collection.find({"status": "pending", "reminded_at": None, "due_at": {"$lte": now}}).sort("due_at", ASCENDING).limit(limit))
    if not due:
        return {"reminders": 0}
    maps = _context_maps(due)
    for item in due:
        # Claim first so concurrent workers never send the same reminder twice.
        claimed = followups_collection.update_one({"_id": item["_id"], "reminded_at": None}, {"$set": {"reminded_at": now}})
        if not claimed.modified_count:
            continue
        context = _with_context({}, item, maps)
        name = (context.get("candidate") or {}).get("name") or "candidate"
        job_title = (context.get("job") or {}).get("title") or "a job"
        type_label = FOLLOWUP_TYPES.get(item.get("type"), "Follow-up")
        try:
            create_system_notification(
                title=f"Follow-up due: {name}",
                message=f"{type_label} follow-up with {name} for {job_title} is due now." + (f" Note: {item['note']}" if item.get("note") else ""),
                validity=timedelta(days=3),
                event_key=f"recruitment:followup-due:{item['_id']}:{_aware(item['due_at']).isoformat()}",
                user_ids=[item["assigned_to"]],
                action_url="/recruitment/follow-ups",
            )
            sent += 1
        except Exception:  # noqa: BLE001
            logger.exception("Recruitment follow-up reminder failed.")
    return {"reminders": sent}

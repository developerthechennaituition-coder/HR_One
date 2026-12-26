"""Candidate applications: pipeline board, stage/status moves and notes.

Rules enforced here:
* Only the job's HOD can move an application to *Selected* (final approval).
* Offer / joining stages are reachable only after that HOD selection.
* Putting an application on hold, rejecting or withdrawing it needs a reason.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo import DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.recruitment.common import (
    APPLICATION_STATUSES, POST_SELECTION_STAGES, STAGE_KEYS, STAGE_LABELS, STATUSES_REQUIRING_REASON,
    UNANSWERED_CALL_FLAG_THRESHOLD, applications_collection, candidates_collection, clean_text,
    followups_collection, is_hod, is_recruiter, jobs_collection, parse_oid, recruitment_manager,
    recruitment_reader, serialize, user_brief, user_id_of, utc_now, visible_job_ids,
)

router = APIRouter()

SELECTION_SOURCE_STAGES = {"interview", "hr_round"}


class ApplicationCreatePayload(BaseModel):
    candidate_id: str
    job_id: str


class ApplicationMovePayload(BaseModel):
    stage: Literal["applied", "screening", "shortlisted", "interview", "hr_round", "selected", "offered", "offer_accepted", "joined"] | None = None
    status: Literal["active", "on_hold", "rejected", "withdrawn"] | None = None
    reason: str | None = Field(default=None, max_length=150)
    remark: str | None = Field(default=None, max_length=2000)


class ApplicationUpdatePayload(BaseModel):
    owner_id: str | None = None
    rating: int | None = Field(default=None, ge=0, le=5)


class NotePayload(BaseModel):
    note: str = Field(min_length=1, max_length=5000)


def _timeline_entry(kind: str, user_id: str, **values) -> dict:
    return {"type": kind, "by": user_id, "at": utc_now(), **{key: value for key, value in values.items() if value is not None}}


def public_application(app: dict, *, candidate: dict | None = None, job: dict | None = None,
                       cache: dict | None = None, include_timeline: bool = False) -> dict:
    data = serialize({key: value for key, value in app.items() if key != "timeline"})
    data["stage_label"] = STAGE_LABELS.get(app.get("stage"), app.get("stage"))
    data["status_label"] = APPLICATION_STATUSES.get(app.get("status"), app.get("status"))
    data["owner"] = user_brief(app.get("owner_id"), cache)
    data["selected_by_user"] = user_brief(app.get("selected_by"), cache)
    data["needs_attention"] = app.get("status") == "active" and int(app.get("unanswered_calls") or 0) >= UNANSWERED_CALL_FLAG_THRESHOLD
    if job is None:
        job = jobs_collection.find_one({"_id": app["job_id"]}, {"title": 1, "job_code": 1, "hod_id": 1})
    if job:
        data["job"] = {"id": str(job["_id"]), "title": job.get("title"), "job_code": job.get("job_code"), "hod_id": job.get("hod_id")}
    if candidate is not None:
        data["candidate"] = {
            "id": str(candidate["_id"]),
            "name": candidate.get("name"),
            "mobile": candidate.get("mobile"),
            "email": candidate.get("email"),
            "current_company": candidate.get("current_company"),
            "total_experience": candidate.get("total_experience"),
            "expected_ctc": candidate.get("expected_ctc"),
            "notice_period_days": candidate.get("notice_period_days"),
            "source": candidate.get("source"),
            "has_resume": bool(candidate.get("resume")),
        }
    if include_timeline:
        data["timeline"] = [
            {**serialize(entry), "by_user": user_brief(entry.get("by"), cache)}
            for entry in sorted(app.get("timeline", []), key=lambda entry: entry.get("at"), reverse=True)
        ]
    return data


def create_application_record(candidate: dict, job: dict, user: dict) -> dict:
    if job.get("status") != "open":
        raise HTTPException(409, "Candidates can only be added to an open job.")
    now = utc_now()
    document = {
        "candidate_id": candidate["_id"],
        "job_id": job["_id"],
        "stage": "applied",
        "status": "active",
        "owner_id": user_id_of(user),
        "rating": None,
        "unanswered_calls": 0,
        "call_count": 0,
        "last_call_at": None,
        "last_call_outcome": None,
        "next_followup_at": None,
        "selected_at": None,
        "selected_by": None,
        "status_reason": None,
        "created_by": user_id_of(user),
        "created_at": now,
        "updated_at": now,
        "last_activity_at": now,
        "timeline": [_timeline_entry("created", user_id_of(user), to="applied", remark=f"Added to {job.get('title')}")],
    }
    try:
        result = applications_collection.insert_one(document)
    except DuplicateKeyError as error:
        raise HTTPException(409, "This candidate is already in this job's pipeline.") from error
    document["_id"] = result.inserted_id
    return public_application(document, candidate=candidate, job=job)


def get_visible_application(application_id: str, user: dict) -> tuple[dict, dict]:
    app = applications_collection.find_one({"_id": parse_oid(application_id, "Application")})
    if not app:
        raise HTTPException(404, "Application not found")
    job = jobs_collection.find_one({"_id": app["job_id"]})
    visible = visible_job_ids(user)
    if not job or (visible is not None and job["_id"] not in visible):
        raise HTTPException(404, "Application not found")
    return app, job


def _sync_job_filled(job: dict) -> None:
    filled = applications_collection.count_documents({"job_id": job["_id"], "stage": "joined", "status": "active"})
    update: dict = {"filled": filled, "updated_at": utc_now()}
    if filled >= int(job.get("openings") or 1) and job.get("status") == "open":
        update["status"] = "filled"
    elif filled < int(job.get("openings") or 1) and job.get("status") == "filled":
        update["status"] = "open"
    jobs_collection.update_one({"_id": job["_id"]}, {"$set": update})


def _notify_hod_for_decision(app: dict, job: dict, candidate: dict | None) -> None:
    if not job.get("hod_id"):
        return
    try:
        from app.notifications import create_system_notification

        create_system_notification(
            title="Candidate awaiting your final decision",
            message=f"{(candidate or {}).get('name', 'A candidate')} for {job.get('title')} ({job.get('job_code')}) has reached the HR Round.",
            validity=timedelta(days=14),
            event_key=f"recruitment:hod-decision:{app['_id']}:{utc_now().strftime('%Y%m%d%H%M%S')}",
            user_ids=[job["hod_id"]],
            action_url="/recruitment/jobs",
        )
    except Exception:  # noqa: BLE001 - notification failure must not block the pipeline move
        import logging

        logging.getLogger(__name__).exception("Recruitment HOD notification failed.")


def plan_move(app: dict, job: dict, user: dict, payload: ApplicationMovePayload) -> dict:
    """Validate a move and return the Mongo $set document (pure rules, no writes)."""
    target_stage = payload.stage or app.get("stage")
    target_status = payload.status or app.get("status")
    reason = clean_text(payload.reason, 150) or None
    remark = clean_text(payload.remark, 2000) or None
    if target_stage == app.get("stage") and target_status == app.get("status"):
        raise HTTPException(422, "Nothing to change.")
    if target_stage not in STAGE_KEYS:
        raise HTTPException(422, "Unknown stage.")

    user_is_job_hod = is_hod(user) and job.get("hod_id") == user_id_of(user)
    if not is_recruiter(user) and not user_is_job_hod:
        raise HTTPException(403, "You cannot change this application.")
    if job.get("status") not in {"open", "filled"} and target_status == "active":
        raise HTTPException(409, "This job is not open. Reopen it before moving candidates.")

    stage_changed = target_stage != app.get("stage")
    if user_is_job_hod and not is_recruiter(user):
        # An HOD only gives the final decision: select, hold or reject.
        if stage_changed and target_stage != "selected":
            raise HTTPException(403, "HOD can only select, hold or reject a candidate.")
        if target_status not in {"active", "on_hold", "rejected"}:
            raise HTTPException(403, "HOD can only select, hold or reject a candidate.")

    if app.get("status") != "active" and stage_changed and target_status != "active":
        raise HTTPException(409, "Reactivate the application before changing its stage.")

    if target_stage == "selected" and stage_changed:
        if not user_is_job_hod:
            raise HTTPException(403, "Only the job's HOD can give final selection approval.")
        if app.get("stage") not in SELECTION_SOURCE_STAGES:
            raise HTTPException(409, "A candidate can be selected only from the Interview or HR Round stage.")

    selected = bool(app.get("selected_at"))
    if target_stage in POST_SELECTION_STAGES and not selected:
        raise HTTPException(409, "The HOD must select this candidate before the offer or joining stages.")
    if stage_changed and target_stage in POST_SELECTION_STAGES:
        # These stages are driven by the offer and conversion workflows, not by hand.
        from app.recruitment.common import offers_collection

        requirement = {
            "offered": ({"status": {"$in": ["sent", "accepted"]}}, "Send an offer to move the candidate to Offer Released."),
            "offer_accepted": ({"status": "accepted"}, "The candidate accepts the offer through their offer link."),
        }.get(target_stage)
        if target_stage == "joined":
            if not (app.get("conversion") or {}).get("completed_at"):
                raise HTTPException(409, "Use Convert to Employee to mark the candidate as joined.")
        elif requirement and not offers_collection.find_one({"application_id": app["_id"], **requirement[0]}, {"_id": 1}):
            raise HTTPException(409, requirement[1])
    if (app.get("conversion") or {}).get("user_id") and (stage_changed or target_status != app.get("status")):
        raise HTTPException(409, "This candidate has been converted to an employee; manage them in Employee Master.")

    if target_status in STATUSES_REQUIRING_REASON and target_status != app.get("status") and not reason:
        raise HTTPException(422, f"Select a reason to mark the application {APPLICATION_STATUSES[target_status]}.")

    moving_back_from_selection = (
        stage_changed and selected
        and STAGE_KEYS.index(target_stage) < STAGE_KEYS.index("selected")
    )
    if moving_back_from_selection and not remark:
        raise HTTPException(422, "Enter a remark: moving back clears the HOD's selection.")

    now = utc_now()
    update: dict = {"stage": target_stage, "status": target_status, "updated_at": now, "last_activity_at": now}
    if target_status != app.get("status"):
        update["status_reason"] = reason if target_status != "active" else None
    if target_stage == "selected" and stage_changed:
        update["selected_at"] = now
        update["selected_by"] = user_id_of(user)
    if moving_back_from_selection:
        update["selected_at"] = None
        update["selected_by"] = None
    return update


@router.post("/applications", status_code=201)
def add_candidate_to_job(payload: ApplicationCreatePayload, user: dict = Depends(recruitment_manager)):
    candidate = candidates_collection.find_one({"_id": parse_oid(payload.candidate_id, "Candidate")})
    if not candidate:
        raise HTTPException(404, "Candidate not found")
    job = jobs_collection.find_one({"_id": parse_oid(payload.job_id, "Job")})
    if not job:
        raise HTTPException(404, "Job not found")
    return create_application_record(candidate, job, user)


@router.get("/jobs/{job_id}/pipeline")
def job_pipeline(
    job_id: str,
    include_closed: bool = Query(default=False),
    user: dict = Depends(recruitment_reader),
):
    from app.recruitment.jobs import get_visible_job

    job = get_visible_job(job_id, user)
    query: dict = {"job_id": job["_id"]}
    if not include_closed:
        query["status"] = {"$in": ["active", "on_hold"]}
    applications = list(applications_collection.find(query, {"timeline": 0}).sort("last_activity_at", DESCENDING))
    candidates = {
        record["_id"]: record
        for record in candidates_collection.find({"_id": {"$in": [app["candidate_id"] for app in applications]}})
    }
    cache: dict = {}
    from app.recruitment.common import interviews_collection

    next_interviews: dict = {}
    for interview in interviews_collection.find(
        {"job_id": job["_id"], "status": "scheduled"}, {"application_id": 1, "scheduled_start": 1, "round_name": 1},
    ).sort("scheduled_start", 1):
        next_interviews.setdefault(interview["application_id"], interview)
    columns = {key: [] for key in STAGE_KEYS}
    for app in applications:
        item = public_application(app, candidate=candidates.get(app["candidate_id"], {"_id": app["candidate_id"]}), job=job, cache=cache)
        upcoming = next_interviews.get(app["_id"])
        item["next_interview"] = serialize({"id": upcoming["_id"], "start": upcoming["scheduled_start"], "round_name": upcoming["round_name"]}) if upcoming else None
        columns.setdefault(app["stage"], []).append(item)
    return {
        "job": {"id": str(job["_id"]), "title": job.get("title"), "job_code": job.get("job_code"), "status": job.get("status"), "hod_id": job.get("hod_id")},
        "columns": [{"key": key, "label": STAGE_LABELS[key], "items": columns.get(key, [])} for key in STAGE_KEYS],
        "can_manage": is_recruiter(user),
        "is_job_hod": is_hod(user) and job.get("hod_id") == user_id_of(user),
    }


@router.get("/applications/{application_id}")
def get_application(application_id: str, user: dict = Depends(recruitment_reader)):
    app, job = get_visible_application(application_id, user)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]})
    return public_application(app, candidate=candidate, job=job, include_timeline=True)


@router.post("/applications/{application_id}/move")
def move_application(application_id: str, payload: ApplicationMovePayload, user: dict = Depends(recruitment_reader)):
    app, job = get_visible_application(application_id, user)
    update = plan_move(app, job, user, payload)
    entry = _timeline_entry(
        "move", user_id_of(user),
        from_stage=app.get("stage"), to_stage=update["stage"],
        from_status=app.get("status"), to_status=update["status"],
        reason=clean_text(payload.reason, 150) or None, remark=clean_text(payload.remark, 2000) or None,
    )
    updated = applications_collection.find_one_and_update(
        {"_id": app["_id"], "stage": app.get("stage"), "status": app.get("status")},
        {"$set": update, "$push": {"timeline": entry}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This application was changed by someone else. Refresh and try again.")
    if update["status"] in {"rejected", "withdrawn"}:
        followups_collection.update_many(
            {"application_id": app["_id"], "status": "pending"},
            {"$set": {"status": "cancelled", "closed_at": utc_now(), "closed_by": user_id_of(user)}},
        )
        applications_collection.update_one({"_id": app["_id"]}, {"$set": {"next_followup_at": None}})
        updated["next_followup_at"] = None
        from app.recruitment.interviews import cancel_open_interviews

        cancel_open_interviews(app["_id"], user, f"Application {update['status']}: {clean_text(payload.reason, 150) or 'closed'}")
        from app.recruitment.offers import withdraw_live_offers

        withdraw_live_offers(app["_id"], user, f"Application {update['status']}")
    elif "selected_at" in update and update["selected_at"] is None and app.get("selected_at"):
        # Moving back below Selected clears the HOD's decision; an offer made on
        # that decision must not stay acceptable, or the HOD rule is bypassed.
        from app.recruitment.offers import withdraw_live_offers

        withdraw_live_offers(app["_id"], user, "Candidate moved back before HOD selection")
    if "joined" in {app.get("stage"), update["stage"]} or app.get("status") != update["status"]:
        _sync_job_filled(job)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]})
    if update["stage"] == "hr_round" and app.get("stage") != "hr_round" and update["status"] == "active":
        _notify_hod_for_decision(updated, job, candidate)
    return public_application(updated, candidate=candidate, job=job, include_timeline=True)


@router.patch("/applications/{application_id}")
def update_application(application_id: str, payload: ApplicationUpdatePayload, user: dict = Depends(recruitment_manager)):
    app, job = get_visible_application(application_id, user)
    update: dict = {"updated_at": utc_now()}
    fields = payload.model_fields_set
    if "owner_id" in fields:
        from app.recruitment.common import RECRUITER_ROLES, active_user_ids_with_roles

        if not payload.owner_id or not active_user_ids_with_roles([payload.owner_id], RECRUITER_ROLES):
            raise HTTPException(422, "Owner must be an active HR Admin user.")
        update["owner_id"] = payload.owner_id
    if "rating" in fields:
        update["rating"] = payload.rating or None
    updated = applications_collection.find_one_and_update({"_id": app["_id"]}, {"$set": update}, return_document=ReturnDocument.AFTER)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]})
    return public_application(updated, candidate=candidate, job=job, include_timeline=True)


@router.post("/applications/{application_id}/notes", status_code=201)
def add_note(application_id: str, payload: NotePayload, user: dict = Depends(recruitment_reader)):
    app, job = get_visible_application(application_id, user)
    note = payload.note.strip()
    if not note:
        raise HTTPException(422, "Note cannot be empty.")
    now = utc_now()
    updated = applications_collection.find_one_and_update(
        {"_id": app["_id"]},
        {"$push": {"timeline": _timeline_entry("note", user_id_of(user), remark=note)}, "$set": {"last_activity_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]})
    return public_application(updated, candidate=candidate, job=job, include_timeline=True)

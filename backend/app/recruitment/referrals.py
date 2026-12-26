"""Employee referrals and the public careers page."""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from typing import Literal
from urllib.parse import quote

from bson import Binary
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from pymongo import DESCENDING, ReturnDocument

from app.recruitment.common import (
    RESUME_MAX_BYTES, STAGE_LABELS, applications_collection, candidate_files_collection, candidates_collection,
    clean_text, current_user, jobs_collection, normalize_email, parse_oid, recruitment_manager, serialize,
    submissions_collection, user_brief, user_id_of, utc_now, validate_mobile,
)
from app.recruitment.intake import (
    add_application, default_owner, detect_resume, find_existing, insert_candidate, notify_recruiters, store_resume,
)
from app.recruitment.offers import public_router

router = APIRouter()

# What a referrer sees: progress, never interview notes or rejection reasons.
REFERRAL_PROGRESS = {
    "applied": "Under review", "screening": "Under review", "shortlisted": "Interviewing", "interview": "Interviewing",
    "hr_round": "Interviewing", "selected": "Final stage", "offered": "Final stage", "offer_accepted": "Final stage",
    "joined": "Hired",
}


def _open_job(job_id: str) -> dict:
    job = jobs_collection.find_one({"_id": parse_oid(job_id, "Job"), "status": "open"})
    if not job:
        raise HTTPException(404, "This job is not open.")
    return job


def _job_card(job: dict) -> dict:
    return {
        "id": str(job["_id"]), "job_code": job.get("job_code"), "title": job.get("title"),
        "department_name": job.get("department_name"), "location": job.get("location"), "work_mode": job.get("work_mode"),
        "employment_type": job.get("employment_type"), "experience_min": job.get("experience_min"),
        "experience_max": job.get("experience_max"), "skills": job.get("skills") or [], "description": job.get("description"),
        "openings": max(int(job.get("openings") or 1) - int(job.get("filled") or 0), 0),
        "posted_at": serialize(job.get("created_at")),
    }


async def _read_resume(resume: UploadFile | None, required: bool) -> tuple[bytes, str, str] | None:
    if resume is None or not resume.filename:
        if required:
            raise HTTPException(422, "Please attach a resume.")
        return None
    content = await resume.read(RESUME_MAX_BYTES + 1)
    filename, mime = detect_resume(content, resume.filename)
    return content, filename, mime


def _queue_for_review(*, channel: str, job: dict, match: dict, fields: dict, resume: tuple[bytes, str, str] | None,
                      referrer: dict | None = None) -> dict:
    """Park a submission that matches an existing candidate for HR review.

    The matched profile is never changed here: an anonymous applicant (or a
    referrer) must not be able to alter someone else's record or enrol them.
    """
    now = utc_now()
    document = {
        "channel": channel, "status": "pending", "job_id": job["_id"], "matched_candidate_id": match["_id"],
        "referrer_user_id": user_id_of(referrer) if referrer else None, "resume_file_id": None,
        "created_at": now, "reviewed_by": None, "reviewed_at": None, "review_note": None, **fields,
    }
    document["_id"] = submissions_collection.insert_one(document).inserted_id
    if resume:
        file_id = candidate_files_collection.insert_one({
            "candidate_id": None, "submission_id": document["_id"], "kind": "submission_resume", "file_name": resume[1],
            "content_type": resume[2], "size": len(resume[0]), "data": Binary(resume[0]), "uploaded_by": None, "uploaded_at": now,
        }).inserted_id
        submissions_collection.update_one({"_id": document["_id"]}, {"$set": {"resume_file_id": file_id}})
    via = f"a referral by {referrer.get('name')}" if referrer else "the careers page"
    notify_recruiters(job, f"Application to review: {fields.get('name')}",
                      f"{fields.get('name')} came in through {via} for {job.get('title')} with contact details that match an "
                      f"existing candidate ({match.get('name')}). Review it under Candidates → Applications to review.",
                      f"recruitment:submission:{document['_id']}")
    return document


# ---------------------------------------------------------------------------
# Employee referrals (any active employee)
# ---------------------------------------------------------------------------
@router.get("/referrals/jobs")
def referral_jobs(_user: dict = Depends(current_user)):
    jobs = jobs_collection.find({"status": "open"}).sort("created_at", DESCENDING).limit(200)
    return {"items": [_job_card(job) for job in jobs]}


@router.post("/referrals", status_code=201)
async def refer_candidate(
    job_id: str = Form(...),
    name: str = Form(..., min_length=2, max_length=120),
    mobile: str = Form(..., max_length=20),
    email: str | None = Form(default=None, max_length=160),
    relationship: str | None = Form(default=None, max_length=80),
    note: str | None = Form(default=None, max_length=2000),
    resume: UploadFile | None = File(default=None),
    user: dict = Depends(current_user),
):
    job = _open_job(job_id)
    normalized_mobile = validate_mobile(mobile)
    normalized_email = normalize_email(email)
    resume_data = await _read_resume(resume, required=False)
    me = user_id_of(user)
    relation = clean_text(relationship, 80)
    match = find_existing(normalized_mobile, normalized_email)
    if match:
        # Same answer as a new referral, so the referrer learns nothing about
        # whether this person is already in the hiring system; HR reviews it.
        queued = _queue_for_review(channel="referral", job=job, match=match, resume=resume_data, referrer=user, fields={
            "name": clean_text(name, 120), "mobile": normalized_mobile, "email": normalized_email,
            "relationship": relation or None, "note": (note or "").strip() or None,
        })
        return {"id": str(queued["_id"]), "name": queued["name"], "job_title": job.get("title"), "progress": "Under review"}
    candidate = insert_candidate({
        "name": clean_text(name, 120), "mobile": normalized_mobile, "alternate_mobile": None, "email": normalized_email,
        "current_company": None, "current_designation": None, "total_experience": None, "relevant_experience": None,
        "current_ctc": None, "expected_ctc": None, "notice_period_days": None, "current_location": None,
        "preferred_location": None, "source": "Referral", "source_detail": f"Referred by {user.get('name')}",
        "referrer_user_id": me, "referred_job_id": job["_id"], "referral_relationship": relation or None, "skills": [],
        "notes": (note or "").strip() or None, "consent_at": None, "created_by": me,
    })
    if resume_data:
        store_resume(candidate, resume_data[0], resume_data[1], resume_data[2], me)
    add_application(candidate, job, default_owner(job), me, f"Referred by {user.get('name')}" + (f" ({relation})" if relation else ""))
    notify_recruiters(job, f"New referral: {candidate['name']}",
                      f"{user.get('name')} referred {candidate['name']} for {job.get('title')} ({job.get('job_code')}).",
                      f"recruitment:referral:{candidate['_id']}")
    return {"id": str(candidate["_id"]), "name": candidate["name"], "job_title": job.get("title"), "progress": "Under review"}


@router.get("/referrals/mine")
def my_referrals(user: dict = Depends(current_user)):
    me = user_id_of(user)
    referred = list(candidates_collection.find({"referrer_user_id": me}, {"name": 1, "created_at": 1, "referred_job_id": 1}).sort("created_at", DESCENDING).limit(200))
    # Only the application the employee referred the person for — never other
    # jobs HR later considered them for.
    referred_job = {item["_id"]: item.get("referred_job_id") for item in referred}

    def is_referred_application(app: dict) -> bool:
        job_id = referred_job.get(app["candidate_id"])
        # Older referrals have no referred_job_id: use the application the referrer created.
        return app["job_id"] == job_id if job_id else app.get("created_by") == me

    apps = [app for app in applications_collection.find({"candidate_id": {"$in": list(referred_job)}},
                                                        {"candidate_id": 1, "job_id": 1, "stage": 1, "status": 1, "created_by": 1})
            if is_referred_application(app)]
    jobs = {job["_id"]: job for job in jobs_collection.find({"_id": {"$in": list({app["job_id"] for app in apps})}}, {"title": 1, "job_code": 1})}
    by_candidate: dict = {}
    for app in apps:
        by_candidate.setdefault(app["candidate_id"], []).append(app)
    items = []
    for candidate in referred:
        for app in by_candidate.get(candidate["_id"], []) or [{}]:
            closed = app.get("status") in {"rejected", "withdrawn"}
            items.append({
                "candidate_name": candidate.get("name"),
                "referred_at": serialize(candidate.get("created_at")),
                "job_title": jobs.get(app.get("job_id"), {}).get("title"),
                "job_code": jobs.get(app.get("job_id"), {}).get("job_code"),
                "progress": "Closed" if closed else ("On hold" if app.get("status") == "on_hold" else REFERRAL_PROGRESS.get(app.get("stage"), "Under review")),
            })
    for submission in submissions_collection.find({"referrer_user_id": me, "channel": "referral"}).sort("created_at", DESCENDING).limit(200):
        job = jobs_collection.find_one({"_id": submission["job_id"]}, {"title": 1, "job_code": 1}) or {}
        progress = "Under review"
        if submission["status"] == "dismissed":
            progress = "Closed"
        elif submission["status"] == "added":
            app = applications_collection.find_one({"candidate_id": submission["matched_candidate_id"], "job_id": submission["job_id"]}, {"stage": 1, "status": 1}) or {}
            progress = "Closed" if app.get("status") in {"rejected", "withdrawn"} else REFERRAL_PROGRESS.get(app.get("stage"), "Under review")
        items.append({"candidate_name": submission.get("name"), "referred_at": serialize(submission.get("created_at")),
                      "job_title": job.get("title"), "job_code": job.get("job_code"), "progress": progress})
    items.sort(key=lambda item: item["referred_at"] or "", reverse=True)
    return {"items": items, "hired": sum(1 for item in items if item["progress"] == "Hired")}


# ---------------------------------------------------------------------------
# Public careers page
# ---------------------------------------------------------------------------
_RATE_WINDOW_SECONDS = 600
_RATE_MAX_PER_WINDOW = 5
_rate_lock = threading.Lock()
_rate_hits: dict[str, deque] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    """The caller's address. X-Forwarded-For is client-controlled, so it is only
    believed when the direct peer is a proxy listed in TRUSTED_PROXY_IPS."""
    peer = request.client.host if request.client else "unknown"
    trusted = {value.strip() for value in os.getenv("TRUSTED_PROXY_IPS", "").split(",") if value.strip()}
    if peer in trusted:
        hops = [value.strip() for value in (request.headers.get("x-forwarded-for") or "").split(",") if value.strip()]
        for hop in reversed(hops):  # right-most hop not added by our own proxies
            if hop not in trusted:
                return hop
    return peer


def _rate_limit(request: Request) -> None:
    """Simple per-IP limit on applications (in-process; put a proxy limit in front in production)."""
    client = _client_ip(request)
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[client]
        while hits and now - hits[0] > _RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= _RATE_MAX_PER_WINDOW:
            raise HTTPException(429, "Too many applications from this connection. Please try again later.")
        hits.append(now)


def _careers_job(job_code: str) -> dict:
    job = jobs_collection.find_one({"job_code": job_code, "status": "open", "publish_on_careers": True})
    if not job:
        raise HTTPException(404, "This position is no longer open.")
    return job


@public_router.get("/careers/jobs")
def careers_jobs():
    from app.payslip_pdf import _company_snapshot

    jobs = jobs_collection.find({"status": "open", "publish_on_careers": True}).sort("created_at", DESCENDING).limit(200)
    return {"company_name": _company_snapshot(None).get("name"), "items": [_job_card(job) for job in jobs]}


@public_router.get("/careers/jobs/{job_code}")
def careers_job(job_code: str):
    from app.payslip_pdf import _company_snapshot

    return {"company_name": _company_snapshot(None).get("name"), "job": _job_card(_careers_job(job_code))}


@public_router.post("/careers/jobs/{job_code}/apply", status_code=201)
async def careers_apply(
    request: Request,
    job_code: str,
    name: str = Form(..., min_length=2, max_length=120),
    mobile: str = Form(..., max_length=20),
    email: str = Form(..., max_length=160),
    current_company: str | None = Form(default=None, max_length=150),
    total_experience: float | None = Form(default=None, ge=0, le=60),
    notice_period_days: int | None = Form(default=None, ge=0, le=365),
    current_location: str | None = Form(default=None, max_length=150),
    consent: bool = Form(...),
    website: str | None = Form(default=None),  # honeypot: real people never fill this hidden field
    resume: UploadFile = File(...),
):
    if website:
        return {"ok": True}  # silently drop bots
    if not consent:
        raise HTTPException(422, "Please agree to the privacy notice to apply.")
    job = _careers_job(job_code)
    _rate_limit(request)
    normalized_mobile = validate_mobile(mobile)
    normalized_email = normalize_email(email)
    if not normalized_email:
        raise HTTPException(422, "Enter a valid email address.")
    content, filename, mime = await _read_resume(resume, required=True)
    generic = {"ok": True, "message": "Thank you for applying! Our team will review your profile and contact you if it's a match."}
    match = find_existing(normalized_mobile, normalized_email)
    if match:
        # Never modify or enrol an existing candidate from an anonymous form:
        # anyone who knows their email/mobile could otherwise do it. HR decides.
        _queue_for_review(channel="careers", job=job, match=match, resume=(content, filename, mime), fields={
            "name": clean_text(name, 120), "mobile": normalized_mobile, "email": normalized_email,
            "current_company": clean_text(current_company, 150) or None, "total_experience": total_experience,
            "notice_period_days": notice_period_days, "current_location": clean_text(current_location, 150) or None,
        })
        return generic
    candidate = insert_candidate({
        "name": clean_text(name, 120), "mobile": normalized_mobile, "alternate_mobile": None, "email": normalized_email,
        "current_company": clean_text(current_company, 150) or None, "current_designation": None,
        "total_experience": total_experience, "relevant_experience": None, "current_ctc": None, "expected_ctc": None,
        "notice_period_days": notice_period_days, "current_location": clean_text(current_location, 150) or None,
        "preferred_location": None, "source": "Company Website", "source_detail": "Careers page", "referrer_user_id": None,
        "skills": [], "notes": None, "consent_at": utc_now(), "created_by": None,
    })
    store_resume(candidate, content, filename, mime, None)
    created = add_application(candidate, job, default_owner(job), None, "Applied through the careers page")
    if created:
        notify_recruiters(job, f"New application: {candidate.get('name')}",
                          f"{candidate.get('name')} applied for {job.get('title')} ({job.get('job_code')}) on the careers page.",
                          f"recruitment:careers:{created['_id']}")
    # Same answer whether or not they were already known, so the page reveals nothing about other people.
    return generic


# ---------------------------------------------------------------------------
# HR review queue for submissions that matched an existing candidate
# ---------------------------------------------------------------------------
class SubmissionDecision(BaseModel):
    note: str | None = Field(default=None, max_length=500)


def _get_submission(submission_id: str) -> dict:
    record = submissions_collection.find_one({"_id": parse_oid(submission_id, "Submission")})
    if not record:
        raise HTTPException(404, "Submission not found")
    return record


def _public_submission(record: dict, cache: dict) -> dict:
    data = serialize({key: value for key, value in record.items() if key != "resume_file_id"})
    data["has_resume"] = bool(record.get("resume_file_id"))
    match = candidates_collection.find_one({"_id": record["matched_candidate_id"]}, {"name": 1, "mobile": 1, "email": 1}) or {}
    data["matched_candidate"] = {"id": str(record["matched_candidate_id"]), "name": match.get("name"), "mobile": match.get("mobile"), "email": match.get("email")}
    job = jobs_collection.find_one({"_id": record["job_id"]}, {"title": 1, "job_code": 1, "status": 1}) or {}
    data["job"] = {"id": str(record["job_id"]), "title": job.get("title"), "job_code": job.get("job_code"), "status": job.get("status")}
    data["referrer"] = user_brief(record.get("referrer_user_id"), cache)
    data["already_in_job"] = bool(applications_collection.find_one({"candidate_id": record["matched_candidate_id"], "job_id": record["job_id"]}, {"_id": 1}))
    data["reviewed_by_user"] = user_brief(record.get("reviewed_by"), cache)
    return data


@router.get("/submissions")
def list_submissions(status: Literal["pending", "added", "dismissed"] = Query(default="pending"), _user: dict = Depends(recruitment_manager)):
    cache: dict = {}
    records = list(submissions_collection.find({"status": status}).sort("created_at", DESCENDING).limit(200))
    return {"items": [_public_submission(record, cache) for record in records],
            "pending": submissions_collection.count_documents({"status": "pending"})}


def _close_submission(record: dict, user: dict, status: str, note: str | None) -> dict:
    updated = submissions_collection.find_one_and_update(
        {"_id": record["_id"], "status": "pending"},
        {"$set": {"status": status, "reviewed_by": user_id_of(user), "reviewed_at": utc_now(), "review_note": clean_text(note, 500) or None}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This submission has already been reviewed.")
    return _public_submission(updated, {})


@router.post("/submissions/{submission_id}/add")
def add_submission_to_job(submission_id: str, payload: SubmissionDecision, user: dict = Depends(recruitment_manager)):
    """HR confirmed it is the same person: add the existing candidate to the job."""
    record = _get_submission(submission_id)
    if record.get("status") != "pending":
        raise HTTPException(409, "This submission has already been reviewed.")
    job = jobs_collection.find_one({"_id": record["job_id"], "status": "open"})
    if not job:
        raise HTTPException(409, "This job is no longer open. Dismiss the submission instead.")
    candidate = candidates_collection.find_one({"_id": record["matched_candidate_id"]})
    if not candidate:
        raise HTTPException(409, "The matched candidate no longer exists.")
    via = "a referral" if record["channel"] == "referral" else "the careers page"
    add_application(candidate, job, default_owner(job) or user_id_of(user), user_id_of(user), f"Applied through {via} (reviewed by HR)")
    return _close_submission(record, user, "added", payload.note)


@router.post("/submissions/{submission_id}/dismiss")
def dismiss_submission(submission_id: str, payload: SubmissionDecision, user: dict = Depends(recruitment_manager)):
    return _close_submission(_get_submission(submission_id), user, "dismissed", payload.note)


@router.get("/submissions/{submission_id}/resume")
def submission_resume(submission_id: str, _user: dict = Depends(recruitment_manager)):
    record = _get_submission(submission_id)
    stored = candidate_files_collection.find_one({"_id": record.get("resume_file_id"), "submission_id": record["_id"]}) if record.get("resume_file_id") else None
    if not stored:
        raise HTTPException(404, "No resume was attached.")
    return Response(content=bytes(stored["data"]), media_type=stored.get("content_type") or "application/octet-stream", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(stored.get('file_name') or 'resume')}",
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })

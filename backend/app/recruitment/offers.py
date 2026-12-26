"""Offers: drafting, budget approval by the HOD, sending, and the candidate's response.

Rules
* An offer can only be made after the job's HOD has selected the candidate.
* Annual CTC above the job's budget maximum needs the job HOD's approval.
* One live offer per application; issuing a revision supersedes the previous one
  (its portal link stops working).
* The candidate responds through a private portal link (random token, stored hashed).
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator
from pymongo import DESCENDING, ReturnDocument

from app.recruitment import mailer
from app.recruitment.common import (
    LIVE_OFFER_STATUSES, OFFER_DECLINE_REASONS, OFFER_STATUSES, PORTAL_VALID_AFTER_JOINING, _aware,
    applications_collection, candidates_collection, clean_text, current_user, is_hod, is_recruiter, jobs_collection,
    offers_collection, org_today, parse_oid, serialize, user_brief, user_id_of, users_collection, utc_now,
    visible_job_ids,
)
from app.recruitment.offer_pdf import build_offer_pdf
from app.timezone import ORG_TIMEZONE

router = APIRouter()
public_router = APIRouter(prefix="/api/public/recruitment", tags=["Recruitment (candidate portal)"])
logger = logging.getLogger(__name__)

OFFERABLE_STAGES = {"selected", "offered", "offer_accepted"}
CTC_TOLERANCE_PER_YEAR = 12.0  # rounding slack: ₹1 per month


# ---------------------------------------------------------------------------
# Payloads
# ---------------------------------------------------------------------------
class OfferComponent(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    monthly_amount: float = Field(ge=0, le=99_999_999)
    category: Literal["earning", "deduction"] = "earning"


class OfferPayload(BaseModel):
    designation_name: str = Field(min_length=2, max_length=150)
    department_name: str | None = Field(default=None, max_length=150)
    annual_ctc: float = Field(gt=0, le=999_999_999)
    components: list[OfferComponent] = Field(min_length=1, max_length=30)
    joining_date: date
    expires_on: date
    work_location: str | None = Field(default=None, max_length=200)
    work_mode: Literal["Work From Office", "Work From Home", "Hybrid"] = "Work From Office"
    employment_type: Literal["Full Time", "Part Time", "Contract", "Internship"] = "Full Time"
    probation_months: int = Field(default=0, ge=0, le=24)
    reporting_manager_id: str | None = None
    additional_terms: str | None = Field(default=None, max_length=4000)
    signatory_name: str | None = Field(default=None, max_length=120)
    signatory_title: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def _consistent(self):
        earnings = sum(item.monthly_amount for item in self.components if item.category == "earning")
        if earnings <= 0:
            raise ValueError("Add at least one earning component.")
        if abs(round(earnings * 12, 2) - self.annual_ctc) > CTC_TOLERANCE_PER_YEAR:
            raise ValueError(f"Monthly earnings × 12 (₹{earnings * 12:,.2f}) must equal the annual CTC (₹{self.annual_ctc:,.2f}).")
        if len({item.name.strip().casefold() for item in self.components}) != len(self.components):
            raise ValueError("Component names must be unique.")
        return self


class ApprovalPayload(BaseModel):
    decision: Literal["approve", "reject"]
    remark: str | None = Field(default=None, max_length=1000)


class WithdrawPayload(BaseModel):
    reason: str = Field(min_length=2, max_length=500)


class RespondPayload(BaseModel):
    decision: Literal["accept", "decline"]
    accepted_name: str | None = Field(default=None, max_length=120)
    decline_reason: str | None = Field(default=None, max_length=80)
    comments: str | None = Field(default=None, max_length=1000)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def portal_url(token: str) -> str:
    base = os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/")
    return f"{base}/candidate-portal?token={quote(token)}"


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, datetime.max.time().replace(microsecond=0), tzinfo=ORG_TIMEZONE).astimezone(timezone.utc)


def _application_job(application_id: str, user: dict) -> tuple[dict, dict]:
    app = applications_collection.find_one({"_id": parse_oid(application_id, "Application")})
    job = jobs_collection.find_one({"_id": app["job_id"]}) if app else None
    visible = visible_job_ids(user) if (is_recruiter(user) or is_hod(user)) else []
    if not app or not job or not (is_recruiter(user) or (visible is not None and job["_id"] in visible)):
        raise HTTPException(404, "Application not found")
    return app, job


def _job_hod(job: dict, user: dict) -> bool:
    return is_hod(user) and job.get("hod_id") == user_id_of(user)


def _get_offer(offer_id: str, user: dict) -> tuple[dict, dict, dict]:
    offer = offers_collection.find_one({"_id": parse_oid(offer_id, "Offer")})
    if not offer:
        raise HTTPException(404, "Offer not found")
    app, job = _application_job(str(offer["application_id"]), user)
    return offer, app, job


def _notify(user_ids: list[str | None], title: str, message: str, event_key: str, action_url: str = "/recruitment/jobs") -> None:
    recipients = [value for value in dict.fromkeys(user_ids) if value]
    if not recipients:
        return
    try:
        from app.notifications import create_system_notification

        create_system_notification(title=title, message=message, validity=timedelta(days=14), event_key=event_key,
                                   user_ids=recipients, action_url=action_url)
    except Exception:  # noqa: BLE001
        logger.exception("Offer notification failed: %s", title)


def _move_stage(app: dict, user_id: str | None, to_stage: str, remark: str) -> None:
    if app.get("stage") == to_stage:
        return
    now = utc_now()
    applications_collection.update_one({"_id": app["_id"]}, {
        "$set": {"stage": to_stage, "updated_at": now, "last_activity_at": now},
        "$push": {"timeline": {"type": "move", "by": user_id, "at": now, "from_stage": app.get("stage"), "to_stage": to_stage,
                               "from_status": app.get("status"), "to_status": app.get("status"), "remark": remark}},
    })


def _timeline(app_id: ObjectId, user_id: str | None, remark: str, **values) -> None:
    applications_collection.update_one({"_id": app_id}, {
        "$push": {"timeline": {"type": "offer", "by": user_id, "at": utc_now(), "remark": remark,
                               **{key: value for key, value in values.items() if value is not None}}},
        "$set": {"last_activity_at": utc_now()},
    })


def expire_if_due(offer: dict) -> dict:
    """Lazily expire a sent offer whose acceptance window has closed."""
    if offer.get("status") == "sent" and offer.get("expires_at") and _aware(offer["expires_at"]) < utc_now():
        updated = offers_collection.find_one_and_update(
            {"_id": offer["_id"], "status": "sent"},
            {"$set": {"status": "expired", "updated_at": utc_now()},
             "$push": {"history": {"action": "expired", "at": utc_now()}}},
            return_document=ReturnDocument.AFTER,
        )
        if updated:
            _timeline(offer["application_id"], None, f"Offer v{offer.get('version')} expired without a response")
            app = applications_collection.find_one({"_id": offer["application_id"]}, {"owner_id": 1}) or {}
            candidate = candidates_collection.find_one({"_id": offer["candidate_id"]}, {"name": 1}) or {}
            _notify([app.get("owner_id")], f"Offer expired: {candidate.get('name')}",
                    f"{candidate.get('name')} did not respond to the {offer.get('designation_name')} offer before it expired.",
                    f"recruitment:offer:{offer['_id']}:expired")
            return updated
    return offer


def public_offer(offer: dict, user: dict | None = None, cache: dict | None = None) -> dict:
    data = serialize({key: value for key, value in offer.items() if key not in {"portal_token_hash"}})
    data["status_label"] = OFFER_STATUSES.get(offer.get("status"))
    data["created_by_user"] = user_brief(offer.get("created_by"), cache)
    data["approved_by_user"] = user_brief(offer.get("approved_by"), cache)
    data["reporting_manager"] = user_brief(offer.get("reporting_manager_id"), cache)
    data["has_portal_link"] = bool(offer.get("portal_token_hash"))
    return data


def _offer_document(payload: OfferPayload, app: dict, job: dict, user: dict, version: int) -> dict:
    today = org_today()
    if payload.joining_date < today:
        raise HTTPException(422, "Date of joining cannot be in the past.")
    if payload.expires_on < today:
        raise HTTPException(422, "Offer expiry cannot be in the past.")
    if payload.expires_on > payload.joining_date:
        raise HTTPException(422, "The offer must expire on or before the date of joining.")
    manager_name = None
    if payload.reporting_manager_id:
        if not ObjectId.is_valid(payload.reporting_manager_id):
            raise HTTPException(422, "Reporting manager not found.")
        manager = users_collection.find_one({"_id": ObjectId(payload.reporting_manager_id), "is_active": True}, {"name": 1})
        if not manager:
            raise HTTPException(422, "Reporting manager must be an active employee.")
        manager_name = manager.get("name")
    budget_max = job.get("budget_max")
    over_budget = bool(budget_max) and payload.annual_ctc > float(budget_max)
    if over_budget and not job.get("hod_id"):
        raise HTTPException(422, "This offer is above budget and needs HOD approval, but the job has no HOD.")
    now = utc_now()
    return {
        "application_id": app["_id"],
        "candidate_id": app["candidate_id"],
        "job_id": job["_id"],
        "version": version,
        "reference": f"OFR-{job.get('job_code', 'JOB')}-{str(app['_id'])[-5:].upper()}-V{version}",
        "designation_name": clean_text(payload.designation_name, 150),
        "department_name": clean_text(payload.department_name, 150) or None,
        "annual_ctc": round(payload.annual_ctc, 2),
        "components": [{"name": clean_text(item.name, 80), "monthly_amount": round(item.monthly_amount, 2), "category": item.category}
                       for item in payload.components],
        "joining_date": payload.joining_date.isoformat(),
        "expires_on": payload.expires_on.isoformat(),
        "expires_at": _end_of_day(payload.expires_on),
        "issue_date": org_today().isoformat(),
        "work_location": clean_text(payload.work_location, 200) or None,
        "work_mode": payload.work_mode,
        "employment_type": payload.employment_type,
        "probation_months": payload.probation_months,
        "reporting_manager_id": payload.reporting_manager_id or None,
        "reporting_manager_name": manager_name,
        "additional_terms": (payload.additional_terms or "").strip() or None,
        "signatory_name": clean_text(payload.signatory_name, 120) or user.get("name"),
        "signatory_title": clean_text(payload.signatory_title, 120) or "Human Resources",
        "budget_max": budget_max,
        "over_budget": over_budget,
        "status": "pending_approval" if over_budget else "approved",
        "approved_by": None,
        "approved_at": None,
        "approval_remark": None,
        "portal_token_hash": None,
        "sent_at": None,
        "responded_at": None,
        "accepted_name": None,
        "decline_reason": None,
        "candidate_comments": None,
        "created_by": user_id_of(user),
        "created_at": now,
        "updated_at": now,
        "history": [{"action": "created", "by": user_id_of(user), "at": now, "over_budget": over_budget}],
    }


# ---------------------------------------------------------------------------
# HR / HOD endpoints
# ---------------------------------------------------------------------------
@router.get("/applications/{application_id}/offers")
def list_offers(application_id: str, user: dict = Depends(current_user)):
    app, job = _application_job(application_id, user)
    offers = [expire_if_due(item) for item in offers_collection.find({"application_id": app["_id"]}).sort("version", DESCENDING)]
    cache: dict = {}
    live = next((item for item in offers if item.get("status") in LIVE_OFFER_STATUSES), None)
    return {
        "offers": [public_offer(item, user, cache) for item in offers],
        "live_offer_id": str(live["_id"]) if live else None,
        # A sent offer the candidate still holds while a revision is drafted or approved.
        "held_offer_id": next((str(item["_id"]) for item in offers if item.get("status") == "sent" and item is not live), None),
        "budget": {"min": job.get("budget_min"), "max": job.get("budget_max")},
        "can_create": is_recruiter(user) and app.get("status") == "active" and app.get("stage") in OFFERABLE_STAGES
                      and not (live and live.get("status") == "accepted"),
        "is_job_hod": _job_hod(job, user),
        "can_manage": is_recruiter(user),
        "decline_reasons": OFFER_DECLINE_REASONS,
        "defaults": {
            "designation_name": job.get("designation_name") or job.get("title"),
            "department_name": job.get("department_name"),
            "work_location": job.get("location"),
            "work_mode": job.get("work_mode") or "Work From Office",
            "employment_type": job.get("employment_type") or "Full Time",
            "expected_ctc": (candidates_collection.find_one({"_id": app["candidate_id"]}, {"expected_ctc": 1}) or {}).get("expected_ctc"),
        },
    }


@router.post("/applications/{application_id}/offers", status_code=201)
def create_offer(application_id: str, payload: OfferPayload, user: dict = Depends(current_user)):
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can prepare offers.")
    app, job = _application_job(application_id, user)
    if app.get("status") != "active":
        raise HTTPException(409, "Only an active application can receive an offer.")
    if app.get("stage") not in OFFERABLE_STAGES or not app.get("selected_at"):
        raise HTTPException(409, "The HOD must select the candidate before an offer can be made.")
    if offers_collection.find_one({"application_id": app["_id"], "status": "accepted"}, {"_id": 1}):
        raise HTTPException(409, "The candidate has already accepted an offer. Withdraw it before issuing a new one.")
    latest = offers_collection.find_one({"application_id": app["_id"]}, sort=[("version", DESCENDING)])
    document = _offer_document(payload, app, job, user, int((latest or {}).get("version") or 0) + 1)
    # Unsent drafts are replaced now. An offer the candidate already holds stays
    # valid until this revision is actually sent (or if the HOD rejects it).
    _supersede(app["_id"], user, document["version"], statuses=["pending_approval", "approved"])
    document["_id"] = offers_collection.insert_one(document).inserted_id
    # Older answered offers (declined, expired, superseded) must not stay reachable from old emails.
    offers_collection.update_many({"application_id": app["_id"], "_id": {"$ne": document["_id"]}, "status": {"$ne": "sent"}},
                                  {"$set": {"portal_token_hash": None}})
    _timeline(app["_id"], user_id_of(user),
              f"Offer v{document['version']} prepared: ₹{document['annual_ctc']:,.0f} CTC"
              + (" (above budget — sent to HOD for approval)" if document["over_budget"] else ""))
    if document["over_budget"]:
        candidate = candidates_collection.find_one({"_id": app["candidate_id"]}, {"name": 1}) or {}
        _notify([job.get("hod_id")], f"Offer approval needed: {candidate.get('name')}",
                f"Offer of ₹{document['annual_ctc']:,.0f} for {job.get('title')} is above the budget of ₹{float(job.get('budget_max')):,.0f}.",
                f"recruitment:offer:{document['_id']}:approval")
    return public_offer(document, user)


def _supersede(application_id: ObjectId, user: dict | None, by_version: int, statuses: list[str], exclude: ObjectId | None = None) -> None:
    query: dict = {"application_id": application_id, "status": {"$in": statuses}}
    if exclude is not None:
        query["_id"] = {"$ne": exclude}
    offers_collection.update_many(query, {
        "$set": {"status": "superseded", "portal_token_hash": None, "updated_at": utc_now()},
        "$push": {"history": {"action": "superseded", "by": user_id_of(user) if user else None, "at": utc_now(), "by_version": by_version}},
    })


@router.post("/offers/{offer_id}/approval")
def approve_offer(offer_id: str, payload: ApprovalPayload, user: dict = Depends(current_user)):
    offer, app, job = _get_offer(offer_id, user)
    if not _job_hod(job, user):
        raise HTTPException(403, "Only the job's HOD can approve an over-budget offer.")
    if offer.get("status") != "pending_approval":
        raise HTTPException(409, "This offer is not awaiting approval.")
    remark = clean_text(payload.remark, 1000) or None
    if payload.decision == "reject" and not remark:
        raise HTTPException(422, "Enter a remark when rejecting an offer.")
    status = "approved" if payload.decision == "approve" else "rejected"
    now = utc_now()
    updated = offers_collection.find_one_and_update(
        {"_id": offer["_id"], "status": "pending_approval"},
        {"$set": {"status": status, "approved_by": user_id_of(user), "approved_at": now, "approval_remark": remark, "updated_at": now},
         "$push": {"history": {"action": status, "by": user_id_of(user), "at": now, "remark": remark}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This offer was changed by someone else. Refresh and try again.")
    _timeline(app["_id"], user_id_of(user), f"HOD {'approved' if status == 'approved' else 'rejected'} offer v{offer['version']}", reason=remark)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]}, {"name": 1}) or {}
    _notify([offer.get("created_by"), app.get("owner_id")], f"Offer {status}: {candidate.get('name')}",
            f"The HOD {status} the ₹{offer['annual_ctc']:,.0f} offer for {job.get('title')}." + (f" Remark: {remark}" if remark else ""),
            f"recruitment:offer:{offer['_id']}:{status}")
    return public_offer(updated, user)


@router.get("/offers/{offer_id}/pdf")
def offer_pdf(offer_id: str, user: dict = Depends(current_user)):
    offer, _app, _job = _get_offer(offer_id, user)
    candidate = candidates_collection.find_one({"_id": offer["candidate_id"]}) or {}
    draft = offer.get("status") not in {"sent", "accepted"}
    content = build_offer_pdf(offer, candidate, draft=draft)
    return Response(content=content, media_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename=\"{offer['reference']}{'-DRAFT' if draft else ''}.pdf\"",
        "Cache-Control": "no-store",
    })


def _issue_link(offer: dict) -> str:
    token = secrets.token_urlsafe(32)
    offers_collection.update_one({"_id": offer["_id"]}, {"$set": {"portal_token_hash": hash_token(token)}})
    return token


def _email_offer(offer: dict, candidate: dict, job: dict, token: str) -> str:
    if not candidate.get("email"):
        return "no_email"
    from app.payslip_pdf import _company_snapshot

    company = _company_snapshot(None).get("name") or "our company"
    body = (
        f"Dear {candidate.get('name')},\n\n"
        f"We are delighted to offer you the position of {offer['designation_name']} at {company}.\n\n"
        f"Your offer letter is attached. Please review it and accept or decline using your personal link:\n{portal_url(token)}\n\n"
        f"This offer is valid until {date.fromisoformat(offer['expires_on']).strftime('%d %B %Y')}. "
        "After accepting, you can upload your joining documents through the same link.\n\n"
        "Please do not share this link.\n\nRegards,\nHR Team\n"
    )
    pdf = build_offer_pdf(offer, candidate)
    mailer.send_in_background([candidate["email"]], f"Offer of employment — {offer['designation_name']}", body,
                              attachments=[(f"{offer['reference']}.pdf", pdf, "application/pdf")])
    return "queued" if mailer.smtp_configured() else "not_configured"


@router.post("/offers/{offer_id}/send")
def send_offer(offer_id: str, user: dict = Depends(current_user)):
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can send offers.")
    offer, app, job = _get_offer(offer_id, user)
    if offer.get("status") != "approved":
        raise HTTPException(409, "Only an approved offer can be sent." if offer.get("status") != "pending_approval"
                            else "This offer is waiting for HOD approval.")
    if app.get("status") != "active":
        raise HTTPException(409, "The application is not active.")
    now = utc_now()
    expires_at = _aware(offer["expires_at"])
    if expires_at < now:
        raise HTTPException(409, "The offer's expiry date has passed. Issue a revised offer.")
    updated = offers_collection.find_one_and_update(
        {"_id": offer["_id"], "status": "approved"},
        {"$set": {"status": "sent", "sent_at": now, "issue_date": org_today().isoformat(), "updated_at": now},
         "$push": {"history": {"action": "sent", "by": user_id_of(user), "at": now}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This offer was changed by someone else. Refresh and try again.")
    # The revision replaces the offer the candidate currently holds; its email carries the new link.
    _supersede(app["_id"], user, updated["version"], statuses=["sent"], exclude=updated["_id"])
    token = _issue_link(updated)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]}) or {}
    delivery = _email_offer(updated, candidate, job, token)
    _move_stage(app, user_id_of(user), "offered", f"Offer v{offer['version']} sent")
    _timeline(app["_id"], user_id_of(user), f"Offer v{offer['version']} sent to the candidate")
    data = public_offer(updated, user)
    data.update({"portal_url": portal_url(token), "email_delivery": delivery})
    return data


@router.post("/offers/{offer_id}/resend-link")
def resend_offer_link(offer_id: str, user: dict = Depends(current_user)):
    """Issue a fresh portal link (the previous one stops working) and email it again."""
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can resend offer links.")
    offer, app, job = _get_offer(offer_id, user)
    offer = expire_if_due(offer)
    if offer.get("status") not in {"sent", "accepted"}:
        raise HTTPException(409, "Only a sent or accepted offer has a candidate link.")
    token = _issue_link(offer)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]}) or {}
    delivery = _email_offer(offer, candidate, job, token) if offer["status"] == "sent" else "not_sent"
    offers_collection.update_one({"_id": offer["_id"]}, {"$push": {"history": {"action": "link_reissued", "by": user_id_of(user), "at": utc_now()}}})
    return {"portal_url": portal_url(token), "email_delivery": delivery}


@router.post("/offers/{offer_id}/withdraw")
def withdraw_offer(offer_id: str, payload: WithdrawPayload, user: dict = Depends(current_user)):
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can withdraw offers.")
    offer, app, job = _get_offer(offer_id, user)
    if offer.get("status") not in LIVE_OFFER_STATUSES:
        raise HTTPException(409, "This offer is no longer active.")
    if (app.get("conversion") or {}).get("user_id"):
        raise HTTPException(409, "The candidate has already been converted to an employee.")
    reason = clean_text(payload.reason, 500)
    updated = offers_collection.find_one_and_update(
        {"_id": offer["_id"], "status": offer["status"]},
        {"$set": {"status": "withdrawn", "portal_token_hash": None, "withdraw_reason": reason, "updated_at": utc_now()},
         "$push": {"history": {"action": "withdrawn", "by": user_id_of(user), "at": utc_now(), "reason": reason}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This offer was changed by someone else. Refresh and try again.")
    if app.get("stage") in {"offered", "offer_accepted"}:
        _move_stage(app, user_id_of(user), "selected", f"Offer v{offer['version']} withdrawn")
    _timeline(app["_id"], user_id_of(user), f"Offer v{offer['version']} withdrawn", reason=reason)
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]}) or {}
    if offer.get("status") in {"sent", "accepted"} and candidate.get("email"):
        mailer.send_in_background([candidate["email"]], f"Update on your offer — {offer['designation_name']}",
                                  f"Dear {candidate.get('name')},\n\nWe regret to inform you that the offer for {offer['designation_name']} "
                                  "has been withdrawn. Our HR team will be in touch with you.\n\nRegards,\nHR Team\n")
    return public_offer(updated, user)


def withdraw_live_offers(application_id: ObjectId, user: dict, reason: str) -> int:
    """Withdraw every live offer of an application (its portal link stops working).

    Candidates who had already received an offer are told it was withdrawn.
    """
    withdrawn = 0
    for offer in offers_collection.find({"application_id": application_id, "status": {"$in": list(LIVE_OFFER_STATUSES)}}):
        updated = offers_collection.find_one_and_update(
            {"_id": offer["_id"], "status": offer["status"]},
            {"$set": {"status": "withdrawn", "portal_token_hash": None, "withdraw_reason": reason, "updated_at": utc_now()},
             "$push": {"history": {"action": "withdrawn", "by": user_id_of(user), "at": utc_now(), "reason": reason}}},
        )
        if not updated:
            continue
        withdrawn += 1
        _timeline(application_id, user_id_of(user), f"Offer v{offer.get('version')} withdrawn", reason=reason)
        if offer.get("status") in {"sent", "accepted"}:
            candidate = candidates_collection.find_one({"_id": offer["candidate_id"]}, {"name": 1, "email": 1}) or {}
            if candidate.get("email"):
                mailer.send_in_background([candidate["email"]], f"Update on your offer — {offer.get('designation_name')}",
                                          f"Dear {candidate.get('name')},\n\nThe offer for {offer.get('designation_name')} is no longer valid. "
                                          "Our HR team will be in touch with you.\n\nRegards,\nHR Team\n")
    return withdrawn


# ---------------------------------------------------------------------------
# Candidate portal (no login; private token)
# ---------------------------------------------------------------------------
def resolve_portal(token: str) -> dict:
    if not token or len(token) < 20:
        raise HTTPException(404, "This link is invalid or has expired.")
    offer = offers_collection.find_one({"portal_token_hash": hash_token(token)})
    if not offer or offer.get("status") not in {"sent", "accepted", "declined", "expired"}:
        raise HTTPException(404, "This link is invalid or has expired.")
    offer = expire_if_due(offer)
    if offer.get("status") == "accepted":
        joining = date.fromisoformat(offer["joining_date"])
        if utc_now() > _end_of_day(joining) + PORTAL_VALID_AFTER_JOINING:
            raise HTTPException(404, "This link has expired. Please contact HR.")
    return offer


def portal_offer_view(offer: dict) -> dict:
    from app.payslip_pdf import _company_snapshot

    candidate = candidates_collection.find_one({"_id": offer["candidate_id"]}, {"name": 1}) or {}
    fields = ["reference", "version", "designation_name", "department_name", "annual_ctc", "components", "joining_date",
              "expires_on", "work_location", "work_mode", "employment_type", "probation_months", "reporting_manager_name",
              "additional_terms", "status", "responded_at", "accepted_name", "decline_reason"]
    data = {field: serialize(offer.get(field)) for field in fields}
    data["status_label"] = OFFER_STATUSES.get(offer.get("status"))
    data["candidate_name"] = candidate.get("name")
    data["company_name"] = _company_snapshot(None).get("name")
    data["decline_reasons"] = OFFER_DECLINE_REASONS
    return data


@public_router.get("/portal/{token}")
def portal_home(token: str):
    from app.recruitment.preboarding import portal_preboarding_view

    offer = resolve_portal(token)
    return {"offer": portal_offer_view(offer), "preboarding": portal_preboarding_view(offer) if offer["status"] == "accepted" else None}


@public_router.get("/portal/{token}/offer.pdf")
def portal_offer_pdf(token: str):
    offer = resolve_portal(token)
    candidate = candidates_collection.find_one({"_id": offer["candidate_id"]}) or {}
    return Response(content=build_offer_pdf(offer, candidate), media_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename=\"{offer['reference']}.pdf\"", "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex",
    })


@public_router.post("/portal/{token}/respond")
def portal_respond(token: str, payload: RespondPayload):
    from app.recruitment.preboarding import ensure_preboarding, portal_preboarding_view

    offer = resolve_portal(token)
    if offer.get("status") != "sent":
        raise HTTPException(409, "You have already responded to this offer." if offer.get("status") in {"accepted", "declined"}
                            else "This offer is no longer open for a response.")
    app = applications_collection.find_one({"_id": offer["application_id"]}) or {}
    if app.get("status") != "active":
        raise HTTPException(409, "This offer is no longer open for a response. Please contact HR.")
    candidate = candidates_collection.find_one({"_id": offer["candidate_id"]}) or {}
    now = utc_now()
    if payload.decision == "accept":
        typed = clean_text(payload.accepted_name, 120)
        if len(typed) < 2:
            raise HTTPException(422, "Type your full name to accept the offer.")
        update = {"status": "accepted", "accepted_name": typed}
    else:
        if payload.decline_reason not in OFFER_DECLINE_REASONS:
            raise HTTPException(422, "Select a reason for declining.")
        update = {"status": "declined", "decline_reason": payload.decline_reason}
    comments = (payload.comments or "").strip() or None
    updated = offers_collection.find_one_and_update(
        {"_id": offer["_id"], "status": "sent"},
        {"$set": {**update, "responded_at": now, "candidate_comments": comments, "updated_at": now},
         "$push": {"history": {"action": update["status"], "at": now, "by": None, "reason": update.get("decline_reason"), "comments": comments}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "You have already responded to this offer.")
    job = jobs_collection.find_one({"_id": offer["job_id"]}, {"title": 1, "hod_id": 1}) or {}
    if updated["status"] == "accepted":
        _move_stage(app, None, "offer_accepted", f"Candidate accepted offer v{offer['version']}")
        _timeline(app["_id"], None, f"Candidate accepted offer v{offer['version']} (signed as \"{updated['accepted_name']}\")", reason=comments)
        ensure_preboarding(updated)
        # A revision still being drafted or approved is moot once an offer is accepted.
        _supersede(app["_id"], None, updated["version"], statuses=["pending_approval", "approved"], exclude=updated["_id"])
        _notify([app.get("owner_id"), job.get("hod_id")], f"Offer accepted: {candidate.get('name')}",
                f"{candidate.get('name')} accepted the {offer['designation_name']} offer. Joining on {offer['joining_date']}.",
                f"recruitment:offer:{offer['_id']}:accepted")
    else:
        _timeline(app["_id"], None, f"Candidate declined offer v{offer['version']}", reason=updated["decline_reason"])
        _notify([app.get("owner_id")], f"Offer declined: {candidate.get('name')}",
                f"{candidate.get('name')} declined the {offer['designation_name']} offer ({updated['decline_reason']}). "
                "Revise the offer or close the application.",
                f"recruitment:offer:{offer['_id']}:declined")
    return {"offer": portal_offer_view(updated), "preboarding": portal_preboarding_view(updated) if updated["status"] == "accepted" else None}


def process_offer_expiry(limit: int = 200) -> int:
    expired = 0
    for offer in offers_collection.find({"status": "sent", "expires_at": {"$lt": utc_now()}}).limit(limit):
        if expire_if_due(offer).get("status") == "expired":
            expired += 1
    return expired

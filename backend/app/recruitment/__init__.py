"""Recruitment (ATS) module: jobs, candidates, pipeline, calls, follow-ups, interviews,
offers, pre-boarding, conversion to employee, requisitions, referrals, careers page, bulk import and reports."""
from fastapi import APIRouter

from app.recruitment.activity import process_due_followup_reminders, router as _activity_router
from app.recruitment.applications import router as _applications_router
from app.recruitment.candidates import router as _candidates_router
from app.recruitment.common import ensure_recruitment_indexes
from app.recruitment.conversion import router as _conversion_router
from app.recruitment.interviews import process_interview_reminders, router as _interviews_router
from app.recruitment.jobs import router as _jobs_router
from app.recruitment.offers import process_offer_expiry, public_router, router as _offers_router
from app.recruitment.preboarding import router as _preboarding_router
from app.recruitment.importer import router as _importer_router
from app.recruitment.integrations import router as _integrations_router
from app.recruitment.resume_parser import router as _resume_parser_router
from app.recruitment.referrals import router as _referrals_router
from app.recruitment.reports import router as _reports_router
from app.recruitment.requisitions import router as _requisitions_router

router = APIRouter(prefix="/api/recruitment", tags=["Recruitment"])
for _child in (_jobs_router, _candidates_router, _applications_router, _activity_router, _interviews_router,
               _offers_router, _preboarding_router, _conversion_router, _importer_router, _referrals_router,
               _reports_router, _requisitions_router, _resume_parser_router, _integrations_router):
    router.include_router(_child)

__all__ = [
    "router", "public_router", "ensure_recruitment_indexes", "process_due_followup_reminders",
    "process_interview_reminders", "process_offer_expiry",
]

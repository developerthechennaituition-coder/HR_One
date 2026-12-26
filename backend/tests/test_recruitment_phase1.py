"""Integration tests for Recruitment Phase 1: jobs, candidates, pipeline, calls and follow-ups."""

import asyncio
import io
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_recruitment_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException, UploadFile  # noqa: E402

from app.db.mongodb import client, db  # noqa: E402
from app.recruitment import activity, applications, candidates, common, jobs  # noqa: E402
from app.recruitment.activity import CallPayload, FollowupFields, FollowupReschedulePayload  # noqa: E402
from app.recruitment.applications import ApplicationCreatePayload, ApplicationMovePayload  # noqa: E402
from app.recruitment.candidates import CandidateCreatePayload  # noqa: E402
from app.recruitment.jobs import JobPayload, JobStatusPayload  # noqa: E402


class RecruitmentPhase1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        common.ensure_recruitment_indexes()

    @classmethod
    def tearDownClass(cls):
        if db.name.endswith("_test"):
            client.drop_database(db.name)

    def setUp(self):
        for name in (
            "users", "recruitment_jobs", "candidates", "candidate_files", "candidate_applications",
            "candidate_calls", "candidate_followups", "recruitment_counters", "departments", "designations",
        ):
            db[name].delete_many({})
        self.hr = {"_id": ObjectId(), "name": "Priya HR", "role": "HR Admin", "is_active": True}
        self.hr2 = {"_id": ObjectId(), "name": "Ravi HR", "role": "HR Admin", "is_active": True}
        self.hod = {"_id": ObjectId(), "name": "Kumar HOD", "role": "HR Manager", "is_active": True}
        self.other_hod = {"_id": ObjectId(), "name": "Other HOD", "role": "HR Manager", "is_active": True}
        self.employee = {"_id": ObjectId(), "name": "Emp", "role": "Employee", "is_active": True}
        db["users"].insert_many([dict(u) for u in (self.hr, self.hr2, self.hod, self.other_hod, self.employee)])
        self.department_id = db["departments"].insert_one({"company_id": "C1", "department_name": "Engineering", "is_active": True}).inserted_id
        self.job = jobs.create_job(self._job_payload(), self.hr)

    # ------------------------------------------------------------------ helpers
    def _job_payload(self, **overrides):
        values = {
            "title": "Backend Developer", "department_id": str(self.department_id), "openings": 1,
            "hod_id": str(self.hod["_id"]), "skills": ["Python", "Python", " FastAPI "],
        }
        values.update(overrides)
        return JobPayload(**values)

    def _candidate(self, name="Anitha", mobile="9876543210", email="anitha@example.com", job=True):
        payload = CandidateCreatePayload(
            name=name, mobile=mobile, email=email, source="Naukri", consent_given=True,
            job_id=self.job["id"] if job else None,
        )
        return candidates.create_candidate(payload, self.hr)

    def _move(self, app_id, user, **values):
        return applications.move_application(app_id, ApplicationMovePayload(**values), user)

    def _in(self, **delta):
        return datetime.now(timezone.utc) + timedelta(**delta)

    def _to_hr_round(self, app_id):
        for stage in ("screening", "shortlisted", "interview", "hr_round"):
            self._move(app_id, self.hr, stage=stage)

    # ------------------------------------------------------------------ jobs
    def test_job_gets_code_dedupes_skills_and_requires_hod_to_open(self):
        self.assertEqual(self.job["job_code"], "JOB-0001")
        self.assertEqual(self.job["skills"], ["Python", "FastAPI"])
        self.assertEqual(self.job["department_name"], "Engineering")
        self.assertEqual(self.job["recruiters"][0]["id"], str(self.hr["_id"]))
        with self.assertRaises(HTTPException) as ctx:
            jobs.create_job(self._job_payload(hod_id=None), self.hr)
        self.assertEqual(ctx.exception.status_code, 422)
        draft = jobs.create_job(self._job_payload(hod_id=None, status="draft"), self.hr)
        self.assertEqual(draft["job_code"], "JOB-0002")

    def test_hod_only_sees_own_jobs_and_employees_are_forbidden(self):
        jobs.create_job(self._job_payload(title="Other", hod_id=str(self.other_hod["_id"])), self.hr)
        self.assertEqual(len(jobs.list_jobs(None, None, self.hr)["items"]), 2)
        own = jobs.list_jobs(None, None, self.hod)["items"]
        self.assertEqual([item["title"] for item in own], ["Backend Developer"])
        with self.assertRaises(HTTPException) as ctx:
            jobs.get_job(self.job["id"], self.other_hod)
        self.assertEqual(ctx.exception.status_code, 404)
        with patch.object(common, "authenticate_token", return_value=self.employee):
            with self.assertRaises(HTTPException) as ctx:
                common.recruitment_reader("Bearer token")
        self.assertEqual(ctx.exception.status_code, 403)
        with patch.object(common, "authenticate_token", return_value=self.hod):
            with self.assertRaises(HTTPException) as ctx:
                common.recruitment_manager("Bearer token")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_closing_job_needs_remark(self):
        with self.assertRaises(HTTPException):
            jobs.change_job_status(self.job["id"], JobStatusPayload(status="closed"), self.hr)
        closed = jobs.change_job_status(self.job["id"], JobStatusPayload(status="closed", remark="Budget freeze"), self.hr)
        self.assertEqual(closed["status"], "closed")

    # ------------------------------------------------------------------ candidates
    def test_candidate_created_with_application_and_duplicates_show_history(self):
        created = self._candidate(mobile="+91 98765 43210")
        self.assertEqual(created["mobile"], "9876543210")
        self.assertEqual(created["application"]["stage"], "applied")
        self.assertIsNotNone(created["consent_at"])
        with self.assertRaises(HTTPException) as ctx:
            self._candidate(name="Anitha R", mobile="09876543210", email="new@example.com")
        self.assertEqual(ctx.exception.status_code, 409)
        duplicate = ctx.exception.detail["duplicates"][0]
        self.assertEqual(duplicate["id"], created["id"])
        self.assertEqual(duplicate["applications"][0]["job_title"], "Backend Developer")
        with self.assertRaises(HTTPException):
            self._candidate(name="Other", mobile="9000000000", email="ANITHA@example.com")
        found = candidates.check_duplicates("98765-43210", None, None, self.hr)["items"]
        self.assertEqual(len(found), 1)

    def test_same_candidate_cannot_be_added_twice_to_one_job(self):
        created = self._candidate()
        with self.assertRaises(HTTPException) as ctx:
            applications.add_candidate_to_job(ApplicationCreatePayload(candidate_id=created["id"], job_id=self.job["id"]), self.hr)
        self.assertEqual(ctx.exception.status_code, 409)

    def test_hod_sees_only_candidates_in_their_jobs(self):
        self._candidate()
        self._candidate(name="Loose", mobile="9111111111", email="loose@example.com", job=False)
        self.assertEqual(candidates.list_candidates(None, None, None, None, None, 1, 25, self.hr)["total"], 2)
        self.assertEqual(candidates.list_candidates(None, None, None, None, None, 1, 25, self.hod)["total"], 1)
        self.assertEqual(candidates.list_candidates(None, None, None, None, None, 1, 25, self.other_hod)["total"], 0)
        self.assertEqual(candidates.list_candidates("91111", None, None, None, None, 1, 25, self.hr)["total"], 1)

    def test_resume_upload_validates_content_and_replaces_previous_file(self):
        created = self._candidate()
        fake = UploadFile(file=io.BytesIO(b"not a pdf"), filename="cv.pdf")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(candidates.upload_resume(created["id"], fake, self.hr))
        self.assertEqual(ctx.exception.status_code, 422)
        for _ in range(2):
            real = UploadFile(file=io.BytesIO(b"%PDF-1.4 resume"), filename="Anitha CV.pdf")
            asyncio.run(candidates.upload_resume(created["id"], real, self.hr))
        self.assertEqual(db["candidate_files"].count_documents({}), 1)
        response = candidates.download_resume(created["id"], self.hod)
        self.assertEqual(response.body, b"%PDF-1.4 resume")
        self.assertEqual(response.media_type, "application/pdf")

    # ------------------------------------------------------------------ pipeline rules
    def test_only_job_hod_can_select_and_only_from_interview_or_hr_round(self):
        app_id = self._candidate()["application"]["id"]
        self._move(app_id, self.hr, stage="screening")
        with self.assertRaises(HTTPException) as ctx:
            self._move(app_id, self.hod, stage="selected")
        self.assertEqual(ctx.exception.status_code, 409)
        self._move(app_id, self.hr, stage="shortlisted")
        self._move(app_id, self.hr, stage="interview")
        self._move(app_id, self.hr, stage="hr_round")
        with self.assertRaises(HTTPException) as ctx:
            self._move(app_id, self.hr, stage="selected")
        self.assertEqual(ctx.exception.status_code, 403)
        with self.assertRaises(HTTPException) as ctx:
            self._move(app_id, self.other_hod, stage="selected")
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:
            self._move(app_id, self.hod, stage="shortlisted")
        self.assertEqual(ctx.exception.status_code, 403)
        selected = self._move(app_id, self.hod, stage="selected", remark="Strong fit")
        self.assertEqual(selected["stage"], "selected")
        self.assertEqual(selected["selected_by"], str(self.hod["_id"]))
        self.assertEqual(selected["timeline"][0]["to_stage"], "selected")

    def test_offer_stages_need_selection_and_moving_back_clears_it(self):
        app_id = self._candidate()["application"]["id"]
        self._to_hr_round(app_id)
        with self.assertRaises(HTTPException) as ctx:
            self._move(app_id, self.hr, stage="offered")
        self.assertEqual(ctx.exception.status_code, 409)
        self._move(app_id, self.hod, stage="selected")
        with self.assertRaises(HTTPException):
            self._move(app_id, self.hr, stage="hr_round")  # remark required
        back = self._move(app_id, self.hr, stage="hr_round", remark="Re-evaluate compensation")
        self.assertIsNone(back["selected_at"])
        with self.assertRaises(HTTPException):
            self._move(app_id, self.hr, stage="selected")  # only the HOD selects

    def test_offer_and_joining_stages_follow_the_workflows(self):
        # Since Phase 3 these stages are reached by sending an offer, the
        # candidate accepting it, and Convert to Employee (see phase 3 tests).
        app_id = self._candidate()["application"]["id"]
        self._to_hr_round(app_id)
        self._move(app_id, self.hod, stage="selected")
        for stage, message in (("offered", "Send an offer"), ("offer_accepted", "accepts the offer"), ("joined", "Convert to Employee")):
            with self.assertRaises(HTTPException) as ctx:
                self._move(app_id, self.hr, stage=stage)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn(message, ctx.exception.detail)

    def test_reject_needs_reason_and_cancels_pending_followups(self):
        app_id = self._candidate()["application"]["id"]
        activity.create_followup(app_id, FollowupFields(due_at=self._in(hours=2)), self.hr)
        with self.assertRaises(HTTPException) as ctx:
            self._move(app_id, self.hr, status="rejected")
        self.assertEqual(ctx.exception.status_code, 422)
        rejected = self._move(app_id, self.hr, status="rejected", reason="Skills mismatch")
        self.assertEqual(rejected["status_reason"], "Skills mismatch")
        self.assertIsNone(rejected["next_followup_at"])
        self.assertEqual(db["candidate_followups"].count_documents({"status": "cancelled"}), 1)
        with self.assertRaises(HTTPException):
            activity.log_call(app_id, CallPayload(outcome="no_answer"), self.hr)
        with self.assertRaises(HTTPException):
            self._move(app_id, self.hr, stage="screening")
        reactivated = self._move(app_id, self.hr, status="active")
        self.assertIsNone(reactivated["status_reason"])

    def test_hr_round_notifies_job_hod(self):
        app_id = self._candidate()["application"]["id"]
        with patch("app.notifications.create_system_notification") as notify:
            self._to_hr_round(app_id)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.kwargs["user_ids"], [str(self.hod["_id"])])

    # ------------------------------------------------------------------ calls & follow-ups
    def test_connected_call_moves_to_screening_and_unanswered_calls_flag(self):
        app_id = self._candidate()["application"]["id"]
        for expected in (1, 2):
            result = activity.log_call(app_id, CallPayload(outcome="no_answer"), self.hr)
            self.assertEqual(result["application"]["unanswered_calls"], expected)
            self.assertFalse(result["suggest_on_hold"])
        result = activity.log_call(app_id, CallPayload(outcome="switched_off"), self.hr)
        self.assertTrue(result["suggest_on_hold"])
        self.assertEqual(result["application"]["stage"], "applied")
        dashboard = activity.recruitment_dashboard("all", self.hr)
        self.assertEqual(dashboard["stats"]["needs_attention"], 1)
        result = activity.log_call(app_id, CallPayload(outcome="connected_interested", notes="Keen"), self.hr)
        self.assertEqual(result["application"]["unanswered_calls"], 0)
        self.assertEqual(result["application"]["stage"], "screening")
        self.assertEqual(result["application"]["call_count"], 4)

    def test_call_back_requires_followup_and_call_completes_pending(self):
        app_id = self._candidate()["application"]["id"]
        with self.assertRaises(HTTPException):
            activity.log_call(app_id, CallPayload(outcome="call_back"), self.hr)
        with self.assertRaises(HTTPException):
            activity.log_call(app_id, CallPayload(outcome="call_back", next_followup=FollowupFields(due_at=self._in(days=-1))), self.hr)
        self.assertEqual(db["candidate_calls"].count_documents({}), 0)
        due = self._in(hours=3)
        result = activity.log_call(app_id, CallPayload(outcome="call_back", next_followup=FollowupFields(due_at=due, note="After 5pm")), self.hr)
        self.assertEqual(result["followup"]["status"], "pending")
        app = db["candidate_applications"].find_one({"_id": ObjectId(app_id)})
        self.assertEqual(app["next_followup_at"].replace(tzinfo=timezone.utc).replace(microsecond=0), due.replace(microsecond=0))
        activity.log_call(app_id, CallPayload(outcome="connected_interested"), self.hr)
        self.assertEqual(db["candidate_followups"].count_documents({"status": "done"}), 1)
        self.assertIsNone(db["candidate_applications"].find_one({"_id": ObjectId(app_id)})["next_followup_at"])

    def test_followups_assignment_buckets_reschedule_and_complete(self):
        app_id = self._candidate()["application"]["id"]
        with self.assertRaises(HTTPException):
            activity.create_followup(app_id, FollowupFields(due_at=self._in(hours=1), assigned_to=str(self.hod["_id"])), self.hr)
        mine = activity.create_followup(app_id, FollowupFields(due_at=self._in(days=3)), self.hr)
        theirs = activity.create_followup(app_id, FollowupFields(due_at=self._in(days=4), assigned_to=str(self.hr2["_id"])), self.hr)
        db["candidate_followups"].update_one({"_id": ObjectId(mine["id"])}, {"$set": {"due_at": self._in(hours=-2)}})
        self.assertEqual(activity.list_followups("overdue", "mine", 1, 50, self.hr)["total"], 1)
        self.assertEqual(activity.list_followups("upcoming", "mine", 1, 50, self.hr)["total"], 0)
        self.assertEqual(activity.list_followups("upcoming", "all", 1, 50, self.hr)["total"], 1)
        listed = activity.list_followups("overdue", "mine", 1, 50, self.hr)["items"][0]
        self.assertTrue(listed["is_overdue"])
        self.assertEqual(listed["candidate"]["name"], "Anitha")
        dashboard = activity.recruitment_dashboard("mine", self.hr)
        self.assertEqual(dashboard["stats"]["overdue_followups"], 1)
        self.assertEqual(len(dashboard["overdue_followups"]), 1)
        rescheduled = activity.reschedule_followup(mine["id"], FollowupReschedulePayload(due_at=self._in(days=1)), self.hr)
        self.assertFalse(rescheduled["is_overdue"])
        self.assertEqual(len(rescheduled["reschedules"]), 1)
        activity.complete_followup(mine["id"], activity.FollowupClosePayload(note="Spoke"), self.hr)
        with self.assertRaises(HTTPException):
            activity.complete_followup(mine["id"], activity.FollowupClosePayload(), self.hr)
        app = db["candidate_applications"].find_one({"_id": ObjectId(app_id)})
        self.assertEqual(str(app["next_followup_at"])[:16], str(db["candidate_followups"].find_one({"_id": ObjectId(theirs["id"])})["due_at"])[:16])

    def test_due_followup_reminder_is_sent_once(self):
        app_id = self._candidate()["application"]["id"]
        item = activity.create_followup(app_id, FollowupFields(due_at=self._in(minutes=1)), self.hr)
        db["candidate_followups"].update_one({"_id": ObjectId(item["id"])}, {"$set": {"due_at": self._in(minutes=-1)}})
        with patch("app.notifications.create_system_notification") as notify:
            self.assertEqual(activity.process_due_followup_reminders()["reminders"], 1)
            self.assertEqual(activity.process_due_followup_reminders()["reminders"], 0)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.kwargs["user_ids"], [str(self.hr["_id"])])
        self.assertIn("Anitha", notify.call_args.kwargs["title"])

    def test_hod_dashboard_lists_pending_decisions_without_followups(self):
        app_id = self._candidate()["application"]["id"]
        with patch("app.notifications.create_system_notification"):
            self._to_hr_round(app_id)
        dashboard = activity.recruitment_dashboard("mine", self.hod)
        self.assertFalse(dashboard["is_recruiter"])
        self.assertNotIn("overdue_followups", dashboard)
        self.assertEqual([item["id"] for item in dashboard["awaiting_hod_decision"]], [app_id])
        self.assertEqual(activity.recruitment_dashboard("mine", self.other_hod)["awaiting_hod_decision"], [])

    def test_candidate_detail_merges_applications_calls_and_followups(self):
        created = self._candidate()
        app_id = created["application"]["id"]
        activity.log_call(app_id, CallPayload(outcome="connected_interested", next_followup=FollowupFields(due_at=self._in(days=1))), self.hr)
        applications.add_note(app_id, applications.NotePayload(note="Prefers hybrid"), self.hr)
        detail = candidates.get_candidate(created["id"], self.hr)
        self.assertEqual(len(detail["calls"]), 1)
        self.assertEqual(len(detail["followups"]), 1)
        timeline_types = [entry["type"] for entry in detail["applications"][0]["timeline"]]
        self.assertEqual(timeline_types[0], "note")
        self.assertIn("created", timeline_types)
        self.assertTrue(detail["can_manage"])
        pipeline = applications.job_pipeline(self.job["id"], False, self.hr)
        screening = next(column for column in pipeline["columns"] if column["key"] == "screening")
        self.assertEqual(screening["items"][0]["candidate"]["name"], "Anitha")


if __name__ == "__main__":
    unittest.main()

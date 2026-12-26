"""Integration tests for Recruitment Phase 2: interview rounds, panel, feedback, results and reminders."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_recruitment_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app.db.mongodb import client, db  # noqa: E402
from app.recruitment import activity, applications, candidates, common, interviews, jobs  # noqa: E402
from app.recruitment.applications import ApplicationMovePayload  # noqa: E402
from app.recruitment.candidates import CandidateCreatePayload  # noqa: E402
from app.recruitment.interviews import (  # noqa: E402
    ConflictCheckPayload, FeedbackPayload, ReasonPayload, ReschedulePayload, ResultPayload, SchedulePayload,
)
from app.recruitment.jobs import JobPayload, RoundPayload  # noqa: E402
from app.timezone import ORG_TIMEZONE  # noqa: E402

CRITERIA = ["Technical skills", "Communication"]


class RecruitmentPhase2Tests(unittest.TestCase):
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
            "users", "recruitment_jobs", "candidates", "candidate_files", "candidate_applications", "candidate_calls",
            "candidate_followups", "recruitment_counters", "interviews", "interview_feedback", "leave_requests",
            "notifications", "leave_notifications",
        ):
            db[name].delete_many({})
        self.notify = patch("app.notifications.create_system_notification").start()
        self.mail = patch.object(interviews.mailer, "send_in_background").start()
        self.addCleanup(patch.stopall)
        # Keep holiday / weekly-off lookups out of these tests; they are covered by the leave module.
        patch("app.leave._holiday_names", return_value={}).start()
        patch("app.attendance.company_weekly_off_weekdays", return_value=set()).start()

        def user(name, role):
            record = {"_id": ObjectId(), "name": name, "role": role, "is_active": True, "work_email": f"{name.lower()}@co.test"}
            db["users"].insert_one(dict(record))
            return record

        self.hr = user("Priya", "HR Admin")
        self.hod = user("Kumar", "HR Manager")
        self.other_hod = user("Other", "HR Manager")
        self.mgr = user("Ravi", "Employee")
        self.mgr2 = user("Sita", "Employee")
        self.outsider = user("Nobody", "Employee")
        self.job = jobs.create_job(JobPayload(
            title="Backend Developer", hod_id=str(self.hod["_id"]),
            rounds=[
                RoundPayload(key="tech", name="Technical", mode="video", duration_minutes=60, criteria=CRITERIA,
                             default_panel_ids=[str(self.mgr["_id"])]),
                RoundPayload(key="mgr", name="Manager", mode="in_person", duration_minutes=45, criteria=CRITERIA),
            ],
        ), self.hr)
        created = candidates.create_candidate(CandidateCreatePayload(
            name="Anitha", mobile="9876543210", email="anitha@example.com", source="Naukri", job_id=self.job["id"],
            current_ctc=600000, expected_ctc=900000,
        ), self.hr)
        self.candidate_id = created["id"]
        self.app_id = created["application"]["id"]

    # ------------------------------------------------------------------ helpers
    def _at(self, **delta):
        """Org-local naive datetime, as the browser sends it."""
        return (datetime.now(ORG_TIMEZONE) + timedelta(**delta)).replace(tzinfo=None, second=0, microsecond=0)

    def _shortlist(self, app_id=None):
        app_id = app_id or self.app_id
        for stage in ("screening", "shortlisted"):
            applications.move_application(app_id, ApplicationMovePayload(stage=stage), self.hr)

    def _schedule(self, round_key="tech", panel=None, user=None, app_id=None, **overrides):
        values = {
            "round_key": round_key, "scheduled_at": self._at(days=2), "duration_minutes": 60, "mode": "video",
            "meeting_link": "https://meet.example.com/abc", "panel_ids": panel or [str(self.mgr["_id"]), str(self.mgr2["_id"])],
        }
        values.update(overrides)
        return interviews.schedule_interview(app_id or self.app_id, SchedulePayload(**values), user or self.hr)

    def _start_now(self, interview_id, hours_ago=1):
        start = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        db["interviews"].update_one({"_id": ObjectId(interview_id)}, {"$set": {"scheduled_start": start, "scheduled_end": start + timedelta(hours=1)}})

    def _feedback(self, interview_id, user, recommendation="hire", scores=(4, 3)):
        return interviews.submit_feedback(interview_id, FeedbackPayload(
            scores=dict(zip(CRITERIA, scores)), recommendation=recommendation, strengths="Good"), user)

    def _err(self, fn, *args, **kwargs):
        with self.assertRaises(HTTPException) as ctx:
            fn(*args, **kwargs)
        return ctx.exception

    def _app(self):
        return db["candidate_applications"].find_one({"_id": ObjectId(self.app_id)})

    # ------------------------------------------------------------------ rounds
    def test_job_rounds_defaults_and_protection(self):
        self.assertEqual([r["key"] for r in self.job["rounds"]], ["tech", "mgr"])
        self.assertEqual(self.job["rounds"][0]["default_panel"][0]["name"], "Ravi")
        plain = jobs.create_job(JobPayload(title="Ops", hod_id=str(self.hod["_id"])), self.hr)
        self.assertEqual([r["key"] for r in plain["rounds"]], ["technical", "manager"])
        self._shortlist()
        self._schedule()
        error = self._err(jobs.update_job, self.job["id"], JobPayload(
            title="Backend Developer", hod_id=str(self.hod["_id"]), rounds=[RoundPayload(key="mgr", name="Manager")]), self.hr)
        self.assertEqual(error.status_code, 409)
        renamed = jobs.update_job(self.job["id"], JobPayload(
            title="Backend Developer", hod_id=str(self.hod["_id"]),
            rounds=[RoundPayload(key="tech", name="Tech Deep Dive", criteria=CRITERIA), RoundPayload(key="mgr", name="Manager")]), self.hr)
        self.assertEqual(renamed["rounds"][0]["name"], "Tech Deep Dive")

    # ------------------------------------------------------------------ scheduling rules
    def test_schedule_requires_shortlist_order_and_permissions(self):
        self.assertEqual(self._err(self._schedule).status_code, 409)  # still Applied
        self._shortlist()
        self.assertEqual(self._err(self._schedule, user=self.mgr).status_code, 403)
        self.assertEqual(self._err(self._schedule, user=self.other_hod).status_code, 403)
        self.assertEqual(self._err(self._schedule, round_key="mgr").status_code, 409)  # round 1 not passed
        interview = self._schedule(user=self.hod)  # the job's HOD may schedule
        self.assertEqual(self._app()["stage"], "interview")
        self.assertEqual(interview["round_name"], "Technical")
        self.assertEqual(interview["criteria"], CRITERIA)
        self.assertEqual(self._err(self._schedule).status_code, 409)  # already scheduled
        self.notify.assert_called()
        self.assertEqual(set(self.notify.call_args.kwargs["user_ids"]), {str(self.mgr["_id"]), str(self.mgr2["_id"])})

    def test_slot_validation(self):
        self._shortlist()
        self.assertEqual(self._err(self._schedule, scheduled_at=self._at(hours=-2)).status_code, 422)
        self.assertEqual(self._err(self._schedule, meeting_link=None).status_code, 422)
        with self.assertRaises(ValueError):
            SchedulePayload(round_key="tech", scheduled_at=self._at(days=1), panel_ids=["x"], meeting_link="http://insecure")
        self.assertEqual(self._err(self._schedule, mode="in_person", meeting_link=None).status_code, 422)
        self.assertEqual(self._err(self._schedule, panel=[str(ObjectId())]).status_code, 422)
        ok = self._schedule(mode="in_person", meeting_link=None, location="Chennai office, 3rd floor")
        self.assertEqual(ok["mode_label"], "In person")

    def test_conflicts_for_leave_double_booking_and_half_days(self):
        self._shortlist()
        slot = self._at(days=3).replace(hour=10, minute=0)
        day = slot.date().isoformat()
        db["leave_requests"].insert_one({"user_id": str(self.mgr2["_id"]), "status": "approved", "from_date": day, "to_date": day, "day_part": "full_day"})
        error = self._err(self._schedule, scheduled_at=slot)
        self.assertEqual(error.status_code, 409)
        self.assertEqual([c["type"] for c in error.detail["conflicts"]], ["leave"])
        first = self._schedule(scheduled_at=slot, ignore_conflicts=True)
        # Second-half leave does not clash with a 10 AM slot.
        db["leave_requests"].update_one({}, {"$set": {"day_part": "second_half"}})
        second = candidates.create_candidate(CandidateCreatePayload(name="Bala", mobile="9123456780", source="Naukri", job_id=self.job["id"]), self.hr)
        self._shortlist(second["application"]["id"])
        check = interviews.check_conflicts(ConflictCheckPayload(
            application_id=second["application"]["id"], scheduled_at=slot + timedelta(minutes=30), duration_minutes=60,
            panel_ids=[str(self.mgr["_id"]), str(self.mgr2["_id"])]), self.hr)
        types = sorted(c["type"] for c in check["conflicts"])
        self.assertEqual(types, ["panel_busy", "panel_busy"])
        # Candidate overlap is reported too, and excluded when rescheduling the same interview.
        check = interviews.check_conflicts(ConflictCheckPayload(
            application_id=self.app_id, scheduled_at=slot, panel_ids=[], exclude_interview_id=first["id"]), self.hr)
        self.assertEqual(check["conflicts"], [])

    # ------------------------------------------------------------------ feedback
    def test_feedback_rules_and_blind_visibility(self):
        self._shortlist()
        interview = self._schedule()
        iid = interview["id"]
        self.assertEqual(self._err(self._feedback, iid, self.mgr).status_code, 409)  # not started
        self._start_now(iid)
        self.assertEqual(self._err(self._feedback, iid, self.outsider).status_code, 404)
        self.assertEqual(self._err(self._feedback, iid, self.hr).status_code, 403)  # HR not on panel
        with self.assertRaises(HTTPException) as ctx:
            interviews.submit_feedback(iid, FeedbackPayload(scores={"Technical skills": 4}, recommendation="hire"), self.mgr)
        self.assertEqual(ctx.exception.status_code, 422)
        with self.assertRaises(ValueError):
            FeedbackPayload(scores={"Technical skills": 6, "Communication": 3}, recommendation="hire")

        self._feedback(iid, self.mgr, "strong_hire", (5, 4))
        self.assertEqual(self._err(self._feedback, iid, self.mgr).status_code, 409)  # once only
        # Sita has not submitted: blind.
        view = interviews.get_interview(iid, self.mgr2)
        self.assertTrue(view["feedback_hidden"])
        self.assertIsNone(view["feedback"])
        self.assertTrue(view["can_submit_feedback"])
        # Ravi submitted: can see the feedback.
        view = interviews.get_interview(iid, self.mgr)
        self.assertFalse(view["feedback_hidden"])
        self.assertEqual(view["feedback"][0]["average_score"], 4.5)
        # HR and the job's HOD see everything.
        self.assertEqual(len(interviews.get_interview(iid, self.hr)["feedback"]), 1)
        self.assertEqual(len(interviews.application_interviews(self.app_id, self.hod)["interviews"][0]["feedback"]), 1)
        self._feedback(iid, self.mgr2, "hire")
        self.assertEqual(len(interviews.get_interview(iid, self.mgr2)["feedback"]), 2)
        # Owner + HOD told that all feedback is in.
        last = self.notify.call_args.kwargs
        self.assertIn("All feedback in", last["title"])
        self.assertEqual(set(last["user_ids"]), {str(self.hr["_id"]), str(self.hod["_id"])})

    def test_panelist_sees_resume_but_not_salary(self):
        self._shortlist()
        iid = self._schedule()["id"]
        view = interviews.get_interview(iid, self.mgr)
        self.assertNotIn("expected_ctc", view["candidate"])
        self.assertEqual(interviews.get_interview(iid, self.hod)["candidate"]["expected_ctc"], 900000)
        self.assertEqual(self._err(interviews.get_interview, iid, self.outsider).status_code, 404)
        self.assertEqual(self._err(interviews.interview_resume, iid, self.mgr).status_code, 404)  # no resume yet

    # ------------------------------------------------------------------ results
    def test_results_drive_the_pipeline(self):
        self._shortlist()
        tech = self._schedule()["id"]
        self._start_now(tech)
        self.assertEqual(self._err(interviews.record_result, tech, ResultPayload(result="pass"), self.hr).status_code, 409)  # no feedback
        self._feedback(tech, self.mgr)
        self.assertEqual(self._err(interviews.record_result, tech, ResultPayload(result="pass"), self.hr).status_code, 422)  # partial needs remark
        self.assertEqual(self._err(interviews.record_result, tech, ResultPayload(result="pass", remark="x"), self.mgr).status_code, 403)
        result = interviews.record_result(tech, ResultPayload(result="pass", remark="Sita on leave"), self.hr)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self._app()["stage"], "interview")  # not the last round
        self.assertEqual(interviews.application_interviews(self.app_id, self.hr)["next_round_key"], "mgr")
        # Feedback still allowed after the result (late panelist).
        self._feedback(tech, self.mgr2)

        mgr_round = self._schedule("mgr", panel=[str(self.hod["_id"])], mode="in_person", meeting_link=None, location="HQ")["id"]
        self._start_now(mgr_round)
        self._feedback(mgr_round, self.hod, "strong_hire")
        self.notify.reset_mock()
        interviews.record_result(mgr_round, ResultPayload(result="pass"), self.hod)
        self.assertEqual(self._app()["stage"], "hr_round")
        self.assertTrue(any("final decision" in call.kwargs["title"] for call in self.notify.call_args_list))
        self.assertIsNone(interviews.application_interviews(self.app_id, self.hr)["next_round_key"])

    def test_fail_rejects_and_cancels_followups(self):
        self._shortlist()
        tech = self._schedule()["id"]
        activity.create_followup(self.app_id, activity.FollowupFields(due_at=self._at(days=5)), self.hr)
        self._start_now(tech)
        self._feedback(tech, self.mgr, "no_hire", (2, 2))
        self._feedback(tech, self.mgr2, "no_hire", (1, 2))
        interviews.record_result(tech, ResultPayload(result="fail"), self.hr)
        app = self._app()
        self.assertEqual((app["status"], app["status_reason"]), ("rejected", "Failed interview"))
        self.assertEqual(db["candidate_followups"].count_documents({"status": "pending"}), 0)

    def test_rejecting_application_cancels_scheduled_interviews(self):
        self._shortlist()
        iid = self._schedule()["id"]
        applications.move_application(self.app_id, ApplicationMovePayload(status="withdrawn", reason="Not interested"), self.hr)
        self.assertEqual(db["interviews"].find_one({"_id": ObjectId(iid)})["status"], "cancelled")
        self.assertIn("cancelled", self.notify.call_args.kwargs["title"].lower())

    # ------------------------------------------------------------------ reschedule / cancel / no-show
    def test_reschedule_cancel_and_no_show(self):
        self._shortlist()
        iid = self._schedule()["id"]
        updated = interviews.reschedule_interview(iid, ReschedulePayload(
            scheduled_at=self._at(days=4), duration_minutes=30, mode="phone", panel_ids=[str(self.mgr["_id"])], reason="Panel travel"), self.hr)
        self.assertEqual(updated["sequence"], 1)
        self.assertEqual(updated["history"][-1]["action"], "rescheduled")
        self.assertEqual([m["user_id"] for m in updated["panel"]], [str(self.mgr["_id"])])
        removed_calls = [c for c in self.notify.call_args_list if "Removed from interview panel" in c.kwargs["title"]]
        self.assertEqual(removed_calls[0].kwargs["user_ids"], [str(self.mgr2["_id"])])
        self.assertEqual(self._err(interviews.mark_no_show, iid, ReasonPayload(reason="Did not join"), self.hr).status_code, 409)  # future
        self._start_now(iid)
        self._feedback(iid, self.mgr)
        error = self._err(interviews.reschedule_interview, iid, ReschedulePayload(
            scheduled_at=self._at(days=4), mode="phone", panel_ids=[str(self.mgr["_id"])], reason="x x"), self.hr)
        self.assertEqual(error.status_code, 409)

        other = candidates.create_candidate(CandidateCreatePayload(name="Bala", mobile="9123456780", source="Naukri", job_id=self.job["id"]), self.hr)
        self._shortlist(other["application"]["id"])
        second = self._schedule(app_id=other["application"]["id"], scheduled_at=self._at(days=6))["id"]
        self._start_now(second)
        no_show = interviews.mark_no_show(second, ReasonPayload(reason="Did not join"), self.hr)
        self.assertEqual(no_show["status"], "no_show")
        # A no-show round can be scheduled again.
        again = self._schedule(app_id=other["application"]["id"], scheduled_at=self._at(days=7))
        cancelled = interviews.cancel_interview(again["id"], ReasonPayload(reason="Candidate asked"), self.hr)
        self.assertEqual(cancelled["status"], "cancelled")

    # ------------------------------------------------------------------ emails
    def test_invites_go_to_panel_and_candidate_with_calendar(self):
        self._shortlist()
        iid = self._schedule()["id"]
        recipients = [call.args[0] for call in self.mail.call_args_list]
        self.assertIn(["anitha@example.com"], recipients)
        self.assertIn(sorted(["ravi@co.test", "sita@co.test"]), [sorted(r) for r in recipients])
        self.assertIn(b"METHOD:REQUEST", self.mail.call_args_list[-1].args[3])
        self.mail.reset_mock()
        interviews.cancel_interview(iid, ReasonPayload(reason="Position paused", notify_candidate=False), self.hr)
        self.assertEqual(len(self.mail.call_args_list), 1)  # panel only
        self.assertIn(b"METHOD:CANCEL", self.mail.call_args.args[3])

    # ------------------------------------------------------------------ reminders
    def test_reminders_fire_once_and_feedback_escalates(self):
        self._shortlist()
        iid = self._schedule(scheduled_at=self._at(days=2))["id"]
        oid = ObjectId(iid)
        self.notify.reset_mock()
        soon = datetime.now(timezone.utc) + timedelta(minutes=50)
        db["interviews"].update_one({"_id": oid}, {"$set": {"scheduled_start": soon, "scheduled_end": soon + timedelta(hours=1)}})
        first = interviews.process_interview_reminders()
        self.assertEqual((first["day_before"], first["hour_before"]), (1, 1))
        self.assertEqual(interviews.process_interview_reminders()["hour_before"], 0)
        # Panel met three days ago; one feedback outstanding.
        past = datetime.now(timezone.utc) - timedelta(days=3)
        db["interviews"].update_one({"_id": oid}, {"$set": {"scheduled_start": past, "scheduled_end": past + timedelta(hours=1)}})
        self._feedback(iid, self.mgr)
        self.notify.reset_mock()
        summary = interviews.process_interview_reminders()
        self.assertEqual((summary["feedback_reminders"], summary["escalations"]), (1, 1))
        calls = {call.kwargs["title"].split(":")[0]: call.kwargs["user_ids"] for call in self.notify.call_args_list}
        self.assertEqual(calls["Feedback pending"], [str(self.mgr2["_id"])])
        self.assertEqual(set(calls["Overdue interview feedback"]), {str(self.hod["_id"]), str(self.hr["_id"])})
        self.assertEqual(interviews.process_interview_reminders()["escalations"], 0)

    # ------------------------------------------------------------------ lists
    def test_my_interviews_lists_and_dashboard(self):
        self._shortlist()
        iid = self._schedule()["id"]
        self.assertEqual(len(interviews.my_interviews("upcoming", self.mgr)["items"]), 1)
        self.assertEqual(interviews.my_interviews("upcoming", self.outsider)["items"], [])
        self._start_now(iid, hours_ago=2)  # ended an hour ago
        self.assertEqual(interviews.my_interview_summary(self.mgr), {"upcoming": 0, "feedback_due": 1, "total": 1})
        self._feedback(iid, self.mgr)
        self.assertEqual(interviews.my_interview_summary(self.mgr)["feedback_due"], 0)
        today = datetime.now(ORG_TIMEZONE).date()
        self.assertEqual(len(interviews.list_interviews(today - timedelta(days=1), today + timedelta(days=1), None, None, False, self.hod)["items"]), 1)
        self.assertEqual(interviews.list_interviews(today, today, None, None, False, self.other_hod)["items"], [])
        self.assertEqual(self._err(interviews.list_interviews, today, today, None, None, False, self.mgr).status_code, 403)
        pipeline = applications.job_pipeline(self.job["id"], False, self.hr)
        card = next(c for column in pipeline["columns"] for c in column["items"])
        self.assertEqual(card["next_interview"]["round_name"], "Technical")

    def test_r2_fix6_leave_waiting_for_hr_admin_is_a_conflict(self):
        self._shortlist()
        slot = self._at(days=3).replace(hour=10, minute=0)
        day = slot.date().isoformat()
        db["leave_requests"].insert_one({"user_id": str(self.mgr["_id"]), "status": "pending_hr_admin", "from_date": day, "to_date": day, "day_part": "full_day"})
        check = interviews.check_conflicts(ConflictCheckPayload(application_id=self.app_id, scheduled_at=slot, panel_ids=[str(self.mgr["_id"])]), self.hr)
        self.assertEqual([item["type"] for item in check["conflicts"]], ["leave"])
        self.assertIn("pending approval", check["conflicts"][0]["message"])


if __name__ == "__main__":
    unittest.main()

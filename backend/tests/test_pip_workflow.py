"""Integration tests for Performance Improvement Plans (Phase 1).

Run against a throwaway MongoDB database, for example:
    MONGODB_DATABASE=hrms_pip_test python -m unittest tests.test_pip_workflow
The tests skip unless the database name ends with "_test", and drop it afterwards.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_pip_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from pymongo.errors import PyMongoError  # noqa: E402

from app import pip, reporting_manager as rm  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402
from app.session import create_session, revoke_session  # noqa: E402

START = datetime(2027, 1, 4, 5, 0, tzinfo=timezone.utc)  # 10:30 IST, Monday


class PipWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except PyMongoError as exc:
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        pip.ensure_pip_indexes()

    @classmethod
    def tearDownClass(cls):
        client.drop_database(db.name)

    def setUp(self):
        for name in ["users", "employee_details", "pip_plans", "pip_sequences", "notifications",
                     "notification_recipients", "notification_sequences", "attendance"]:
            db[name].delete_many({})
        self.now = START
        clock = patch.object(pip, "company_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

        self.employee = self.make_user("Asha", "Employee")
        self.peer = self.make_user("Priya", "Employee")
        self.manager = self.make_user("Mani", "Employee")
        self.line = self.make_user("Lina", "Employee")
        self.hod = self.make_user("Hari", "HR Manager")
        self.hr = self.make_user("Arun", "HR Admin")
        self.hr_other = self.make_user("Bala", "HR Admin")
        self.assign(self.employee, reporting_manager_id=self.manager, hod_id=self.hod, hr_admin_id=self.hr)
        self.assign(self.peer, reporting_manager_id=self.manager, hr_admin_id=self.hr)
        self.assign(self.manager, reporting_manager_id=self.line, hr_admin_id=self.hr_other)

    # -- helpers ---------------------------------------------------------

    def make_user(self, name, role):
        user = {"_id": ObjectId(), "name": name, "employee_id": f"E-{name}", "role": role, "is_active": True,
                "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc)}
        db["users"].insert_one(user)
        token = create_session(str(user["_id"]))
        self.addCleanup(revoke_session, token)
        user["auth"] = f"Bearer {token}"
        return user

    def assign(self, user, **fields):
        payload = rm.ReportingManagerPayload(**{k: str(v["_id"]) for k, v in fields.items()})
        rm.set_reporting_manager(str(user["_id"]), payload, self.hr["auth"])

    def payload(self, employee=None, duration=30):
        return pip.PipCreatePayload(
            employee_id=str((employee or self.employee)["_id"]),
            reason="Missed delivery deadlines on three consecutive sprints.",
            duration_days=duration,
            goals=[
                {"title": "On-time delivery", "measure": "Sprint tickets closed by deadline", "target": "90%"},
                {"title": "Status updates", "measure": "Daily stand-up notes", "target": "Every working day"},
            ],
        )

    def create(self, actor=None, **kwargs):
        return pip.create_pip(self.payload(**kwargs), (actor or self.manager)["auth"])

    def approve(self, plan):
        return pip.review_pip(plan["id"], pip.ReviewPayload(decision="approve"), self.hr["auth"])

    def assert_http(self, status_code, func, *args, **kwargs):
        with self.assertRaises(HTTPException) as error:
            func(*args, **kwargs)
        self.assertEqual(error.exception.status_code, status_code, error.exception.detail)
        return error.exception.detail

    def inbox(self, user):
        return db["notification_recipients"].count_documents({"user_id": str(user["_id"])})

    # -- tests -----------------------------------------------------------

    def test_full_happy_path(self):
        plan = self.create()
        self.assertEqual(plan["status"], "pending_hr_review")
        self.assertEqual(plan["pip_id"], "PIP-0001")
        self.assertEqual(self.inbox(self.hr), 1)
        self.assertEqual(self.inbox(self.employee), 0, "employee must not be told before HR approves")

        plan = self.approve(plan)
        self.assertEqual(plan["status"], "active")
        self.assertEqual((plan["start_date"], plan["end_date"]), ("2027-01-04", "2027-02-02"))
        self.assertTrue(plan["goals_locked"])
        self.assertEqual(self.inbox(self.employee), 1)
        if pip._NOTIFICATIONS_SUPPORT_LINKS:
            notification = db["notifications"].find_one({"event_key": {"$regex": "^pip:PIP-0001:issued:"}})
            self.assertEqual(notification["action_url"], "/performance-plans")

        plan = pip.acknowledge_pip(plan["id"], pip.CommentPayload(comment="Understood"), self.employee["auth"])
        self.assertEqual(plan["acknowledgement"]["status"], "acknowledged")
        self.assertFalse(plan["acknowledgement"]["late"])

        ratings = [{"goal_id": g["goal_id"], "rating": "at_risk"} for g in plan["goals"]]
        plan = pip.add_check_in(plan["id"], pip.CheckInPayload(ratings=ratings, note="Week 1"), self.manager["auth"])
        check_in_id = plan["check_ins"][0]["check_in_id"]
        plan = pip.respond_to_check_in(plan["id"], check_in_id, pip.ResponsePayload(response="Will improve"), self.employee["auth"])
        self.assertEqual(plan["check_ins"][0]["employee_response"], "Will improve")
        self.assert_http(409, pip.respond_to_check_in, plan["id"], check_in_id,
                         pip.ResponsePayload(response="again"), self.employee["auth"])

        # Too early to recommend.
        self.assertFalse(plan["actions"]["can_recommend"])
        self.assert_http(409, pip.recommend_outcome, plan["id"],
                         pip.RecommendPayload(outcome="successful", summary="ok"), self.manager["auth"])
        self.now = datetime(2027, 2, 2, 5, 0, tzinfo=timezone.utc)
        plan = pip.recommend_outcome(plan["id"], pip.RecommendPayload(outcome="successful", summary="Targets met"), self.manager["auth"])
        self.assertEqual(plan["status"], "pending_final_review")
        self.assert_http(403, pip.close_pip, plan["id"], pip.ClosePayload(outcome="successful"), self.manager["auth"])
        plan = pip.close_pip(plan["id"], pip.ClosePayload(outcome="successful"), self.hr["auth"])
        self.assertEqual(plan["status"], "closed")
        self.assertEqual(plan["outcome"]["result"], "successful")
        self.assertIsNone(db["pip_plans"].find_one({"_id": ObjectId(plan["id"])}).get("open_for"))

        # A new plan can be started after closure.
        self.assertEqual(self.create()["pip_id"], "PIP-0002")

    def test_only_reporting_chain_or_assigned_hr_can_initiate(self):
        self.assert_http(403, self.create, self.peer)            # peer, not a manager
        self.assert_http(403, self.create, self.hr_other)        # HR Admin not assigned to the employee
        self.assert_http(403, self.create, self.employee, employee=self.employee)  # self
        line_plan = self.create(self.line)                       # line manager up the chain may initiate
        self.assertEqual(line_plan["status"], "pending_hr_review")

    def test_one_open_plan_per_employee(self):
        self.create()
        self.assertIn("already has an open", self.assert_http(409, self.create))

    def test_requires_assigned_hr_admin(self):
        db["users"].update_one({"_id": self.peer["_id"]}, {"$unset": {"hr_admin_id": ""}})
        self.assertIn("Assign an active HR Admin", self.assert_http(400, self.create, employee=self.peer))

    def test_assigned_hr_admin_initiating_goes_live_immediately(self):
        plan = self.create(self.hr)
        self.assertEqual(plan["status"], "active")
        self.assertEqual(plan["manager"]["id"], str(self.manager["_id"]))
        self.assertEqual(self.inbox(self.employee), 1)

    def test_changes_requested_then_edit_and_resubmit(self):
        plan = self.create()
        self.assert_http(400, pip.review_pip, plan["id"], pip.ReviewPayload(decision="request_changes"), self.hr["auth"])
        plan = pip.review_pip(plan["id"], pip.ReviewPayload(decision="request_changes", comment="Make goal 2 measurable"), self.hr["auth"])
        self.assertEqual(plan["status"], "changes_requested")
        detail = self.assert_http(403, pip.update_pip, plan["id"], pip.PipUpdatePayload(**self.payload(duration=60).model_dump(exclude={"employee_id"})), self.hr["auth"])
        self.assertIn("started this plan", detail)
        plan = pip.update_pip(plan["id"], pip.PipUpdatePayload(**self.payload(duration=60).model_dump(exclude={"employee_id"})), self.manager["auth"])
        self.assertEqual((plan["status"], plan["duration_days"]), ("pending_hr_review", 60))
        plan = self.approve(plan)
        self.assertEqual(plan["end_date"], "2027-03-04")
        # Goals locked once live.
        self.assert_http(409, pip.update_pip, plan["id"], pip.PipUpdatePayload(**self.payload().model_dump(exclude={"employee_id"})), self.manager["auth"])

    def test_reject_and_withdraw_release_the_employee(self):
        plan = self.create()
        plan = pip.review_pip(plan["id"], pip.ReviewPayload(decision="reject", comment="Not enough evidence"), self.hr["auth"])
        self.assertEqual(plan["status"], "rejected")
        plan = self.create()
        plan = pip.withdraw_pip(plan["id"], pip.CommentPayload(), self.manager["auth"])
        self.assertEqual(plan["status"], "withdrawn")
        self.create()

    def test_confidentiality(self):
        plan = self.create()
        # Employee cannot see a plan before HR issues it; peers never can.
        self.assert_http(404, pip.get_pip, plan["id"], self.employee["auth"])
        self.assert_http(404, pip.get_pip, plan["id"], self.peer["auth"])
        self.assert_http(404, pip.get_pip, plan["id"], self.hr_other["auth"])
        self.assertEqual(pip.list_pips("my", None, self.employee["auth"])["items"], [])
        pip.review_pip(plan["id"], pip.ReviewPayload(decision="request_changes", comment="internal note"), self.hr["auth"])
        pip.update_pip(plan["id"], pip.PipUpdatePayload(**self.payload().model_dump(exclude={"employee_id"})), self.manager["auth"])
        self.approve(plan)

        seen = pip.get_pip(plan["id"], self.employee["auth"])
        self.assertIsNone(seen["review"])
        self.assertNotIn("changes_requested", [event["action"] for event in seen["history"]])
        self.assertEqual(len(pip.list_pips("my", None, self.employee["auth"])["items"]), 1)
        self.assertEqual(seen["viewer_roles"], ["employee"])

        hod_view = pip.get_pip(plan["id"], self.hod["auth"])
        self.assertEqual(hod_view["viewer_roles"], ["hod"])
        self.assertFalse(any(v for k, v in hod_view["actions"].items() if k not in ("can_download_pdf", "max_extension_days")), "HOD is read-only")
        self.assertTrue(hod_view["actions"]["can_download_pdf"])
        self.assertEqual(len(pip.list_pips("hr", None, self.hr["auth"])["items"]), 1)
        self.assertEqual(len(pip.list_pips("team", None, self.manager["auth"])["items"]), 1)
        self.assertEqual(pip.list_pips("team", None, self.peer["auth"])["items"], [])

    def test_unacknowledged_plan_is_marked_and_late_acknowledgement_allowed(self):
        plan = self.approve(self.create())
        self.now += timedelta(days=2)
        self.assertEqual(pip.get_pip(plan["id"], self.manager["auth"])["acknowledgement"]["status"], "pending")
        self.now += timedelta(days=1, minutes=1)
        view = pip.get_pip(plan["id"], self.manager["auth"])
        self.assertEqual(view["acknowledgement"]["status"], "not_acknowledged")
        self.assertEqual(view["status"], "active", "acknowledgement never blocks the plan")
        plan = pip.acknowledge_pip(plan["id"], pip.CommentPayload(), self.employee["auth"])
        self.assertTrue(plan["acknowledgement"]["late"])
        self.assert_http(409, pip.acknowledge_pip, plan["id"], pip.CommentPayload(), self.employee["auth"])

    def test_check_in_rules(self):
        plan = self.create()
        ratings = [{"goal_id": g["goal_id"], "rating": "on_track"} for g in plan["goals"]]
        self.assert_http(409, pip.add_check_in, plan["id"], pip.CheckInPayload(ratings=ratings, note="x"), self.manager["auth"])
        plan = self.approve(plan)
        self.assert_http(400, pip.add_check_in, plan["id"], pip.CheckInPayload(ratings=ratings[:1], note="x"), self.manager["auth"])
        self.assert_http(403, pip.add_check_in, plan["id"], pip.CheckInPayload(ratings=ratings, note="x"), self.employee["auth"])
        self.assert_http(404, pip.add_check_in, plan["id"], pip.CheckInPayload(ratings=ratings, note="x"), self.peer["auth"])
        plan = pip.add_check_in(plan["id"], pip.CheckInPayload(ratings=ratings, note="HR check"), self.hr["auth"])
        self.assertEqual(plan["check_in_count"], 1)

    def test_payload_validation(self):
        with self.assertRaises(ValidationError):
            self.payload(duration=45)
        with self.assertRaises(ValidationError):
            pip.PipCreatePayload(employee_id="x", reason="Long enough reason", duration_days=30,
                                 goals=[{"title": "a", "measure": "b", "target": "c"}])

    def test_context_lists_eligible_employees(self):
        context = pip.pip_context(self.manager["auth"])
        names = {item["name"] for item in context["eligible_employees"]}
        self.assertEqual(names, {"Asha", "Priya"})
        self.assertTrue(context["can_initiate"])
        self.create()
        flagged = {item["name"]: item["has_open_pip"] for item in pip.pip_context(self.manager["auth"])["eligible_employees"]}
        self.assertTrue(flagged["Asha"])
        self.assertFalse(pip.pip_context(self.employee["auth"])["can_initiate"])
        line_names = {item["name"] for item in pip.pip_context(self.line["auth"])["eligible_employees"]}
        self.assertEqual(line_names, {"Asha", "Priya", "Mani"})

    # -- Phase 2 ---------------------------------------------------------

    def live_plan(self, **kwargs):
        return self.approve(self.create(**kwargs))

    def reach_end_and_recommend(self, plan, outcome="extend"):
        self.now = datetime(2027, 2, 2, 5, 0, tzinfo=timezone.utc)
        return pip.recommend_outcome(plan["id"], pip.RecommendPayload(outcome=outcome, summary="Partly improved"), self.manager["auth"])

    def test_extension_once_by_hr_admin(self):
        plan = self.reach_end_and_recommend(self.live_plan())
        self.assertTrue(plan["actions"]["can_extend"] is False, "manager cannot extend")
        hr_view = pip.get_pip(plan["id"], self.hr["auth"])
        self.assertTrue(hr_view["actions"]["can_extend"])
        self.assert_http(403, pip.extend_pip, plan["id"], pip.ExtendPayload(days=15, comment="More time"), self.manager["auth"])
        with self.assertRaises(ValidationError):
            pip.ExtendPayload(days=31, comment="too long")

        plan = pip.extend_pip(plan["id"], pip.ExtendPayload(days=15, comment="Attendance improving"), self.hr["auth"])
        self.assertEqual((plan["status"], plan["end_date"]), ("active", "2027-02-17"))
        self.assertEqual(plan["extension"]["previous_end_date"], "2027-02-02")
        self.assertIsNone(plan["recommendation"])

        # Second extension is refused, both as a recommendation and directly.
        self.now = datetime(2027, 2, 17, 5, 0, tzinfo=timezone.utc)
        self.assert_http(409, pip.recommend_outcome, plan["id"], pip.RecommendPayload(outcome="extend", summary="again"), self.manager["auth"])
        plan = pip.recommend_outcome(plan["id"], pip.RecommendPayload(outcome="successful", summary="Met"), self.manager["auth"])
        self.assertFalse(pip.get_pip(plan["id"], self.hr["auth"])["actions"]["can_extend"])
        self.assert_http(409, pip.extend_pip, plan["id"], pip.ExtendPayload(days=5, comment="x"), self.hr["auth"])
        self.assertEqual(pip.close_pip(plan["id"], pip.ClosePayload(outcome="successful"), self.hr["auth"])["status"], "closed")

    def test_attendance_evidence_baseline_and_during_plan(self):
        uid = str(self.employee["_id"])
        rows = [("2026-12-28", "Present"), ("2026-12-29", "Absent"), ("2026-12-30", "Leave"),
                ("2026-12-31", "Half-Day Present"), ("2027-01-02", "Weekly Off"), ("2026-01-01", "Absent")]
        rows += [("2027-01-05", "Present"), ("2027-01-06", "Present")]
        db["attendance"].insert_many([{"user_id": uid, "attendance_date": d, "status": st} for d, st in rows])
        db["employee_details"].update_one({"user_id": uid}, {"$set": {"department": "Engineering"}}, upsert=True)

        plan = self.live_plan()
        baseline = plan["evidence"]["attendance_baseline"]
        self.assertEqual((baseline["from_date"], baseline["to_date"]), ("2026-10-06", "2027-01-03"))
        self.assertEqual(baseline["days_recorded"], 5, "row outside the 90-day window is ignored")
        self.assertEqual(baseline["counts"]["absent"], 1)
        self.assertEqual(baseline["counts"]["non_working"], 1)
        self.assertEqual(baseline["attendance_rate"], 37.5)  # (1 + 0.5) / 4
        self.assertEqual(plan["department"], "Engineering")

        plan = self.reach_end_and_recommend(plan, "successful")
        during = plan["evidence"]["attendance_during_plan"]
        self.assertEqual((during["from_date"], during["to_date"], during["counts"]["present"]), ("2027-01-04", "2027-02-02", 2))

        no_evidence = self.payload(employee=self.peer)
        no_evidence.include_attendance_evidence = False
        self.assertEqual(pip.create_pip(no_evidence, self.manager["auth"])["evidence"], {})

    def test_reminders_are_sent_once_per_period(self):
        plan = self.live_plan()
        manager_inbox = self.inbox(self.manager)
        self.now += timedelta(days=13)
        sent = pip.send_pip_reminders()
        self.assertEqual((sent["check_in_overdue"], sent["not_acknowledged"]), (0, 1))
        self.now += timedelta(days=1)  # 14 days with no check-in
        sent = pip.send_pip_reminders()
        self.assertEqual((sent["check_in_overdue"], sent["not_acknowledged"]), (1, 0))
        self.assertEqual(pip.send_pip_reminders()["check_in_overdue"], 0, "no repeat in the same week")
        self.assertGreater(self.inbox(self.manager), manager_inbox)
        self.now += timedelta(days=7)
        self.assertEqual(pip.send_pip_reminders()["check_in_overdue"], 1, "weekly repeat while still overdue")

        ratings = [{"goal_id": g["goal_id"], "rating": "on_track"} for g in plan["goals"]]
        pip.add_check_in(plan["id"], pip.CheckInPayload(ratings=ratings, note="Caught up"), self.manager["auth"])
        self.now += timedelta(days=3)
        self.assertEqual(pip.send_pip_reminders()["check_in_overdue"], 0)

        self.now = datetime(2027, 2, 3, 5, 0, tzinfo=timezone.utc)  # past end date
        self.assertEqual(pip.send_pip_reminders()["past_end_date"], 1)
        self.assertEqual(pip.send_pip_reminders()["past_end_date"], 0)

        pip.recommend_outcome(plan["id"], pip.RecommendPayload(outcome="successful", summary="ok"), self.manager["auth"])
        self.now += timedelta(days=2)
        self.assertEqual(pip.send_pip_reminders()["awaiting_final_review"], 0)
        self.now += timedelta(days=1)
        self.assertEqual(pip.send_pip_reminders()["awaiting_final_review"], 1)
        self.assertEqual(pip.send_pip_reminders()["awaiting_final_review"], 0)

    def test_dashboard(self):
        db["employee_details"].update_one({"user_id": str(self.employee["_id"])}, {"$set": {"department": "Engineering"}}, upsert=True)
        db["employee_details"].update_one({"user_id": str(self.peer["_id"])}, {"$set": {"department": "Sales"}}, upsert=True)
        live = self.live_plan()
        self.create(employee=self.peer)
        self.now += timedelta(days=15)

        board = pip.pip_dashboard(self.hr["auth"])
        self.assertEqual(board["totals"]["open"], 2)
        self.assertEqual(board["totals"]["active"], 1)
        departments = {row["department"]: row for row in board["departments"]}
        self.assertEqual((departments["Engineering"]["active"], departments["Sales"]["open"]), (1, 1))
        flags = {item["pip_id"]: set(item["flags"]) for item in board["attention"]}
        self.assertEqual(flags[live["pip_id"]], {"check_in_overdue", "not_acknowledged"})
        self.assertIn("awaiting_hr_review", flags["PIP-0002"])

        self.assertEqual(pip.pip_dashboard(self.hod["auth"])["totals"]["open"], 1, "HOD sees only plans assigned to them")
        self.assert_http(403, pip.pip_dashboard, self.manager["auth"])
        self.assertEqual(pip.pip_dashboard(self.hr_other["auth"])["totals"]["open"], 0)

    def test_pdf_export_respects_viewer(self):
        plan = self.create()
        self.assert_http(409, pip.download_pip_pdf, plan["id"], self.manager["auth"])
        pip.review_pip(plan["id"], pip.ReviewPayload(decision="request_changes", comment="Make goal two measurable"), self.hr["auth"])
        pip.update_pip(plan["id"], pip.PipUpdatePayload(**self.payload().model_dump(exclude={"employee_id", "include_attendance_evidence"})), self.manager["auth"])
        self.approve(plan)

        hr_pdf = pip.download_pip_pdf(plan["id"], self.hr["auth"])
        self.assertEqual(hr_pdf.media_type, "application/pdf")
        self.assertTrue(hr_pdf.body.startswith(b"%PDF"))
        self.assertIn('PIP-0001.pdf', hr_pdf.headers["content-disposition"])

        # The PDF is built from the viewer-specific data, so HR review notes stay out of the employee's copy.
        from app import pip_pdf
        seen = {}
        with patch.object(pip_pdf, "build_pip_pdf", side_effect=lambda data, **_: seen.setdefault("data", data) and b"%PDF"):
            for who in ("hr", "employee"):
                seen.clear()
                pip.download_pip_pdf(plan["id"], getattr(self, who)["auth"])
                comments = " ".join(str(event.get("comment")) for event in seen["data"]["history"])
                if who == "hr":
                    self.assertIn("Make goal two measurable", comments)
                else:
                    self.assertNotIn("Make goal two measurable", comments)
                    self.assertIsNone(seen["data"]["review"])
        self.assert_http(404, pip.download_pip_pdf, plan["id"], self.peer["auth"])

    # -- Regression tests for the review fixes ----------------------------

    def test_fix_pdf_with_very_long_check_in(self):
        plan = self.live_plan()
        ratings = [{"goal_id": g["goal_id"], "rating": "at_risk"} for g in plan["goals"]]
        plan = pip.add_check_in(plan["id"], pip.CheckInPayload(ratings=ratings, note="slipped " * 370), self.manager["auth"])
        pip.respond_to_check_in(plan["id"], plan["check_ins"][0]["check_in_id"],
                                pip.ResponsePayload(response="blocked " * 370), self.employee["auth"])
        response = pip.download_pip_pdf(plan["id"], self.hr["auth"])
        self.assertTrue(response.body.startswith(b"%PDF"))

    def test_fix_datetimes_are_timezone_aware(self):
        plan = self.live_plan()
        reloaded = pip.get_pip(plan["id"], self.manager["auth"])  # read back from MongoDB (naive there)
        self.assertIsNotNone(reloaded["acknowledgement"]["due_at"].tzinfo)
        self.assertTrue(all(event["at"].tzinfo for event in reloaded["history"]))
        listed = pip.list_pips("team", None, self.manager["auth"])["items"][0]
        self.assertIsNotNone(listed["created_at"].tzinfo)

    def test_fix_all_attendance_statuses_are_counted(self):
        uid = str(self.employee["_id"])
        rows = [("2026-12-28", "Casual Leave (CL)"), ("2026-12-29", "Medical Leave (ML)"),
                ("2026-12-30", "Permission"), ("2026-12-31", "Not Applicable"), ("2027-01-01", "Present")]
        db["attendance"].insert_many([{"user_id": uid, "attendance_date": d, "status": st} for d, st in rows])
        baseline = self.live_plan()["evidence"]["attendance_baseline"]
        self.assertEqual(baseline["counts"]["leave"], 2)
        self.assertEqual(baseline["counts"]["present"], 2)
        self.assertEqual(baseline["counts"]["non_working"], 1)
        self.assertEqual(baseline["counts"]["other"], 0)
        self.assertEqual(baseline["attendance_rate"], 50.0)  # 2 attended of 4 working days

    def test_fix_late_acknowledgement_during_final_review(self):
        plan = self.reach_end_and_recommend(self.live_plan(), "successful")
        self.assertEqual(plan["acknowledgement"]["status"], "not_acknowledged")
        view = pip.get_pip(plan["id"], self.employee["auth"])
        self.assertTrue(view["actions"]["can_acknowledge"])
        plan = pip.acknowledge_pip(plan["id"], pip.CommentPayload(comment="Late"), self.employee["auth"])
        self.assertEqual((plan["status"], plan["acknowledgement"]["status"], plan["acknowledgement"]["late"]),
                         ("pending_final_review", "acknowledged", True))
        self.assert_http(409, pip.acknowledge_pip, plan["id"], pip.CommentPayload(), self.employee["auth"])

    def test_fix_open_plans_follow_reassignment(self):
        plan = self.live_plan()
        self.assign(self.employee, hr_admin_id=self.hr_other, reporting_manager_id=self.line)
        # New HR Admin and new Reporting Manager take over; the previous ones lose access.
        view = pip.get_pip(plan["id"], self.hr_other["auth"])
        self.assertEqual((view["hr_admin"]["id"], view["manager"]["id"]), (str(self.hr_other["_id"]), str(self.line["_id"])))
        self.assert_http(404, pip.get_pip, plan["id"], self.hr["auth"])
        self.assert_http(404, pip.get_pip, plan["id"], self.manager["auth"])
        self.assertEqual(pip.list_pips("team", None, self.manager["auth"])["items"], [])
        self.assertIn("reassigned", [event["action"] for event in view["history"]])
        self.assertGreaterEqual(self.inbox(self.hr_other), 1)
        # Closed plans keep their record.
        self.now = datetime(2027, 2, 2, 5, 0, tzinfo=timezone.utc)
        pip.recommend_outcome(plan["id"], pip.RecommendPayload(outcome="successful", summary="ok"), self.line["auth"])
        pip.close_pip(plan["id"], pip.ClosePayload(outcome="successful"), self.hr_other["auth"])
        self.assign(self.employee, hr_admin_id=self.hr)
        self.assertEqual(pip.get_pip(plan["id"], self.hr_other["auth"])["hr_admin"]["id"], str(self.hr_other["_id"]))

    def test_fix_line_manager_initiator_keeps_plan_when_rm_unchanged(self):
        plan = self.approve(self.create(self.line))
        self.assertEqual(pip.get_pip(plan["id"], self.line["auth"])["manager"]["id"], str(self.line["_id"]))

    def test_fix_eligible_list_matches_permission_check(self):
        # Stale details record points the peer at the line manager; the users record says Mani.
        db["employee_details"].update_one({"user_id": str(self.peer["_id"])},
                                          {"$set": {"reporting_manager_id": str(self.hr_other["_id"])}}, upsert=True)
        names = {item["name"] for item in pip.pip_context(self.hr_other["auth"])["eligible_employees"]}
        self.assertNotIn("Priya", names)
        self.assert_http(403, self.create, self.hr_other, employee=self.peer)

    def test_fix_no_one_approves_their_own_plan(self):
        db["users"].update_one({"_id": self.peer["_id"]}, {"$set": {"hr_admin_id": str(self.peer["_id"])}})
        self.assertIn("Assign an active HR Admin", self.assert_http(400, self.create, employee=self.peer))
        db["users"].update_one({"_id": self.employee["_id"]}, {"$set": {"hod_id": str(self.employee["_id"])}})
        plan = self.create()
        self.assertIsNone(plan["hod"])
        self.assert_http(404, pip.get_pip, plan["id"], self.employee["auth"])  # not visible before issue
        # Even a stored self-assignment grants nothing.
        db["pip_plans"].update_one({"_id": ObjectId(plan["id"])}, {"$set": {"hr_admin_id": str(self.employee["_id"])}})
        self.assertEqual(pip._viewer_roles(db["pip_plans"].find_one({"_id": ObjectId(plan["id"])}), str(self.employee["_id"])), set())


if __name__ == "__main__":
    unittest.main()

import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from time import time
from unittest.mock import patch

from bson import ObjectId
from fastapi import HTTPException
from starlette.requests import Request

from app import attendance, leave, wfh_manual_attendance as manual
from app.attendance import attendance_collection, wfh_punch_security_collection
from app.wfh_face_attempts import wfh_face_attempts_collection


def _request():
    return Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1234)})


class ManualAttendanceTests(unittest.TestCase):
    def setUp(self):
        self.user = {"_id": ObjectId(), "employee_id": "T-MANUAL", "name": "Test Employee", "role": "Employee", "is_wfh_enabled": True}
        self.user_id = str(self.user["_id"])
        self.manager_id = str(ObjectId())
        self.hod_id = str(ObjectId())
        self.chain = [
            {"stage": "reporting_manager", "approver_id": self.manager_id, "approver_name": "Manager"},
            {"stage": "hod", "approver_id": self.hod_id, "approver_name": "HOD"},
        ]
        self.today = manual.company_now().date().isoformat()
        for collection in (wfh_face_attempts_collection, manual.wfh_manual_requests_collection, attendance_collection,
                           wfh_punch_security_collection, attendance.wfh_tracking_collection, manual.leave_notifications_collection):
            key = "recipient_user_id" if collection is manual.leave_notifications_collection else "user_id"
            self.addCleanup(collection.delete_many, {key: {"$in": [self.user_id, self.manager_id, self.hod_id]}})

    # -- helpers -----------------------------------------------------------
    def fail(self, minutes_ago, stage="face_match", purpose="check_in", result="failed"):
        started = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        wfh_face_attempts_collection.insert_one({
            "user_id": self.user_id, "attempt_id": f"a-{ObjectId()}", "purpose": purpose,
            "attendance_date": self.today, "started_at": started, "updated_at": started,
            "result": result, "failed_stage": None if result == "success" else stage,
        })

    def patches(self):
        stack = ExitStack()
        stack.enter_context(patch.object(attendance, "_ensure_wfh_attendance_enabled"))
        stack.enter_context(patch.object(attendance, "_require_wfh_employee", return_value=self.user))
        stack.enter_context(patch.object(attendance, "_assert_wfh_email_scope"))
        stack.enter_context(patch.object(attendance, "_consume_wfh_email_scope"))
        stack.enter_context(patch.object(attendance, "assert_on_or_after_joining"))
        stack.enter_context(patch.object(attendance, "_wfh_gps_tracking_enabled", return_value=True))
        stack.enter_context(patch.object(attendance, "_assert_wfh_action_allowed"))
        stack.enter_context(patch.object(attendance, "_validate_wfh_location", return_value=(12.5, 100, "Home", 0.0, 0.0, "home")))
        stack.enter_context(patch.object(attendance, "_wfh_effective_schedule", return_value={}))
        now = manual.company_now()
        stack.enter_context(patch.object(attendance, "_wfh_check_in_deadlines", return_value=(now - timedelta(hours=3), now + timedelta(hours=3), now + timedelta(hours=4))))
        stack.enter_context(patch.object(leave, "resolve_wfh_late_check_in_approval_chain", return_value=self.chain))
        stack.enter_context(patch.object(manual, "_hr_admin_ids", return_value=[]))
        return stack

    def payload(self, **extra):
        return manual.WfhManualAttendancePayload(
            latitude=0, longitude=0, accuracy_m=15, location_timestamp=time() * 1000,
            reason="Face verification kept failing in low light", **extra,
        )

    def submit(self, purpose="check_in", **extra):
        with self.patches():
            return manual._submit(purpose, self.payload(**extra), _request(), "Bearer x")

    def decide(self, request_id, approver_id, approve, remarks=None):
        record = manual.wfh_manual_requests_collection.find_one({"_id": ObjectId(request_id)})
        return manual.decide(record, {"_id": ObjectId(approver_id), "name": "Approver"}, approve, remarks)

    # -- eligibility ---------------------------------------------------------
    def test_needs_three_failures_in_a_row(self):
        self.fail(20)
        self.fail(15)
        self.assertFalse(manual._eligibility(self.user, "check_in")["eligible"])
        self.fail(10)
        self.assertTrue(manual._eligibility(self.user, "check_in")["eligible"])

    def test_success_resets_and_not_allowed_now_does_not_count(self):
        self.fail(30)
        self.fail(25)
        self.fail(20, result="success")
        self.fail(10)
        self.fail(8, stage="eligibility")
        self.fail(5)
        self.assertEqual(manual._eligibility(self.user, "check_in")["failed_attempts"], 2)

    def test_monthly_limit(self):
        for _ in range(manual.MONTHLY_LIMIT):
            manual.wfh_manual_requests_collection.insert_one({"user_id": self.user_id, "attendance_date": self.today, "status": "approved", "purpose": "check_in", "created_at": datetime.now(timezone.utc) - timedelta(hours=5)})
        for minutes in (6, 5, 4):
            self.fail(minutes)
        result = manual._eligibility(self.user, "check_in")
        self.assertFalse(result["eligible"])
        self.assertIn("used all", result["reason"])

    def test_submit_without_enough_failures_is_refused(self):
        self.fail(5)
        with self.assertRaises(HTTPException) as caught:
            self.submit()
        self.assertEqual(caught.exception.status_code, 403)

    # -- the punch -------------------------------------------------------------
    def test_manual_check_in_is_saved_now_with_the_first_failure_time(self):
        before = manual.company_now()
        for minutes in (14, 9, 3):
            self.fail(minutes)
        result = self.submit()
        after = manual.company_now()
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertEqual(record["status"], "Present")
        self.assertTrue(record["wfh_manual_pending"])
        self.assertEqual(record["face_verification_status"], "manual_pending")
        session = record["wfh_sessions"][0]
        self.assertEqual(session["check_in_verification"], "manual")
        self.assertEqual(session["check_in_manual_status"], "pending")
        # The first failure was 14 minutes before it was recorded; allow for
        # the clock passing a minute boundary while the test runs.
        earliest = (before - timedelta(minutes=14)).strftime("%H:%M")
        latest = (after - timedelta(minutes=14)).strftime("%H:%M")
        self.assertTrue(earliest <= record["check_in_time"] <= latest or earliest > latest, record["check_in_time"])
        request = manual.wfh_manual_requests_collection.find_one({"_id": ObjectId(result["request"]["id"])})
        self.assertEqual(request["status"], "pending")
        self.assertEqual(request["approver_id"], self.manager_id)
        self.assertEqual(request["session_id"], session["session_id"])
        self.assertEqual(len(request["failed_attempts"]), 3)
        # The streak is used up: a second manual request needs 3 new failures.
        self.assertEqual(manual._eligibility(self.user, "check_in")["failed_attempts"], 0)

    def test_failures_older_than_an_hour_are_not_used_for_the_time(self):
        self.fail(90)
        self.fail(4)
        self.fail(2)
        self.submit()
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertGreaterEqual(record["check_in_time"], (manual.company_now() - timedelta(minutes=5)).strftime("%H:%M"))

    def test_bad_photo_is_rejected_before_anything_is_saved(self):
        for minutes in (6, 5, 4):
            self.fail(minutes)
        with self.assertRaises(HTTPException):
            self.submit(photo="data:image/png;base64,iVBORw0KGgo=")
        self.assertIsNone(attendance_collection.find_one({"user_id": self.user_id}))
        self.assertEqual(manual.wfh_manual_requests_collection.count_documents({"user_id": self.user_id}), 0)

    # -- decisions ---------------------------------------------------------------
    def test_approval_goes_through_the_chain_and_confirms_the_session(self):
        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit()["request"]["id"]
        with self.assertRaises(HTTPException):
            self.decide(request_id, self.hod_id, True)  # not their turn yet
        forwarded = self.decide(request_id, self.manager_id, True)
        self.assertEqual(forwarded["status"], "pending")
        self.assertEqual(forwarded["approver_id"], self.hod_id)
        final = self.decide(request_id, self.hod_id, True)
        self.assertEqual(final["status"], "approved")
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertEqual(record["wfh_sessions"][0]["check_in_manual_status"], "approved")
        self.assertFalse(record["wfh_manual_pending"])
        self.assertEqual(record["face_verification_status"], "manual_approved")

    def test_rejection_needs_remarks_and_marks_the_day_absent(self):
        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit()["request"]["id"]
        with self.assertRaises(HTTPException):
            self.decide(request_id, self.manager_id, False)
        escalated = self.decide(request_id, self.manager_id, False, "Not online at that time")
        self.assertEqual(escalated["approver_id"], self.hod_id)  # an intermediate rejection goes to the final approver
        with patch.object(manual, "_notify") as notify:
            final = self.decide(request_id, self.hod_id, False, "Confirmed: not working")
        self.assertEqual(final["status"], "rejected")
        employee_notice = next(call.args for call in notify.call_args_list if call.args[0] == self.user_id)
        self.assertIn("rejected", employee_notice[1])
        self.assertIn("marked Absent", employee_notice[2])
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertEqual(record["status"], "Absent")
        self.assertEqual(record["wfh_sessions"], [])
        self.assertTrue(record["wfh_day_completed"])
        self.assertEqual(record["wfh_removed_sessions"][0]["request_id"], request_id)
        tracking = attendance.wfh_tracking_collection.find_one({"user_id": self.user_id})
        self.assertEqual(tracking["tracking_status"], "stopped")

    def test_rejecting_a_later_session_keeps_the_earlier_one(self):
        first_in = datetime.now(timezone.utc) - timedelta(hours=3)
        first_out = datetime.now(timezone.utc) - timedelta(hours=2)
        attendance_collection.insert_one({
            "user_id": self.user_id, "attendance_date": self.today, "status": "Present",
            "attendance_source": "WFH_FACE_GPS", "check_in_time": first_in.astimezone(manual.COMPANY_TZ).strftime("%H:%M"),
            "check_in_at": first_in, "check_out_time": first_out.astimezone(manual.COMPANY_TZ).strftime("%H:%M"),
            "check_out_at": first_out, "wfh_attendance_state": "Break", "wfh_day_completed": False, "wfh_breaks": [],
            "wfh_sessions": [{"session_id": "s1", "check_in_at": first_in, "check_out_at": first_out,
                              "check_in_time": first_in.astimezone(manual.COMPANY_TZ).strftime("%H:%M:%S"),
                              "check_out_time": first_out.astimezone(manual.COMPANY_TZ).strftime("%H:%M:%S")}],
        })
        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit()["request"]["id"]
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertEqual(len(record["wfh_sessions"]), 2)
        self.assertEqual(len(record["wfh_breaks"]), 1)
        self.decide(request_id, self.manager_id, False, "No")
        self.decide(request_id, self.hod_id, False, "No")
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertEqual(record["status"], "Present")
        self.assertEqual([item["session_id"] for item in record["wfh_sessions"]], ["s1"])
        self.assertEqual(record["wfh_breaks"], [])
        self.assertEqual(record["wfh_attendance_state"], "Break")
        self.assertIsNotNone(record["check_out_at"])

    def test_check_in_time_is_never_before_the_previous_check_out(self):
        checked_out = datetime.now(timezone.utc) - timedelta(minutes=10)
        attendance_collection.insert_one({
            "user_id": self.user_id, "attendance_date": self.today, "status": "Present", "attendance_source": "WFH_FACE_GPS",
            "check_in_time": "09:00", "check_out_at": checked_out, "wfh_attendance_state": "Break", "wfh_day_completed": False,
            "wfh_sessions": [{"session_id": "s1", "check_in_at": checked_out - timedelta(hours=1), "check_out_at": checked_out}],
        })
        for minutes in (30, 20, 5):
            self.fail(minutes)
        with patch.object(attendance, "_today_wfh_attendance", side_effect=lambda uid: attendance_collection.find_one({"user_id": uid})):
            event = manual._event_time(self.user_id, "check_in", manual.failure_streak(self.user_id, "check_in", self.today), manual.company_now())
        self.assertGreater(event, checked_out.astimezone(manual.COMPANY_TZ))


    # -- review fixes ------------------------------------------------------------
    def test_location_failures_do_not_count_or_set_the_time(self):
        self.fail(50, stage="location")
        self.fail(45, stage="gps")
        self.fail(6)
        self.fail(5)
        self.assertEqual(manual._eligibility(self.user, "check_in")["failed_attempts"], 2)
        self.fail(4)
        self.submit()
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        # From the first face-step failure (6 min ago), not the location failure 50 min ago.
        self.assertGreaterEqual(record["check_in_at"].replace(tzinfo=timezone.utc), datetime.now(timezone.utc) - timedelta(minutes=7))

    def test_gps_outage_clock_starts_when_the_punch_is_saved(self):
        for minutes in (40, 30, 20):
            self.fail(minutes)
        self.submit()
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        tracking = attendance.wfh_tracking_collection.find_one({"user_id": self.user_id})
        check_in = record["check_in_at"].replace(tzinfo=timezone.utc)
        since = tracking["gps_unavailable_since"].replace(tzinfo=timezone.utc)
        self.assertLess(check_in, datetime.now(timezone.utc) - timedelta(minutes=35))  # backdated
        self.assertGreater(since, datetime.now(timezone.utc) - timedelta(minutes=1))   # but not the GPS clock
        self.assertGreater(record["wfh_sessions"][0]["tracking_started_at"].replace(tzinfo=timezone.utc), check_in)

    def test_rejection_does_not_change_a_payroll_locked_month(self):
        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit()["request"]["id"]
        self.decide(request_id, self.manager_id, False, "No")
        with patch.object(manual, "_payroll_locked", return_value=True):
            result = self.decide(request_id, self.hod_id, False, "No")
        self.assertEqual(result["status"], "rejected")
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        self.assertEqual(record["status"], "Present")
        self.assertEqual(len(record["wfh_sessions"]), 1)
        stored = manual.wfh_manual_requests_collection.find_one({"_id": ObjectId(request_id)})
        self.assertEqual(stored["attendance_unchanged_reason"], "payroll_locked")

    def test_an_approver_missing_from_the_chain_cannot_decide_finally(self):
        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit()["request"]["id"]
        outsider = str(ObjectId())
        manual.wfh_manual_requests_collection.update_one({"_id": ObjectId(request_id)}, {"$set": {"approver_id": outsider}})
        with self.assertRaises(HTTPException) as caught:
            self.decide(request_id, outsider, True)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(manual.wfh_manual_requests_collection.find_one({"_id": ObjectId(request_id)})["status"], "pending")

    def test_device_registration_failures_can_be_reported(self):
        payload = attendance.WfhClientAttemptPayload(purpose="register_device", stage="camera")
        self.assertEqual(payload.purpose, "register_device")

    def test_save_failures_do_not_count(self):
        self.fail(6)
        self.fail(5, stage="save")
        self.fail(4)
        self.assertEqual(manual._eligibility(self.user, "check_in")["failed_attempts"], 2)

    def test_breaks_inside_a_rejected_session_are_removed_with_it(self):
        first_in = datetime.now(timezone.utc) - timedelta(hours=3)
        first_out = datetime.now(timezone.utc) - timedelta(hours=2)
        # MongoDB keeps milliseconds only.
        first_in = first_in.replace(microsecond=0)
        hand_break = {"started_at": first_in + timedelta(minutes=30), "ended_at": first_in + timedelta(minutes=40), "source": "manual"}
        attendance_collection.insert_one({
            "user_id": self.user_id, "attendance_date": self.today, "status": "Present", "attendance_source": "WFH_FACE_GPS",
            "check_in_time": "09:00", "check_in_at": first_in, "check_out_at": first_out, "check_out_time": "10:00",
            "wfh_attendance_state": "Break", "wfh_day_completed": False, "wfh_breaks": [hand_break],
            "wfh_sessions": [{"session_id": "s1", "check_in_at": first_in, "check_out_at": first_out,
                              "check_in_time": "09:00:00", "check_out_time": "10:00:00"}],
        })
        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit()["request"]["id"]
        attendance_collection.update_one({"user_id": self.user_id}, {"$push": {"wfh_breaks": {
            "started_at": datetime.now(timezone.utc), "ended_at": None, "source": "manual"}}})
        self.decide(request_id, self.manager_id, False, "No")
        self.decide(request_id, self.hod_id, False, "No")
        record = attendance_collection.find_one({"user_id": self.user_id, "attendance_date": self.today})
        # The break inside the removed (second) session went with it; the first session's break stays.
        self.assertEqual(len(record["wfh_breaks"]), 1)
        self.assertEqual(record["wfh_breaks"][0]["started_at"].replace(tzinfo=timezone.utc), hand_break["started_at"])

    # -- history and reminders -------------------------------------------------
    def test_pending_request_is_in_reminders_history_and_status(self):
        from app import approval_reminders

        for minutes in (6, 5, 4):
            self.fail(minutes)
        request_id = self.submit(photo=None)["request"]["id"]
        pending = [item for item in approval_reminders.collect_pending_items() if item["type"] == "wfh_manual" and item["request_id"] == request_id]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["approver_id"], self.manager_id)
        self.assertEqual(pending[0]["stage"], "Reporting Manager")
        self.assertIn("wfh_manual", approval_reminders.TYPE_LABELS)

        manager = {"_id": ObjectId(self.manager_id), "name": "Manager", "role": "Employee"}
        with patch.object(leave, "_current_user", return_value=manager):
            history = leave.leave_approval_history("Bearer x", 200)
            status_view = leave.leave_approval_status("wfh_manual", request_id, "Bearer x")
        rows = [row for row in history if row["request_type"] == "wfh_manual" and row["id"] == request_id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["purpose"], "check_in")
        self.assertEqual(status_view["status"], "pending")
        self.assertEqual(status_view["current_approver_id"], self.manager_id)
        self.assertEqual(status_view["location"]["distance_meters"], 12.5)
        self.assertNotIn("photo_encrypted", status_view)

        stranger = {"_id": ObjectId(), "name": "Someone", "role": "Employee"}
        with patch.object(leave, "_current_user", return_value=stranger), self.assertRaises(HTTPException):
            leave.leave_approval_status("wfh_manual", request_id, "Bearer x")

        # Decided requests leave the reminders but stay in the history.
        self.decide(request_id, self.manager_id, True)
        self.decide(request_id, self.hod_id, True)
        self.assertFalse([item for item in approval_reminders.collect_pending_items() if item["request_id"] == request_id])
        with patch.object(leave, "_current_user", return_value=manager):
            history = leave.leave_approval_history("Bearer x", 200)
        self.assertEqual([row["status"] for row in history if row["id"] == request_id], ["approved"])


class ManualSummaryTests(unittest.TestCase):
    def test_no_manual_punch_means_no_summary(self):
        self.assertIsNone(attendance.wfh_manual_summary(None))
        self.assertIsNone(attendance.wfh_manual_summary({"wfh_sessions": [{"session_id": "s1", "check_in_time": "09:00:00"}]}))

    def test_pending_punch_wins_and_is_labelled(self):
        summary = attendance.wfh_manual_summary({"wfh_sessions": [
            {"session_id": "s1", "check_in_time": "09:05:00", "check_in_verification": "manual", "check_in_manual_status": "approved"},
            {"session_id": "s2", "check_in_time": "14:00:00", "check_out_time": "18:01:00",
             "check_out_verification": "manual", "check_out_manual_status": "pending", "check_out_manual_request_id": "r2"},
        ]})
        self.assertEqual(summary["status"], "pending")
        self.assertEqual(summary["label"], "Manual check-in 09:05 (approved) · Manual check-out 18:01 (pending)")
        self.assertEqual([p["punch"] for p in summary["punches"]], ["check_in", "check_out"])

    def test_rejected_day_shows_absent(self):
        summary = attendance.wfh_manual_summary({
            "wfh_sessions": [], "wfh_manual_rejected": True,
            "wfh_removed_sessions": [{"session_id": "s1", "request_id": "r1", "check_in_time": "09:10:00"}],
        })
        self.assertEqual(summary["status"], "rejected")
        self.assertIn("Absent", summary["label"])

    def test_approved_only(self):
        summary = attendance.wfh_manual_summary({"wfh_sessions": [
            {"session_id": "s1", "check_in_time": "09:05:00", "check_in_verification": "manual", "check_in_manual_status": "approved"},
        ]})
        self.assertEqual(summary["status"], "approved")

    def test_end_to_end_summary_after_submit(self):
        # The summary is exposed on the standard attendance response.
        record = {"_id": ObjectId(), "status": "Present", "wfh_sessions": [
            {"session_id": "s1", "check_in_time": "09:05:00", "check_in_verification": "manual", "check_in_manual_status": "pending"},
        ]}
        response = attendance._to_response(record, {"_id": ObjectId(), "employee_id": "E1", "name": "E"})
        self.assertEqual(response["wfh_manual"]["status"], "pending")
        self.assertIn("wfh_manual", attendance.AttendanceResponse.model_fields)


if __name__ == "__main__":
    unittest.main()

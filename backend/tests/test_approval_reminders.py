"""Approval reminders and escalation.

Runs against a throwaway MongoDB database, for example:
    MONGODB_DATABASE=hrms_approval_reminders_test python -m unittest tests.test_approval_reminders
The tests skip unless the database name ends with "_test", and drop it afterwards.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_approval_reminders_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from pymongo.errors import PyMongoError  # noqa: E402

from app import approval_inbox, approval_reminders as ar, leave, reporting_manager as rm  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402
from app.session import create_session, revoke_session  # noqa: E402

DAY = ["2027-01-04", "2027-01-05", "2027-01-06"]
# 11:00 IST on 1 Jan 2027, after the default 10:00 send hour.
NOW = datetime(2027, 1, 1, 5, 30, tzinfo=timezone.utc)


class ReminderSettingsTests(unittest.TestCase):
    def test_escalation_must_come_after_the_reminder(self):
        with self.assertRaises(ValidationError):
            ar.ReminderSettings(enabled=True, reminder_after_days=3, escalate_after_days=3, send_hour=10)
        ar.ReminderSettings(enabled=True, reminder_after_days=2, escalate_after_days=4, send_hour=10)

    def test_waiting_is_measured_from_the_current_stage(self):
        submitted = datetime(2027, 1, 1, tzinfo=timezone.utc)
        forwarded = datetime(2027, 1, 3, tzinfo=timezone.utc)
        self.assertEqual(ar.waiting_since({"created_at": submitted}), submitted)
        self.assertEqual(ar.waiting_since({"created_at": submitted, "approval_history": [{"at": forwarded}]}), forwarded)
        self.assertEqual(ar.waiting_since({"submitted_at": "2027-01-03T00:00:00Z"}), forwarded)


class ApprovalReminderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except PyMongoError as exc:
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        ar.ensure_approval_reminder_indexes()

    @classmethod
    def tearDownClass(cls):
        client.drop_database(db.name)

    def setUp(self):
        for name in ["users", "employee_details", "leave_requests", "leave_types", "leave_policies", "leave_balances",
                     "leave_notifications", "notification_sequences", "audit_logs", "permission_requests",
                     "notifications", "notification_recipients", "approval_escalations", "approval_reminder_settings"]:
            db[name].delete_many({})
        ar._last_run_at = None
        clock = patch.object(leave, "company_now", return_value=datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc))
        clock.start()
        self.addCleanup(clock.stop)
        self.employee = self.make_user("Asha", "Employee")
        self.manager = self.make_user("Mani", "Employee")
        self.hod = self.make_user("Hari", "HR Manager")
        self.hr_a = self.make_user("Arun", "HR Admin")
        self.hr_b = self.make_user("Bala", "HR Admin")
        self.admin = self.make_user("Devi", "Administrator")
        self.assign(self.employee, reporting_manager_id=self.manager, hod_id=self.hod, hr_admin_id=self.hr_a)
        self.assign(self.hr_a, hr_admin_id=self.hr_b)
        self.assign(self.hr_b, hr_admin_id=self.hr_a)
        self.leave_type = str(db["leave_types"].insert_one({"code": "CL", "name": "Casual Leave", "is_active": True, "is_paid": True}).inserted_id)
        db["leave_policies"].insert_one({"leave_type_id": self.leave_type, "annual_entitlement": 20, "is_active": True})

    def make_user(self, name, role):
        user = {"_id": ObjectId(), "name": name, "employee_id": f"E-{name}", "role": role, "is_active": True,
                "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc)}
        db["users"].insert_one(user)
        token = create_session(str(user["_id"]))
        self.addCleanup(revoke_session, token)
        user["auth"] = f"Bearer {token}"
        return user

    def assign(self, user, **fields):
        payload = rm.ReportingManagerPayload(**{key: str(value["_id"]) if value else None for key, value in fields.items()})
        return rm.set_reporting_manager(str(user["_id"]), payload, self.hr_a["auth"])

    def apply(self, start, waited_days):
        created = leave.apply_leave(leave.LeaveApplicationCreate(
            leave_type_id=self.leave_type, from_date=DAY[start], to_date=DAY[start], reason="Personal"), self.employee["auth"])
        since = NOW - timedelta(days=waited_days, hours=1)
        db["leave_requests"].update_one({"_id": ObjectId(created["id"])},
                                        {"$set": {"created_at": since, "approval_history": [{"action": "submitted", "at": since}]}})
        return created

    def inbox_titles(self, user):
        rows = db["notification_recipients"].find({"user_id": str(user["_id"])})
        ids = [row["notification_id"] for row in rows]
        return [n["title"] for n in db["notifications"].find({"_id": {"$in": ids}})]

    def test_nothing_is_sent_before_the_send_hour_or_when_not_overdue(self):
        self.apply(0, waited_days=5)
        early = datetime(2027, 1, 1, 2, 0, tzinfo=timezone.utc)  # 07:30 IST
        self.assertEqual(ar.run_approval_reminders(now=early)["reminders"], 0)
        db["leave_requests"].update_many({}, {"$set": {"approval_history": [{"at": NOW - timedelta(hours=5)}]}})
        result = ar.run_approval_reminders(now=NOW)
        self.assertEqual((result["pending"], result["reminders"], result["escalations"]), (1, 0, 0))

    def test_reminder_digest_then_escalation_to_the_assigned_hr_admin_once(self):
        self.apply(0, waited_days=3)   # overdue for a reminder only
        late = self.apply(1, waited_days=5)  # also past the escalation threshold
        result = ar.run_approval_reminders(now=NOW)
        self.assertEqual((result["reminders"], result["escalations"]), (1, 1))
        self.assertEqual(self.inbox_titles(self.manager), ["2 approvals waiting for you", "Leave request escalated"])
        self.assertEqual(self.inbox_titles(self.hr_a), ["Escalation: Leave request waiting 5 days"])
        self.assertEqual(self.inbox_titles(self.admin), [])
        # A second pass the same day sends nothing new.
        ar._last_run_at = None
        again = ar.run_approval_reminders(now=NOW + timedelta(hours=2))
        self.assertEqual((again["reminders"], again["escalations"]), (0, 0))
        self.assertEqual(db["notifications"].count_documents({}), 3)
        # Next day: a new digest; the 3-day request now reaches 4 days and is
        # escalated for the first time; the first escalation is not repeated.
        ar._last_run_at = None
        next_day = ar.run_approval_reminders(now=NOW + timedelta(days=1))
        self.assertEqual((next_day["reminders"], next_day["escalations"]), (1, 1))
        self.assertEqual(db["approval_escalations"].count_documents({"request_id": late["id"]}), 1)
        # The Approval Inbox flags the escalated request only.
        items = {item["id"]: item for item in approval_inbox.approval_inbox(self.manager["auth"])["items"]}
        self.assertEqual(items[late["id"]]["escalated"]["days_waiting"], 5)
        self.assertEqual(sum(1 for item in items.values() if item["escalated"]), 2)

    def test_forwarding_restarts_the_clock_and_hr_admin_holder_escalates_to_administrators(self):
        request = self.apply(0, waited_days=6)
        ar.run_approval_reminders(now=NOW)
        self.assertEqual(db["approval_escalations"].count_documents({}), 1)
        # Approved by the manager: moves on to the next stage with a fresh clock.
        leave.approve_leave(request["id"], leave.LeaveDecisionPayload(), self.manager["auth"])
        record = db["leave_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertNotEqual(record["approver_id"], str(self.manager["_id"]))
        # Pretend the new approver is the employee's HR Admin and has held it 5 days.
        db["leave_requests"].update_one({"_id": record["_id"]}, {"$set": {
            "approver_id": str(self.hr_a["_id"]), "approval_stage": "hr_admin",
            "approval_history": record["approval_history"][:-1] + [{**record["approval_history"][-1], "at": NOW - timedelta(days=5)}]}})
        ar._last_run_at = None
        result = ar.run_approval_reminders(now=NOW)
        self.assertEqual(result["escalations"], 1)
        self.assertIn("Escalation: Leave request waiting 5 days", self.inbox_titles(self.admin))
        self.assertNotIn("Escalation: Leave request waiting 5 days", self.inbox_titles(self.hr_a))

    def test_many_escalations_are_sent_as_one_summary_per_recipient(self):
        # Bug fix: the first run after deployment must not flood HR Admin.
        for start in range(3):
            self.apply(start, waited_days=6)
        result = ar.run_approval_reminders(now=NOW)
        self.assertEqual(result["escalations"], 3)
        self.assertEqual(self.inbox_titles(self.hr_a), ["Escalation: 3 requests waiting more than 4 days"])
        self.assertEqual(sorted(self.inbox_titles(self.manager)), ["3 approvals waiting for you", "3 of your approvals were escalated"])
        message = db["notifications"].find_one({"title": "Escalation: 3 requests waiting more than 4 days"})["message"]
        self.assertEqual(message.count("• Asha (E-Asha) · Leave · 6 days with Mani (Reporting Manager)"), 3, message)
        self.assertEqual(db["approval_escalations"].count_documents({"status": "sent"}), 3)

    def test_failed_escalation_is_retried_and_not_shown_as_escalated(self):
        # Bug fix: an escalation is only recorded as done once its notifications exist.
        request = self.apply(0, waited_days=5)
        from app import notifications
        real_send = notifications.create_system_notification

        def failing_send(**kwargs):
            if kwargs["event_key"].startswith("approval-escalation"):
                raise RuntimeError("database hiccup")
            return real_send(**kwargs)

        with patch.object(notifications, "create_system_notification", side_effect=failing_send), \
                self.assertLogs("app.approval_reminders", level="ERROR"):
            first = ar.run_approval_reminders(now=NOW)
        self.assertEqual(first["escalations"], 0)
        self.assertEqual(db["approval_escalations"].find_one()["status"], "pending")
        item = approval_inbox.approval_inbox(self.manager["auth"])["items"][0]
        self.assertIsNone(item["escalated"])
        ar._last_run_at = None
        retry = ar.run_approval_reminders(now=NOW + timedelta(minutes=20))
        self.assertEqual(retry["escalations"], 1)
        self.assertEqual(db["approval_escalations"].find_one()["status"], "sent")
        self.assertIn("Escalation: Leave request waiting 5 days", self.inbox_titles(self.hr_a))
        item = approval_inbox.approval_inbox(self.manager["auth"])["items"][0]
        self.assertEqual((item["id"], item["escalated"]["days_waiting"]), (request["id"], 5))

    def test_escalation_fallback_matches_roles_like_the_rest_of_the_app(self):
        # Bug fix: roles saved with other capitalisation or spaces are still found.
        db["users"].update_one({"_id": self.admin["_id"]}, {"$set": {"role": "  ADMINISTRATOR "}})
        item = {"approver_id": str(self.hr_a["_id"]), "employee_user_id": str(self.employee["_id"])}
        employee = {"hr_admin_id": str(self.hr_a["_id"])}  # the HR Admin is the one holding it
        self.assertEqual(ar._escalation_recipients(item, employee), [str(self.admin["_id"])])
        db["users"].update_one({"_id": self.admin["_id"]}, {"$set": {"is_active": False}})
        db["users"].update_one({"_id": self.hr_b["_id"]}, {"$set": {"role": "hr  ADMIN"}})
        self.assertEqual(ar._escalation_recipients(item, employee), [str(self.hr_b["_id"])])

    def test_weekly_off_inbox_waiting_time_uses_the_current_stage(self):
        # Bug fix: the Weekly Off response carries its approval history.
        from app import weekly_off_selection
        submitted = NOW - timedelta(days=6)
        forwarded = NOW - timedelta(days=1)
        public = weekly_off_selection._public_request({
            "_id": ObjectId(), "dates": [{"attendance_date": "2027-01-09"}], "status": "pending", "submitted_at": submitted,
            "approval_history": [{"action": "assigned", "at": submitted}, {"action": "forwarded", "at": forwarded}],
        })
        self.assertEqual(ar.waiting_since(public), forwarded)

    def test_settings_are_hr_admin_only_and_disable_sending(self):
        with self.assertRaises(HTTPException) as error:
            ar.read_reminder_settings(self.manager["auth"])
        self.assertEqual(error.exception.status_code, 403)
        saved = ar.update_reminder_settings(
            ar.ReminderSettings(enabled=False, reminder_after_days=1, escalate_after_days=3, send_hour=9), self.hr_a["auth"])
        self.assertEqual((saved["enabled"], saved["reminder_after_days"], saved["updated_by_name"]), (False, 1, "Arun"))
        self.apply(0, waited_days=5)
        self.assertEqual(ar.run_approval_reminders(now=NOW)["reminders"], 0)
        with self.assertRaises(HTTPException) as error:
            ar.run_reminders_now(self.hr_a["auth"])
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()

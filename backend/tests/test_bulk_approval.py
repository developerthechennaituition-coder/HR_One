"""Bulk approve / reject for approval queues.

The helper tests need no database. The leave integration test runs against a
throwaway MongoDB database, for example:
    MONGODB_DATABASE=hrms_bulk_approval_test python -m unittest tests.test_bulk_approval
It skips unless the database name ends with "_test", and drops it afterwards.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_bulk_approval_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from pymongo.errors import PyMongoError  # noqa: E402

from app import attendance_requests, leave, reporting_manager as rm  # noqa: E402
from app.bulk_actions import BulkDecisionPayload, run_bulk  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402
from app.session import create_session, revoke_session  # noqa: E402

DAY = ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]


class BulkHelperTests(unittest.TestCase):
    def test_reject_needs_a_reason(self):
        with self.assertRaises(ValidationError):
            BulkDecisionPayload(ids=["a"], action="reject")
        with self.assertRaises(ValidationError):
            BulkDecisionPayload(ids=["a"], action="reject", remarks="  x ")
        self.assertEqual(BulkDecisionPayload(ids=["a"], action="reject", remarks=" Not eligible ").remarks, "Not eligible")

    def test_ids_are_cleaned_and_limited(self):
        payload = BulkDecisionPayload(ids=["a", " a ", "", "b"], action="approve")
        self.assertEqual(payload.ids, ["a", "b"])
        with self.assertRaises(ValidationError):
            BulkDecisionPayload(ids=[], action="approve")
        with self.assertRaises(ValidationError):
            BulkDecisionPayload(ids=[str(i) for i in range(101)], action="approve")

    def test_one_failure_does_not_stop_the_rest(self):
        def handler(request_id):
            if request_id == "locked":
                raise HTTPException(409, "Payroll-approved attendance is locked.")
            if request_id == "boom":
                raise RuntimeError("unexpected")
            return {"id": request_id}

        payload = BulkDecisionPayload(ids=["a", "locked", "boom", "b"], action="approve")
        with self.assertLogs("app.bulk_actions", level="INFO"):
            result = run_bulk("test", {"_id": "hr"}, payload, handler)
        self.assertEqual((result["total"], result["succeeded"], result["failed"]), (4, 2, 2))
        failed = {item["id"]: item for item in result["results"] if not item["ok"]}
        self.assertEqual(failed["locked"]["error"], "Payroll-approved attendance is locked.")
        self.assertEqual(failed["locked"]["status_code"], 409)
        self.assertEqual(failed["boom"]["status_code"], 500)


class BulkAttendanceDecisionTests(unittest.TestCase):
    def test_present_uses_requested_then_original_times(self):
        decision = attendance_requests._bulk_date_decision({
            "attendance_date": "2027-01-04", "requested_status": "Present",
            "requested_check_in_time": "09:30", "original_check_out_time": "18:30",
        }, "approve")
        self.assertEqual((decision.action, decision.final_status), ("approve", "Present"))
        self.assertEqual((decision.final_check_in_time, decision.final_check_out_time), ("09:30", "18:30"))
        self.assertIsNone(decision.final_permission_start_time)

    def test_half_day_only_carries_times_for_present_halves(self):
        decision = attendance_requests._bulk_date_decision({
            "attendance_date": "2027-01-04", "requested_status": "Half-Day Present",
            "requested_first_half_status": "Present", "requested_second_half_status": "Leave",
            "requested_first_half_check_in_time": "09:00", "requested_first_half_check_out_time": "13:00",
            "requested_second_half_check_in_time": "14:00",
        }, "approve")
        self.assertEqual((decision.final_first_half_status, decision.final_second_half_status), ("Present", "Leave"))
        self.assertEqual(decision.final_first_half_check_in_time, "09:00")
        self.assertIsNone(decision.final_second_half_check_in_time)

    def test_reject_carries_no_values(self):
        decision = attendance_requests._bulk_date_decision({"attendance_date": "2027-01-04", "requested_status": "Present"}, "reject")
        self.assertEqual(decision.action, "reject")
        self.assertIsNone(decision.final_status)


class BulkLeaveApprovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except PyMongoError as exc:
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)

    @classmethod
    def tearDownClass(cls):
        client.drop_database(db.name)

    def setUp(self):
        for name in ["users", "employee_details", "leave_requests", "leave_types", "leave_policies",
                     "leave_balances", "leave_notifications", "notification_sequences", "audit_logs", "permission_requests"]:
            db[name].delete_many({})
        clock = patch.object(leave, "company_now", return_value=datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc))
        clock.start()
        self.addCleanup(clock.stop)
        self.employee = self.make_user("Asha", "Employee")
        self.colleague = self.make_user("Ravi", "Employee")
        self.manager = self.make_user("Mani", "Employee")
        self.other_manager = self.make_user("Omar", "Employee")
        self.hod = self.make_user("Hari", "HR Manager")
        self.hr_a = self.make_user("Arun", "HR Admin")
        self.hr_b = self.make_user("Bala", "HR Admin")
        self.assign(self.employee, reporting_manager_id=self.manager, hod_id=self.hod, hr_admin_id=self.hr_a)
        self.assign(self.colleague, reporting_manager_id=self.other_manager, hod_id=self.hod, hr_admin_id=self.hr_a)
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

    def apply(self, user, start):
        return leave.apply_leave(leave.LeaveApplicationCreate(
            leave_type_id=self.leave_type, from_date=DAY[start], to_date=DAY[start], reason="Personal",
        ), user["auth"])

    def approver_of(self, request_id):
        approver_id = db["leave_requests"].find_one({"_id": ObjectId(request_id)})["approver_id"]
        user = db["users"].find_one({"_id": ObjectId(approver_id)})
        token = create_session(approver_id)
        self.addCleanup(revoke_session, token)
        return {**user, "auth": f"Bearer {token}"}

    def test_bulk_approve_runs_every_stage_check_and_reports_failures(self):
        first = self.apply(self.employee, 0)
        second = self.apply(self.employee, 1)
        not_mine = self.apply(self.colleague, 2)  # assigned to another manager
        result = leave.bulk_decide_leave(
            BulkDecisionPayload(ids=[first["id"], second["id"], not_mine["id"], "not-an-id"], action="approve"),
            self.manager["auth"],
        )
        self.assertEqual((result["succeeded"], result["failed"]), (2, 2))
        errors = {item["id"]: item["error"] for item in result["results"] if not item["ok"]}
        self.assertIn("another approver", errors[not_mine["id"]])
        self.assertEqual(db["leave_requests"].find_one({"_id": ObjectId(not_mine["id"])})["approver_id"], str(self.other_manager["_id"]))

        # Both moved on to the next stage; the next approver finishes them in one go.
        next_approver = self.approver_of(first["id"])
        self.assertNotEqual(str(next_approver["_id"]), str(self.manager["_id"]))
        final = leave.bulk_decide_leave(BulkDecisionPayload(ids=[first["id"], second["id"]], action="approve"), next_approver["auth"])
        self.assertEqual(final["succeeded"], 2, final)
        statuses = [r["status"] for r in db["leave_requests"].find({"_id": {"$in": [ObjectId(first["id"]), ObjectId(second["id"])]}})]
        self.assertEqual(statuses, ["approved", "approved"])
        used = lambda: db["leave_balances"].find_one({"user_id": str(self.employee["_id"])})["used"]  # noqa: E731
        self.assertEqual(used(), 2)
        # Re-running the same batch never double-counts.
        again = leave.bulk_decide_leave(BulkDecisionPayload(ids=[first["id"]], action="approve"), next_approver["auth"])
        self.assertEqual(again["failed"], 1)
        self.assertEqual(used(), 2)

    def test_approval_inbox_lists_only_my_items_and_bulk_approves_them(self):
        from app import approval_inbox
        mine = self.apply(self.employee, 0)
        theirs = self.apply(self.colleague, 1)
        inbox = approval_inbox.approval_inbox(self.manager["auth"])
        self.assertEqual([item["id"] for item in inbox["items"]], [mine["id"]])
        item = inbox["items"][0]
        self.assertEqual((item["type"], item["kind"], item["bulk"], item["employee_id"]), ("leave", "request", True, "E-Asha"))
        self.assertEqual((inbox["counts"]["leave"], inbox["counts"]["total"], inbox["counts"]["bulk"]), (1, 1, 1))
        self.assertEqual(inbox["errors"], [])
        other = approval_inbox.approval_inbox(self.other_manager["auth"])
        self.assertEqual([item["id"] for item in other["items"]], [theirs["id"]])
        self.assertEqual(approval_inbox.approval_inbox(self.employee["auth"])["counts"]["total"], 0)
        # Approving from the inbox uses the same bulk endpoint; the item leaves my inbox.
        leave.bulk_decide_leave(BulkDecisionPayload(ids=[item["id"]], action="approve"), self.manager["auth"])
        self.assertEqual(approval_inbox.approval_inbox(self.manager["auth"])["counts"]["total"], 0)
        with self.assertRaises(HTTPException) as error:
            approval_inbox.approval_inbox(None)
        self.assertEqual(error.exception.status_code, 401)

    def test_bulk_result_reports_forwarded_not_approved_or_rejected_at_a_manager_stage(self):
        # Bug fix: a manager-stage decision forwards the request; the summary must say so.
        first = self.apply(self.employee, 0)
        second = self.apply(self.employee, 1)
        approved = leave.bulk_decide_leave(BulkDecisionPayload(ids=[first["id"]], action="approve"), self.manager["auth"])
        self.assertEqual(approved["outcomes"], {"approved": 0, "rejected": 0, "forwarded": 1})
        self.assertEqual(approved["results"][0]["outcome"], "forwarded")
        rejected = leave.bulk_decide_leave(BulkDecisionPayload(ids=[second["id"]], action="reject", remarks="Busy week"), self.manager["auth"])
        self.assertEqual(rejected["outcomes"], {"approved": 0, "rejected": 0, "forwarded": 1})
        self.assertEqual(db["leave_requests"].find_one({"_id": ObjectId(second["id"])})["status"], "pending")
        final = self.approver_of(first["id"])
        done = leave.bulk_decide_leave(BulkDecisionPayload(ids=[first["id"]], action="approve"), final["auth"])
        self.assertEqual(done["outcomes"]["approved"], 1)

    def test_inbox_summary_matches_the_inbox_without_side_effects(self):
        # Bug fix: the sidebar badge must count only, without running the inbox or its sweeps.
        from app import approval_inbox
        self.apply(self.employee, 0)
        self.apply(self.colleague, 1)
        now = datetime.now(timezone.utc)
        # Attendance requests: one at the HR Admin stage, one still with a manager.
        at_hr = db["attendance_requests"].insert_one({
            "request_type": "attendance_correction", "status": "pending", "user_id": str(self.employee["_id"]),
            "employee_name": "Asha", "employee_id": "E-Asha", "dates": [{"attendance_date": "2026-12-28", "requested_status": "Present"}],
            "approval_chain": [{"stage": "reporting_manager", "user_id": str(self.manager["_id"])}, {"stage": "hr_admin", "user_id": str(self.hr_a["_id"])}],
            "approval_stage_index": 1, "current_approver_stage": "hr_admin", "current_approver_id": str(self.hr_a["_id"]),
            "submitted_at": now - timedelta(days=2),
        }).inserted_id
        db["attendance_requests"].insert_one({
            "request_type": "attendance_correction", "status": "pending", "user_id": str(self.colleague["_id"]),
            "employee_name": "Ravi", "employee_id": "E-Ravi", "dates": [{"attendance_date": "2026-12-29", "requested_status": "Present"}],
            "approval_chain": [{"stage": "reporting_manager", "user_id": str(self.other_manager["_id"])}, {"stage": "hr_admin", "user_id": str(self.hr_a["_id"])}],
            "approval_stage_index": 0, "current_approver_stage": "reporting_manager", "current_approver_id": str(self.other_manager["_id"]),
            "submitted_at": now - timedelta(days=1),
        })
        self.addCleanup(db["attendance_requests"].delete_many, {})
        with patch.object(leave, "_expire_medical_document_deadlines") as sweep:
            for user in (self.manager, self.other_manager, self.hr_a, self.hr_b, self.employee):
                summary = approval_inbox.approval_inbox_summary(user["auth"])["counts"]
                self.assertEqual(summary["total"], approval_inbox.approval_inbox(user["auth"])["counts"]["total"], user["name"])
        # The summary itself never ran the sweep: only the 5 full inbox loads did.
        self.assertEqual(sweep.call_count, 5)
        hr_items = [item["id"] for item in approval_inbox.approval_inbox(self.hr_b["auth"])["items"] if item["type"] == "attendance_request"]
        self.assertEqual(hr_items, [str(at_hr)])  # any HR Admin at the final stage, never the manager-stage one
        self.assertEqual(approval_inbox.approval_inbox_summary(self.other_manager["auth"])["counts"]["attendance_request"], 1)

    def test_bulk_reject_at_final_stage_records_the_reason(self):
        request = self.apply(self.employee, 0)
        leave.approve_leave(request["id"], leave.LeaveDecisionPayload(), self.manager["auth"])
        final_approver = self.approver_of(request["id"])
        result = leave.bulk_decide_leave(
            BulkDecisionPayload(ids=[request["id"]], action="reject", remarks="Project deadline"),
            final_approver["auth"],
        )
        self.assertEqual(result["succeeded"], 1, result)
        saved = db["leave_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual(saved["status"], "rejected")
        self.assertIn("Project deadline", str(saved.get("approval_history")))

if __name__ == "__main__":
    unittest.main()

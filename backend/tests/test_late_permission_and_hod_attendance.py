"""WFH Late Permission display/count/routing, Weekly Off routing and HOD attendance scope."""

import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_late_permission_hod_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app import approval_reminders, attendance, attendance_requests, leave, time_adjustments, weekly_off_selection  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402
from app.timezone import ORG_TIMEZONE  # noqa: E402

LATE = leave.WFH_LATE_PERMISSION_REQUEST_TYPE


class LatePermissionAndHodAttendanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        db["attendance"].create_index([("user_id", 1), ("attendance_date", 1)], unique=True)
        attendance_requests.ensure_attendance_request_indexes()

    @classmethod
    def tearDownClass(cls):
        if db.name.endswith("_test"):
            client.drop_database(db.name)

    def setUp(self):
        for name in db.list_collection_names():
            if name not in {"attendance", "attendance_request_date_claims"}:
                db[name].delete_many({})
        db["attendance"].delete_many({})
        db["attendance_request_date_claims"].delete_many({})

        def person(name, code, role="Employee", **extra):
            return {"_id": ObjectId(), "name": name, "employee_id": code, "role": role,
                    "is_active": True, "date_of_joining": "2026-01-01", **extra}

        self.hod = person("HOD", "HOD1", "HR Manager")
        self.admin = person("HR Admin", "HR1", "HR Admin")
        self.line = person("Line Manager", "LM1")
        self.manager = person("Reporting Manager", "RM1")
        self.employee = person("Asha", "E100", hod_id=str(self.hod["_id"]), hr_admin_id=str(self.admin["_id"]),
                               reporting_manager_id=str(self.manager["_id"]), department="Sales")
        self.other_manager = person("Other Manager", "RM9")
        self.outsider = person("Ravi", "E900", reporting_manager_id=str(self.other_manager["_id"]), department="Finance")
        self.users = {
            "hod": self.hod, "admin": self.admin, "line": self.line, "manager": self.manager,
            "employee": self.employee, "outsider": self.outsider, "other_manager": self.other_manager,
        }
        self._save_users()
        current = self.current_user
        for patcher in (
            patch.object(leave, "_current_user", side_effect=current),
            patch.object(attendance, "_current_user", side_effect=current),
            patch.object(attendance_requests, "_current_user", side_effect=current),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _save_users(self):
        db["users"].delete_many({})
        db["users"].insert_many([dict(user) for user in self.users.values()])

    def current_user(self, authorization):
        key = str(authorization or "").removeprefix("Bearer ")
        user = db["users"].find_one({"_id": self.users[key]["_id"]}) if key in self.users else None
        if not user:
            raise HTTPException(401, "Authentication required")
        return user

    def assert_http(self, code, func, *args, **kwargs):
        with self.assertRaises(HTTPException) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status_code, code, caught.exception.detail)
        return caught.exception

    # ------------------------------------------------------------------ helpers
    def submit_late_permission(self, day: date):
        user = db["users"].find_one({"_id": self.employee["_id"]})
        at = lambda hh, mm: datetime(day.year, day.month, day.day, hh, mm, tzinfo=ORG_TIMEZONE)  # noqa: E731
        attendance._submit_wfh_late_check_in_request(
            user, at(12, 34), at(9, 0), at(11, 30), at(9, 30), at(13, 34), at(12, 34),
        )
        return db["permission_requests"].find_one({"user_id": str(self.employee["_id"]), "permission_date": day.isoformat()})

    def late_row(self, day: str, status: str):
        db["permission_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "request_type": LATE, "permission_date": day,
            "start_time": "09:30", "end_time": "11:00", "reason": "late", "status": status,
            "approver_id": str(self.manager["_id"]), "approval_stage": "reporting_manager",
            "created_at": datetime.now(timezone.utc),
        })

    # --------------------------------------------------- 1 + 3: display & count
    def test_late_permission_details_and_monthly_count_match_approval_views(self):
        self.users["manager"]["reporting_manager_id"] = str(self.line["_id"])
        self._save_users()
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ORG_TIMEZONE)
        with patch.object(leave, "company_now", return_value=now):
            created = self.submit_late_permission(now.date())
            self.late_row("2026-12-01", "approved")    # first day of the month counts
            self.late_row("2026-12-05", "rejected")
            self.late_row("2026-12-06", "cancelled")   # cancelled is not counted
            self.late_row("2026-11-30", "approved")    # previous month is not counted
            # A regular Permission must not be counted as a Late Permission.
            db["permission_requests"].insert_one({
                "user_id": str(self.employee["_id"]), "permission_date": "2026-12-10",
                "start_time": "15:00", "end_time": "16:00", "reason": "regular", "status": "approved",
            })

            mine = leave.my_late_permission_requests("Bearer employee")
            summary = mine["summary"]
            self.assertEqual((summary["month"], summary["total"], summary["approved"], summary["pending"], summary["rejected"]),
                             ("2026-12", 3, 1, 1, 1))
            self.assertEqual(summary["timezone"], "Asia/Kolkata")
            self.assertEqual(len(mine["requests"]), 5)
            latest = next(item for item in mine["requests"] if item["id"] == str(created["_id"]))
            self.assertEqual((latest["permission_date"], latest["start_time"], latest["end_time"]), ("2026-12-23", "09:30", "13:34"))
            self.assertEqual(latest["check_in_clicked_time"], "12:34")
            self.assertEqual((latest["status"], latest["approver_name"]), ("pending", "Reporting Manager"))
            self.assertIn("WFH late check-in attempted at 12:34", latest["reason"])
            self.assertFalse(latest["can_request_cancellation"])

            # The existing regular Permission list is unchanged.
            regular = leave.my_permission_requests("Bearer employee")
            self.assertEqual([item["reason"] for item in regular], ["regular"])

            # Approval queue, approval inbox source and status modal show the same count.
            queue = leave.pending_permission_requests("Bearer manager")["requests"]
            queued = next(item for item in queue if item["id"] == str(created["_id"]))
            self.assertEqual(queued["late_permission_month_summary"], summary)
            status = leave.leave_approval_status("wfh_late_check_in", str(created["_id"]), "Bearer manager")
            self.assertEqual(status["late_permission_month_summary"], summary)

            # Approval moves the count from pending to approved in every view.
            leave.approve_permission(str(created["_id"]), leave.LeaveDecisionPayload(), "Bearer manager")
            leave.approve_permission(str(created["_id"]), leave.LeaveDecisionPayload(), "Bearer line")
            after = leave.my_late_permission_requests("Bearer employee")
            self.assertEqual((after["summary"]["approved"], after["summary"]["pending"]), (2, 0))
            decided = next(item for item in after["requests"] if item["id"] == str(created["_id"]))
            self.assertEqual((decided["status"], decided["decided_by_name"]), ("approved", "Line Manager"))

    def test_monthly_count_uses_organization_timezone_month(self):
        self.late_row("2026-12-31", "approved")
        # 00:10 IST on 1 Jan is still 31 Dec in UTC: the IST month must be used.
        new_year = datetime(2027, 1, 1, 0, 10, tzinfo=ORG_TIMEZONE)
        self.assertEqual(new_year.astimezone(timezone.utc).date(), date(2026, 12, 31))
        with patch.object(leave, "company_now", return_value=new_year):
            summary = leave.wfh_late_permission_month_summary(str(self.employee["_id"]))
        self.assertEqual((summary["month"], summary["total"]), ("2027-01", 0))

    # ------------------------------------------------- 2: attendance integration
    def test_attendance_labels_late_permission_separately_with_unchanged_interval(self):
        self.late_row("2026-12-01", "approved")
        db["permission_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "permission_date": "2026-12-01",
            "start_time": "15:00", "end_time": "16:00", "reason": "regular", "status": "approved",
        })
        entries = attendance._collect_permissions(str(self.employee["_id"]), "2026-12-01", "2026-12-02", {})["2026-12-01"]
        by_type = {entry["permission_type"]: entry for entry in entries}
        self.assertEqual(by_type["late_permission"]["label"], "Late Permission")
        self.assertEqual(by_type["late_permission"]["source"], "WFH Late Permission")
        self.assertEqual(by_type["late_permission"]["_interval"], (9 * 60 + 30, 11 * 60))  # calculation input unchanged
        self.assertEqual(by_type["permission"]["source"], "Permission Request")

        calendar_entries = attendance_requests._permissions_by_date(str(self.employee["_id"]), date(2026, 12, 1), date(2026, 12, 1))
        self.assertEqual(sorted(item["label"] for item in calendar_entries[date(2026, 12, 1)]), ["Late Permission", "Permission"])

    # ------------------------------------------------------- 4: approval routing
    def test_late_permission_routes_reporting_manager_then_line_manager(self):
        self.users["manager"]["reporting_manager_id"] = str(self.line["_id"])
        self._save_users()
        record = self.submit_late_permission(date(2026, 12, 23))
        self.assertEqual([step["stage"] for step in record["approval_chain"]], ["reporting_manager", "line_manager"])
        request_id = str(record["_id"])
        for unauthorized in ("Bearer line", "Bearer hod", "Bearer admin", "Bearer employee"):
            self.assert_http(403, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), unauthorized)
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        forwarded = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual((forwarded["status"], forwarded["approver_id"]), ("pending", str(self.line["_id"])))
        self.assert_http(403, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), "Bearer hod")
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer line")["status"], "approved")

    def test_late_permission_without_line_manager_goes_to_hod(self):
        record = self.submit_late_permission(date(2026, 12, 23))
        self.assertEqual([step["stage"] for step in record["approval_chain"]], ["reporting_manager", "hod"])
        request_id = str(record["_id"])
        self.assert_http(403, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), "Bearer hod")
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer hod")["status"], "approved")

    def _weekly_off(self):
        today = date(2026, 10, 25)
        for target in (weekly_off_selection, attendance_requests):
            patcher = patch.object(target, "company_today", return_value=today)
            patcher.start()
            self.addCleanup(patcher.stop)
        result = weekly_off_selection.create_weekly_off_selections(
            weekly_off_selection.WeeklyOffSelectionPayload(attendance_dates=[today]), "Bearer employee",
        )
        return today, result["requests"][0]

    def _decide_weekly_off(self, request_id, auth, action="approve"):
        return weekly_off_selection.decide_weekly_off_selection(
            request_id, weekly_off_selection.WeeklyOffDecisionPayload(action=action), auth,
        )

    def _weekly_off_status(self, day):
        record = db["attendance"].find_one({"user_id": str(self.employee["_id"]), "attendance_date": day.isoformat()})
        return (record or {}).get("status")

    def test_weekly_off_routes_reporting_manager_then_line_manager(self):
        self.users["manager"]["reporting_manager_id"] = str(self.line["_id"])
        self._save_users()
        day, request = self._weekly_off()
        stored = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual([step["stage"] for step in stored["approval_chain"]], ["reporting_manager", "line_manager"])
        self.assert_http(403, self._decide_weekly_off, request["id"], "Bearer line")
        self._decide_weekly_off(request["id"], "Bearer manager")
        forwarded = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual((forwarded["approval_stage"], forwarded["approver_id"]), ("line_manager", str(self.line["_id"])))
        self.assert_http(403, self._decide_weekly_off, request["id"], "Bearer hod")
        self._decide_weekly_off(request["id"], "Bearer line")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    def test_weekly_off_without_line_manager_goes_to_hod(self):
        day, request = self._weekly_off()
        self._decide_weekly_off(request["id"], "Bearer manager")
        forwarded = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual((forwarded["approval_stage"], forwarded["approver_id"]), ("hod", str(self.hod["_id"])))
        self.assertIsNone(self._weekly_off_status(day))
        self._decide_weekly_off(request["id"], "Bearer hod")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    def test_weekly_off_is_not_stuck_when_reporting_manager_is_also_the_hod(self):
        # No Line Manager, and the HOD fallback is the Reporting Manager.
        self.users["employee"]["reporting_manager_id"] = str(self.hod["_id"])
        self._save_users()
        day, request = self._weekly_off()
        stored = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual([step["approver_id"] for step in stored["approval_chain"]], [str(self.hod["_id"])])
        self._decide_weekly_off(request["id"], "Bearer hod")
        final = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual(final["status"], "approved")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    # --------------------------------------------------- 5: HOD attendance scope
    def test_hod_sees_only_allocated_employees_and_cannot_export(self):
        employees = attendance.list_department_employees(department_id="all", search=None, authorization="Bearer hod")
        self.assertEqual({row["user_id"] for row in employees}, {str(self.employee["_id"])})
        departments = attendance.list_attendance_departments(authorization="Bearer hod")
        self.assertEqual([(item["department_name"], item["employee_count"]) for item in departments], [("Sales", 1)])
        admin_departments = {item["department_name"] for item in attendance.list_attendance_departments(authorization="Bearer admin")}
        self.assertTrue({"Sales", "Finance"} <= admin_departments)

        # HR Admin keeps the full list.
        admin_ids = {row["user_id"] for row in attendance.list_department_employees(department_id="all", search=None, authorization="Bearer admin")}
        self.assertTrue({str(self.employee["_id"]), str(self.outsider["_id"])} <= admin_ids)

        allowed, blocked = str(self.employee["_id"]), str(self.outsider["_id"])
        self.assertEqual(str(attendance._report_employee(allowed, "Bearer hod", allow_hod=True)["_id"]), allowed)
        self.assert_http(403, attendance._report_employee, blocked, "Bearer hod", allow_hod=True)
        self.assert_http(403, attendance.get_user_monthly_attendance_details, blocked, 2026, 12, "Bearer hod")
        self.assert_http(403, attendance_requests.employee_attendance_calendar, blocked, 2026, 12, "Bearer hod")
        self.assert_http(403, attendance.get_daily_attendance_breakdown, blocked, "2026-12-01", "Bearer hod")
        calendar = attendance_requests.employee_attendance_calendar(allowed, 2026, 12, "Bearer hod")
        self.assertTrue(calendar["days"])
        # The HOD is assigned directly (hod_id), not through the reporting chain.
        attendance.get_daily_attendance_breakdown(allowed, "2026-12-01", "Bearer hod")

        # Export stays HR Admin / Administrator only, even for allocated employees.
        self.assert_http(403, attendance.export_user_monthly_attendance, allowed, 2026, 12, "Bearer hod")
        self.assert_http(403, attendance.get_attendance_export_options, 2026, 12, "all", "Bearer hod")
        self.assert_http(403, attendance.export_multiple_employee_attendance, {"year": 2026, "month": 12, "employee_ids": [allowed]}, "Bearer hod")

        # Other roles still have no Employee Attendance access.
        self.assert_http(403, attendance.list_department_employees, department_id="all", search=None, authorization="Bearer manager")
        self.assert_http(403, attendance_requests.employee_attendance_calendar, allowed, 2026, 12, "Bearer employee")

    # ------------------------------------------- re-routing on assignment changes
    def _set_user(self, key, **fields):
        self.users[key].update(fields)
        for name, value in fields.items():
            if value is None:
                self.users[key].pop(name, None)
        self._save_users()

    def _reroute(self, *keys):
        # The single hook every assignment change already calls (user edit,
        # activation, deletion, Reporting Manager change).
        leave.reroute_pending_leave_requests({str(self.users[key]["_id"]) for key in keys})

    def _notified(self, key, request_id):
        return db["leave_notifications"].find_one({
            "recipient_user_id": str(self.users[key]["_id"]),
            "$or": [{"permission_request_id": request_id}, {"weekly_off_request_id": request_id}],
        }) is not None

    def test_permission_moves_from_inactive_line_manager_to_hod(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        record = self.submit_late_permission(date(2026, 12, 23))
        request_id = str(record["_id"])
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        self._set_user("line", is_active=False)
        self._reroute("line")
        moved = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual((moved["approval_stage"], moved["approver_id"]), ("hod", str(self.hod["_id"])))
        self.assertEqual(moved["approval_history"][-1]["action"], "reassigned")
        self.assertTrue(self._notified("hod", request_id))
        # The Reporting Manager's approval is not asked for again.
        self.assert_http(403, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer hod")["status"], "approved")

    def test_permission_follows_a_new_reporting_manager_and_refreshes_later_steps(self):
        record = self.submit_late_permission(date(2026, 12, 23))
        request_id = str(record["_id"])
        # Same Reporting Manager, but a Line Manager is now assigned above them.
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        self._reroute("manager")
        refreshed = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual(refreshed["approver_id"], str(self.manager["_id"]))
        self.assertEqual([step["stage"] for step in refreshed["approval_chain"]], ["reporting_manager", "line_manager"])
        # The employee is then moved to another Reporting Manager.
        self._set_user("employee", reporting_manager_id=str(self.other_manager["_id"]))
        self._reroute("employee")
        self.assert_http(403, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer other_manager")
        forwarded = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual((forwarded["approval_stage"], forwarded["approver_id"]), ("hod", str(self.hod["_id"])))

    def test_regular_permission_is_rerouted_too(self):
        chain = leave.resolve_permission_approval_chain(db["users"].find_one({"_id": self.employee["_id"]}))
        inserted = db["permission_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "permission_date": "2026-12-24", "start_time": "15:00",
            "end_time": "16:00", "reason": "regular", "status": "pending", "approval_chain": chain,
            "approval_stage": "reporting_manager", "approver_id": str(self.manager["_id"]),
            "reporting_manager_id": str(self.manager["_id"]), "approval_history": [],
        })
        self._set_user("manager", is_active=False)
        self._reroute("manager")
        record = db["permission_requests"].find_one({"_id": inserted.inserted_id})
        # The Reporting Manager left and nobody else is the employee's Reporting Manager.
        self.assertIsNone(record["approver_id"])
        self.assertIn("Reporting Manager", record["routing_problem"])

    def test_unassigned_permission_waits_for_hr_admin_then_resumes(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        record = self.submit_late_permission(date(2026, 12, 23))
        request_id = str(record["_id"])
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        # Line Manager leaves and no HOD is assigned: no valid final approver.
        self._set_user("employee", hod_id=None, hr_admin_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        stuck = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertIsNone(stuck["approver_id"])
        self.assertTrue(stuck["routing_problem"])
        # Neither the stored manager nor anyone else may decide it meanwhile.
        for auth in ("Bearer manager", "Bearer hod", "Bearer admin"):
            self.assert_http(409, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), auth)
        self.assertEqual(leave.pending_permission_requests("Bearer manager")["requests"], [])
        mine = leave.my_late_permission_requests("Bearer employee")["requests"][0]
        self.assertIsNone(mine["approver_name"])
        self.assertTrue(mine["routing_problem"])
        # HR Admin assigns an HOD: the request resumes at the final step.
        self._set_user("employee", hod_id=str(self.hod["_id"]))
        self._reroute("employee")
        resumed = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual((resumed["approval_stage"], resumed["approver_id"]), ("hod", str(self.hod["_id"])))
        self.assertNotIn("routing_problem", resumed)
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer hod")["status"], "approved")

    def test_weekly_off_moves_from_inactive_line_manager_to_hod(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        day, request = self._weekly_off()
        self._decide_weekly_off(request["id"], "Bearer manager")
        self._set_user("line", is_active=False)
        self._reroute("line")
        moved = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual((moved["approval_stage"], moved["approver_id"], moved["approver_name"]), ("hod", str(self.hod["_id"]), "HOD"))
        self.assertTrue(self._notified("hod", request["id"]))
        self._decide_weekly_off(request["id"], "Bearer hod")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    def test_weekly_off_follows_a_new_reporting_manager(self):
        day, request = self._weekly_off()
        self._set_user("employee", reporting_manager_id=str(self.other_manager["_id"]))
        self._reroute("employee")
        moved = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual((moved["approval_stage"], moved["approver_id"]), ("reporting_manager", str(self.other_manager["_id"])))
        self.assert_http(403, self._decide_weekly_off, request["id"], "Bearer manager")
        self._decide_weekly_off(request["id"], "Bearer other_manager")
        self._decide_weekly_off(request["id"], "Bearer hod")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    def test_unassigned_weekly_off_cannot_use_the_legacy_reporting_manager_path(self):
        day, request = self._weekly_off()
        self._set_user("employee", hod_id=None, hr_admin_id=None)   # no Line Manager and no HOD
        self._reroute("employee")
        stuck = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertIsNone(stuck["approver_id"])
        self.assertTrue(stuck["routing_problem"])
        for auth in ("Bearer manager", "Bearer admin"):
            self.assert_http(409, self._decide_weekly_off, request["id"], auth)
        self.assertEqual(weekly_off_selection.pending_weekly_off_selections("Bearer manager"), [])
        self.assertTrue(weekly_off_selection.my_weekly_off_selections("Bearer employee")["requests"][0]["routing_problem"])
        # Activating/assigning the HOD lets the request resume at its own stage.
        self._set_user("employee", hod_id=str(self.hod["_id"]))
        self._reroute("hod")
        resumed = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual((resumed["approval_stage"], resumed["approver_id"]), ("reporting_manager", str(self.manager["_id"])))
        self._decide_weekly_off(request["id"], "Bearer manager")
        self._decide_weekly_off(request["id"], "Bearer hod")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    # ------------------------------------- re-routing pending cancellation approvals
    def _approved_with_cancellation(self, collection_name, chain_keys, **fields):
        chain = [{"stage": stage, "approver_id": str(self.users[key]["_id"]), "approver_name": self.users[key]["name"]}
                 for stage, key in chain_keys]
        record = {
            "user_id": str(self.employee["_id"]), "status": "approved", "approval_chain": chain,
            "approval_stage": chain[-1]["stage"], "approver_id": chain[-1]["approver_id"],
            "decided_by": chain[-1]["approver_id"], "approval_history": [], **fields,
        }
        record["_id"] = db[collection_name].insert_one(record).inserted_id
        collection = leave.permission_requests_collection if collection_name == "permission_requests" else leave.leave_requests_collection
        leave._cancellation_request(collection, record, db["users"].find_one({"_id": self.users[chain_keys[0][1]]["_id"]}),
                                    "plans changed", datetime.now(timezone.utc))
        return str(record["_id"])

    def _approved_permission(self, chain_keys):
        chain = [{"stage": stage, "approver_id": str(self.users[key]["_id"]), "approver_name": self.users[key]["name"]}
                 for stage, key in chain_keys]
        return str(db["permission_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "status": "approved", "approval_chain": chain,
            "approval_stage": chain[-1]["stage"], "approver_id": chain[-1]["approver_id"],
            "decided_by": chain[-1]["approver_id"], "approval_history": [],
            "permission_date": "2099-01-15", "start_time": "15:00", "end_time": "16:00", "reason": "regular",
        }).inserted_id)

    def _permission_with_cancellation(self, chain_keys):
        # The employee asks through the real endpoint.
        request_id = self._approved_permission(chain_keys)
        leave.request_permission_cancellation(request_id, leave.CancellationRequestPayload(reason="plans changed"), "Bearer employee")
        return request_id

    def test_permission_cancellation_goes_to_the_final_approver(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        request_id = self._permission_with_cancellation([("reporting_manager", "manager"), ("line_manager", "line")])
        cancellation = self._cancellation("permission_requests", request_id)
        self.assertEqual((cancellation["approval_stage"], cancellation["approver_id"]), ("line_manager", str(self.line["_id"])))
        self.assertEqual([step["approver_id"] for step in cancellation["approval_chain"]], [str(self.line["_id"])])
        self.assertTrue(self._notified("line", request_id))
        self.assertEqual(leave.pending_permission_requests("Bearer manager")["cancellation_requests"], [])
        self.assertEqual([item["id"] for item in leave.pending_permission_requests("Bearer line")["cancellation_requests"]], [request_id])
        self.assert_http(403, self._decide_permission_cancellation, request_id, "Bearer manager")
        self._decide_permission_cancellation(request_id, "Bearer line")
        self.assertEqual(db["permission_requests"].find_one({"_id": ObjectId(request_id)})["status"], "cancelled")

    def test_startup_moves_existing_permission_cancellations_to_the_final_approver(self):
        request_id = self._approved_permission([("reporting_manager", "manager"), ("hod", "hod")])
        record = db["permission_requests"].find_one({"_id": ObjectId(request_id)})
        # Requested under the old rule: assigned to the first step (Reporting Manager).
        leave._cancellation_request(leave.permission_requests_collection, record,
                                    db["users"].find_one({"_id": self.manager["_id"]}), "old", datetime.now(timezone.utc))
        self.assertEqual(self._cancellation("permission_requests", request_id)["approver_id"], str(self.manager["_id"]))
        leave._reconcile_permission_cancellation_approvers()
        leave._reconcile_permission_cancellation_approvers()   # idempotent
        cancellation = self._cancellation("permission_requests", request_id)
        self.assertEqual((cancellation["approval_stage"], cancellation["approver_id"]), ("hod", str(self.hod["_id"])))
        self.assertEqual(db["leave_notifications"].count_documents({
            "recipient_user_id": str(self.hod["_id"]), "permission_request_id": request_id}), 1)
        self._decide_permission_cancellation(request_id, "Bearer hod")
        self.assertEqual(db["permission_requests"].find_one({"_id": ObjectId(request_id)})["status"], "cancelled")

    def _decide_permission_cancellation(self, request_id, auth, decision="approve"):
        return leave.decide_permission_cancellation(request_id, decision, leave.LeaveDecisionPayload(), auth)

    def _cancellation(self, collection_name, request_id):
        return db[collection_name].find_one({"_id": ObjectId(request_id)})["cancellation"]

    def test_leave_cancellation_next_step_moves_from_inactive_line_manager_to_hod(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        leave_type_id = str(db["leave_types"].insert_one({"code": "CL", "name": "Casual Leave", "is_active": True}).inserted_id)
        request_id = self._approved_with_cancellation(
            "leave_requests", [("reporting_manager", "manager"), ("line_manager", "line")],
            from_date="2027-01-15", to_date="2027-01-15", days=1.0, employee_name="Asha", leave_type_id=leave_type_id,
        )
        self._set_user("line", is_active=False)
        self._reroute("line")
        cancellation = self._cancellation("leave_requests", request_id)
        # The active Reporting Manager keeps the current decision; only the gone step changes.
        self.assertEqual(cancellation["approver_id"], str(self.manager["_id"]))
        self.assertEqual([(step["stage"], step["approver_id"]) for step in cancellation["approval_chain"]],
                         [("reporting_manager", str(self.manager["_id"])), ("hod", str(self.hod["_id"]))])
        # Previously this failed with "The next cancellation approver is unavailable".
        leave.decide_leave_cancellation(request_id, "approve", leave.LeaveDecisionPayload(), "Bearer manager")
        forwarded = self._cancellation("leave_requests", request_id)
        self.assertEqual((forwarded["approval_stage"], forwarded["approver_id"]), ("hod", str(self.hod["_id"])))

    def test_active_original_cancellation_approver_is_not_replaced_by_a_reassignment(self):
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        request_id = self._permission_with_cancellation([("reporting_manager", "manager"), ("hod", "hod")])
        self._set_user("employee", hod_id=str(hod2["_id"]))
        self._reroute("employee")
        cancellation = self._cancellation("permission_requests", request_id)
        self.assertEqual(cancellation["approver_id"], str(self.hod["_id"]))
        self.assertNotIn("routing_problem", cancellation)

    def test_cancellation_without_a_successor_waits_then_resumes(self):
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        request_id = self._permission_with_cancellation([("reporting_manager", "manager"), ("hod", "hod")])
        # The final approver (HOD) leaves, the employee still points at them and
        # no HR Admin is assigned either: nobody can take over.
        self._set_user("employee", hr_admin_id=None)
        self._set_user("hod", is_active=False)
        self._reroute("hod")
        cancellation = self._cancellation("permission_requests", request_id)
        self.assertIsNone(cancellation["approver_id"])
        self.assertTrue(cancellation["routing_problem"])
        for auth in ("Bearer manager", "Bearer admin", "Bearer hod2"):
            self.assert_http(409, self._decide_permission_cancellation, request_id, auth)
        self.assertEqual(leave.pending_permission_requests("Bearer manager")["cancellation_requests"], [])
        # HR Admin assigns a new HOD: the cancellation resumes with them at the same stage.
        self._set_user("employee", hod_id=str(hod2["_id"]))
        self._reroute("employee")
        resumed = self._cancellation("permission_requests", request_id)
        self.assertEqual((resumed["approval_stage"], resumed["approver_id"]), ("hod", str(hod2["_id"])))
        self.assertNotIn("routing_problem", resumed)
        self.assertTrue(self._notified("hod2", request_id))
        self._decide_permission_cancellation(request_id, "Bearer hod2")
        self.assertEqual(self._cancellation("permission_requests", request_id)["status"], "approved")

    def test_leave_cancellation_is_rerouted_too(self):
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        request_id = self._approved_with_cancellation(
            "leave_requests", [("reporting_manager", "manager"), ("hod", "hod")],
            from_date="2027-01-15", to_date="2027-01-16", days=2.0, employee_name="Asha",
        )
        leave_doc = db["leave_requests"].find_one({"_id": ObjectId(request_id)})
        self.assertEqual(leave_doc["cancellation"]["approver_id"], str(self.manager["_id"]))
        self._set_user("hod", is_active=False)
        self._set_user("employee", hod_id=str(hod2["_id"]))
        self._reroute("hod")
        cancellation = self._cancellation("leave_requests", request_id)
        self.assertEqual(cancellation["approval_chain"][-1]["approver_id"], str(hod2["_id"]))
        self.assertEqual(cancellation["approver_id"], str(self.manager["_id"]))

    def test_weekly_off_cancellation_moves_from_inactive_original_approver(self):
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        day, request = self._weekly_off()
        self._set_user("employee", hr_admin_id=None)
        # Make the HR Admin fallback unavailable to exercise the unassigned path.
        self._set_user("admin", is_active=False)
        self._decide_weekly_off(request["id"], "Bearer manager")
        self._decide_weekly_off(request["id"], "Bearer hod")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")
        weekly_off_selection.cancel_my_weekly_off_selection(request["id"], "Bearer employee")
        self.assertEqual(self._cancellation("attendance_requests", request["id"])["approver_id"], str(self.hod["_id"]))
        # The approving HOD leaves and the employee still points at them: unassigned.
        self._set_user("hod", is_active=False)
        self._reroute("hod")
        stuck = self._cancellation("attendance_requests", request["id"])
        self.assertIsNone(stuck["approver_id"])
        self.assertTrue(stuck["routing_problem"])
        for auth in ("Bearer admin", "Bearer manager"):
            with self.assertRaises(HTTPException) as caught:
                weekly_off_selection.decide_weekly_off_cancellation(
                    request["id"], weekly_off_selection.WeeklyOffDecisionPayload(action="approve"), auth)
            self.assertEqual(caught.exception.status_code, 409)
        # A new HOD is assigned: the cancellation resumes with them.
        self._set_user("employee", hod_id=str(hod2["_id"]))
        self._reroute("employee")
        resumed = self._cancellation("attendance_requests", request["id"])
        self.assertEqual((resumed["approval_stage"], resumed["approver_id"]), ("hod", str(hod2["_id"])))
        self.assertTrue(self._notified("hod2", request["id"]))
        weekly_off_selection.decide_weekly_off_cancellation(
            request["id"], weekly_off_selection.WeeklyOffDecisionPayload(action="approve"), "Bearer hod2")
        self.assertEqual(db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})["status"], "cancelled")

    # ------------------------- no Line Manager and no HOD: forward to HR Admin
    def test_permission_without_line_manager_or_hod_goes_to_hr_admin(self):
        self._set_user("employee", hod_id=None)
        record = self.submit_late_permission(date(2026, 12, 23))
        self.assertEqual([(step["stage"], step["approver_id"]) for step in record["approval_chain"]],
                         [("reporting_manager", str(self.manager["_id"])), ("hr_admin", str(self.admin["_id"]))])
        request_id = str(record["_id"])
        self.assert_http(403, leave.approve_permission, request_id, leave.LeaveDecisionPayload(), "Bearer admin")
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        self.assertEqual(db["permission_requests"].find_one({"_id": record["_id"]})["approver_id"], str(self.admin["_id"]))
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer admin")["status"], "approved")

    def test_weekly_off_without_line_manager_or_hod_goes_to_hr_admin(self):
        self._set_user("employee", hod_id=None)
        day, request = self._weekly_off()
        stored = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual([step["stage"] for step in stored["approval_chain"]], ["reporting_manager", "hr_admin"])
        self._decide_weekly_off(request["id"], "Bearer manager")
        forwarded = db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})
        self.assertEqual((forwarded["approval_stage"], forwarded["approver_id"]), ("hr_admin", str(self.admin["_id"])))
        self._decide_weekly_off(request["id"], "Bearer admin")
        self.assertEqual(self._weekly_off_status(day), "Weekly Off")

    def test_pending_request_moves_on_to_hr_admin_when_line_manager_leaves_and_no_hod(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        record = self.submit_late_permission(date(2026, 12, 23))
        request_id = str(record["_id"])
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        self._set_user("employee", hod_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        moved = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual((moved["approval_stage"], moved["approver_id"]), ("hr_admin", str(self.admin["_id"])))
        self.assertNotIn("routing_problem", moved)
        self.assertTrue(self._notified("admin", request_id))
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer admin")["status"], "approved")

    def test_cancellations_move_on_to_hr_admin_when_the_hod_leaves(self):
        request_id = self._permission_with_cancellation([("reporting_manager", "manager"), ("hod", "hod")])
        day, weekly = self._weekly_off()
        self._decide_weekly_off(weekly["id"], "Bearer manager")
        self._decide_weekly_off(weekly["id"], "Bearer hod")
        weekly_off_selection.cancel_my_weekly_off_selection(weekly["id"], "Bearer employee")
        self._set_user("hod", is_active=False)
        self._reroute("hod")
        permission = self._cancellation("permission_requests", request_id)
        self.assertEqual((permission["approval_stage"], permission["approver_id"]), ("hr_admin", str(self.admin["_id"])))
        weekly_cancel = self._cancellation("attendance_requests", weekly["id"])
        self.assertEqual((weekly_cancel["approval_stage"], weekly_cancel["approver_id"]), ("hr_admin", str(self.admin["_id"])))
        self._decide_permission_cancellation(request_id, "Bearer admin")
        weekly_off_selection.decide_weekly_off_cancellation(
            weekly["id"], weekly_off_selection.WeeklyOffDecisionPayload(action="approve"), "Bearer admin")
        self.assertEqual(db["attendance_requests"].find_one({"_id": ObjectId(weekly["id"])})["status"], "cancelled")

    # ------------------------------------------------- review fixes (regressions)
    def _unassigned_late_permission(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        record = self.submit_late_permission(date(2026, 12, 23))
        leave.approve_permission(str(record["_id"]), leave.LeaveDecisionPayload(), "Bearer manager")
        self._set_user("employee", hod_id=None, hr_admin_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        return str(record["_id"])

    def test_unassigned_permission_is_not_reminded_or_shown_with_the_old_manager(self):
        request_id = self._unassigned_late_permission()
        reminded = [item for item in approval_reminders.collect_pending_items() if item["request_id"] == request_id]
        self.assertEqual(reminded, [])
        status = leave.leave_approval_status("wfh_late_check_in", request_id, "Bearer admin")
        self.assertIsNone(status["current_approver_id"])
        self.assertTrue(status["routing_problem"])

    def test_restart_does_not_undo_a_rerouted_permission_cancellation(self):
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        request_id = self._permission_with_cancellation([("reporting_manager", "manager"), ("hod", "hod")])
        self._set_user("hod", is_active=False)
        self._set_user("employee", hod_id=str(hod2["_id"]))
        self._reroute("hod")
        self.assertEqual(self._cancellation("permission_requests", request_id)["approver_id"], str(hod2["_id"]))
        # The original final approver comes back, then the server restarts.
        self._set_user("hod", is_active=True)
        self._reroute("hod")
        leave._reconcile_permission_cancellation_approvers()
        self.assertEqual(self._cancellation("permission_requests", request_id)["approver_id"], str(hod2["_id"]))

    def test_weekly_off_hr_admin_stage_falls_back_to_any_active_hr_admin(self):
        day, first = self._weekly_off()
        second = weekly_off_selection.create_weekly_off_selections(
            weekly_off_selection.WeeklyOffSelectionPayload(attendance_dates=[day + timedelta(days=1)]), "Bearer employee",
        )["requests"][0]
        self.assertEqual(second["approval_stage"], "hr_admin")
        self._set_user("employee", hr_admin_id=None)
        self._reroute("employee")
        stored = db["attendance_requests"].find_one({"_id": ObjectId(second["id"])})
        self.assertEqual((stored["approval_stage"], stored["approver_id"]), ("hr_admin", str(self.admin["_id"])))
        self.assertNotIn("routing_problem", stored)

    def test_rerouting_a_legacy_late_permission_does_not_renotify_the_same_approver(self):
        chain = leave.resolve_wfh_late_check_in_approval_chain(db["users"].find_one({"_id": self.employee["_id"]}))
        inserted = db["permission_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "request_type": LATE, "permission_date": "2026-12-23",
            "start_time": "09:30", "end_time": "13:34", "reason": "late", "status": "pending",
            "approver_id": str(self.manager["_id"]), "reporting_manager_id": str(self.manager["_id"]),
            "approval_chain": chain, "approval_history": [], "created_at": datetime.now(timezone.utc),
        })  # created before approval_stage was stored
        self._reroute("employee")
        record = db["permission_requests"].find_one({"_id": inserted.inserted_id})
        self.assertEqual((record["approval_stage"], record["approver_id"]), ("reporting_manager", str(self.manager["_id"])))
        self.assertFalse(self._notified("manager", str(inserted.inserted_id)))

    def test_approved_late_permission_cannot_be_cancelled_and_a_new_request_is_not_blocked(self):
        self.users["manager"]["reporting_manager_id"] = str(self.line["_id"])
        self._save_users()
        record = self.submit_late_permission(date(2099, 1, 15))
        request_id = str(record["_id"])
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer line")
        error = self.assert_http(409, leave.request_permission_cancellation, request_id,
                                 leave.CancellationRequestPayload(reason="x"), "Bearer employee")
        self.assertIn("cannot be cancelled", error.detail)
        stored = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual(stored["status"], "approved")
        self.assertNotIn("cancellation", stored)

    def test_late_check_in_form_count_matches_the_permission_page(self):
        self.late_row("2026-12-01", "approved")
        self.late_row("2026-12-05", "rejected")
        now = datetime(2026, 12, 23, 12, 34, tzinfo=ORG_TIMEZONE)
        with patch.object(leave, "company_now", return_value=now):
            self.assertEqual(attendance._late_permission_month_summary(str(self.employee["_id"])),
                             leave.my_late_permission_requests("Bearer employee")["summary"])

    # ------------------------------ Leave and Time Adjustment: same hierarchy
    def _chain(self, days):
        user = db["users"].find_one({"_id": self.employee["_id"]})
        return [(step["stage"], step["approver_id"]) for step in leave.resolve_leave_approval_chain(user, days)]

    def test_leave_chain_falls_back_line_manager_then_hod_then_hr_admin(self):
        rm, line, hod, admin = (str(self.users[key]["_id"]) for key in ("manager", "line", "hod", "admin"))
        # No Line Manager -> HOD.
        self.assertEqual(self._chain(1), [("reporting_manager", rm), ("hod", hod)])
        # No Line Manager and no HOD -> HR Admin (1-day leave).
        self._set_user("employee", hod_id=None)
        self.assertEqual(self._chain(1), [("reporting_manager", rm), ("hr_admin", admin)])
        # Longer leave already ends with HR Admin: the missing HOD is skipped, not duplicated.
        self.assertEqual(self._chain(3), [("reporting_manager", rm), ("hr_admin", admin)])
        # Line Manager assigned, HOD missing on a 2-day leave -> HR Admin takes the HOD step.
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        self.assertEqual(self._chain(2), [("reporting_manager", rm), ("line_manager", line), ("hr_admin", admin)])
        # Nobody after the Reporting Manager: the request is refused at submission.
        self._set_user("manager", reporting_manager_id=None)
        self._set_user("employee", hr_admin_id=None)
        with self.assertRaises(HTTPException):
            self._chain(1)

    def test_time_adjustment_chain_falls_back_to_hr_admin_and_allows_its_final_approval(self):
        self._set_user("employee", hod_id=None)
        approvers = time_adjustments._time_adjustment_approvers(db["users"].find_one({"_id": self.employee["_id"]}))
        self.assertEqual([(item["stage"], item["label"], item["user_id"]) for item in approvers],
                         [("reporting_manager", "Reporting Manager", str(self.manager["_id"])),
                          ("hr_admin", "HR Admin", str(self.admin["_id"]))])
        # HR Admin, as the final step, gets past the final-stage guard (which used
        # to accept only Line Manager / HOD). The request then fails later only
        # because this fixture has no working schedule snapshot.
        db["time_adjustment_requests"].insert_one({
            "request_id": "TA-1", "employee_user_id": str(self.employee["_id"]), "status": "pending",
            "attendance_date": "2026-12-01", "approval_chain": approvers, "approval_stage_index": 1,
            "current_approver_id": str(self.admin["_id"]), "assigned_manager_id": str(self.admin["_id"]),
            "original_schedule": {"check_in": "00:01", "check_out": "00:02"}, "approval_history": [],
        })
        with patch.object(time_adjustments, "_current_user", side_effect=self.current_user):
            with self.assertRaises(HTTPException) as caught:
                time_adjustments.decide("TA-1", time_adjustments.Decision(action="approve"), "Bearer admin")
        self.assertNotIn("must provide the final approval", str(caught.exception.detail))
        self.assertIn("working schedule", str(caught.exception.detail))  # i.e. the next check after the guard

    def test_pending_leave_moves_on_to_hr_admin_not_back_to_reporting_manager(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        user = db["users"].find_one({"_id": self.employee["_id"]})
        chain = leave.resolve_leave_approval_chain(user, 1)
        inserted = db["leave_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "status": "pending", "days": 1.0, "from_date": "2099-01-15",
            "to_date": "2099-01-15", "approval_chain": chain, "approval_stage": "line_manager",
            "approver_id": str(self.line["_id"]), "approval_history": [],
        })
        self._set_user("employee", hod_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        record = db["leave_requests"].find_one({"_id": inserted.inserted_id})
        self.assertEqual((record["approval_stage"], record["approver_id"]), ("hr_admin", str(self.admin["_id"])))

    def test_leave_cancellation_request_replaces_an_inactive_hod_with_hr_admin(self):
        leave_type_id = str(db["leave_types"].insert_one({"code": "CL", "name": "Casual Leave", "is_active": True}).inserted_id)
        chain = [{"stage": "reporting_manager", "approver_id": str(self.manager["_id"])},
                 {"stage": "hod", "approver_id": str(self.hod["_id"])}]
        inserted = db["leave_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "status": "approved", "days": 2.0, "from_date": "2099-01-15",
            "to_date": "2099-01-16", "approval_chain": chain, "approval_stage": "hod", "leave_type_id": leave_type_id,
            "approved_by": str(self.hod["_id"]),
        })
        self._set_user("hod", is_active=False)
        self._set_user("employee", hod_id=None)
        record = db["leave_requests"].find_one({"_id": inserted.inserted_id})
        # Previously refused with "The HOD in the original approval chain is no longer active".
        leave._cancellation_request(leave.leave_requests_collection, record,
                                    db["users"].find_one({"_id": self.manager["_id"]}), "x", datetime.now(timezone.utc))
        cancellation = db["leave_requests"].find_one({"_id": inserted.inserted_id})["cancellation"]
        self.assertEqual([(step["stage"], step["approver_id"]) for step in cancellation["approval_chain"]],
                         [("reporting_manager", str(self.manager["_id"])), ("hr_admin", str(self.admin["_id"]))])

    # ------------------------------------------- Time Adjustment re-routing
    def _ta(self, stage_index=0, request_id="TA-R", status="pending", cancellation=None):
        approvers = time_adjustments._time_adjustment_approvers(db["users"].find_one({"_id": self.employee["_id"]}))
        current = approvers[stage_index]["user_id"]
        doc = {
            "request_id": request_id, "employee_user_id": str(self.employee["_id"]), "employee_name": "Asha",
            "status": status, "attendance_date": "2099-01-15", "approval_chain": approvers,
            "approval_stage_index": stage_index, "current_approver_id": current, "assigned_manager_id": current,
            "original_schedule": {"check_in": "09:30", "check_out": "18:30"}, "approval_history": [],
        }
        if cancellation:
            doc["cancellation_request"] = cancellation
        db["time_adjustment_requests"].insert_one(doc)
        return request_id

    def _ta_doc(self, request_id="TA-R"):
        return db["time_adjustment_requests"].find_one({"request_id": request_id})

    def _ta_decide(self, auth, request_id="TA-R"):
        with patch.object(time_adjustments, "_current_user", side_effect=self.current_user):
            return time_adjustments.decide(request_id, time_adjustments.Decision(action="approve"), auth)

    def test_time_adjustment_moves_on_to_hr_admin_when_line_manager_leaves(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        self._ta(stage_index=1)  # already approved by the Reporting Manager, now with the Line Manager
        self._set_user("employee", hod_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        doc = self._ta_doc()
        self.assertEqual((doc["approval_chain"][doc["approval_stage_index"]]["stage"], doc["current_approver_id"], doc["assigned_manager_id"]),
                         ("hr_admin", str(self.admin["_id"]), str(self.admin["_id"])))
        self.assertEqual(doc["approval_history"], [])  # decisions only; re-routing is logged separately
        self.assertEqual(doc["routing_history"][-1]["action"], "reassigned")
        self.assertTrue(db["leave_notifications"].find_one({"recipient_user_id": str(self.admin["_id"]), "notification_type": "time_adjustment"}))
        self.assert_http(403, self._ta_decide, "Bearer manager")

    def test_time_adjustment_follows_a_new_reporting_manager(self):
        self._ta(stage_index=0)
        self._set_user("employee", reporting_manager_id=str(self.other_manager["_id"]))
        self._reroute("employee")
        doc = self._ta_doc()
        self.assertEqual((doc["approval_stage_index"], doc["current_approver_id"]), (0, str(self.other_manager["_id"])))
        self.assert_http(403, self._ta_decide, "Bearer manager")
        self._ta_decide("Bearer other_manager")  # Reporting Manager step: forwards to the HOD
        self.assertEqual(self._ta_doc()["current_approver_id"], str(self.hod["_id"]))

    def test_unassigned_time_adjustment_waits_then_resumes(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        self._ta(stage_index=1)
        self._set_user("employee", hod_id=None, hr_admin_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        doc = self._ta_doc()
        self.assertIsNone(doc["current_approver_id"])
        self.assertIsNone(doc["assigned_manager_id"])  # the decision used to fall back to it
        self.assertTrue(doc["routing_problem"])
        for auth in ("Bearer manager", "Bearer line", "Bearer admin"):
            self.assert_http(409, self._ta_decide, auth)
        self.assertEqual([item for item in approval_reminders.collect_pending_items() if item["request_id"] == "TA-R"], [])
        self._set_user("employee", hod_id=str(self.hod["_id"]))
        self._reroute("employee")
        resumed = self._ta_doc()
        self.assertEqual((resumed["approval_chain"][resumed["approval_stage_index"]]["stage"], resumed["current_approver_id"]),
                         ("hod", str(self.hod["_id"])))
        self.assertNotIn("routing_problem", resumed)

    def test_time_adjustment_cancellation_replaces_an_inactive_final_approver(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        cancellation = {
            "status": "pending", "approver_id": str(self.line["_id"]), "approver_name": "Line Manager",
            "current_approver_id": str(self.manager["_id"]), "approval_stage_index": 0, "approval_history": [],
            "approval_chain": [{"user_id": str(self.manager["_id"]), "name": "Reporting Manager", "stage": "reporting_manager"},
                               {"user_id": str(self.line["_id"]), "name": "Line Manager", "stage": "line_manager"}],
        }
        self._ta(request_id="TA-C", status="approved", cancellation=cancellation)
        self._set_user("employee", hod_id=None)
        self._set_user("line", is_active=False)
        self._reroute("line")
        result = self._ta_doc("TA-C")["cancellation_request"]
        self.assertEqual(result["current_approver_id"], str(self.manager["_id"]))  # active: keeps the decision
        self.assertEqual([(item["stage"], item["user_id"]) for item in result["approval_chain"]],
                         [("reporting_manager", str(self.manager["_id"])), ("hr_admin", str(self.admin["_id"]))])
        self.assertEqual(result["approver_id"], str(self.admin["_id"]))
        # Without any replacement it waits, and the stored final approver cannot decide meanwhile.
        self._set_user("employee", hr_admin_id=None)
        self._set_user("manager", is_active=False)
        self._reroute("manager")
        stuck = self._ta_doc("TA-C")["cancellation_request"]
        self.assertIsNone(stuck["current_approver_id"])
        self.assertTrue(stuck["routing_problem"])
        with patch.object(time_adjustments, "_current_user", side_effect=self.current_user):
            for auth in ("Bearer admin", "Bearer manager"):
                self.assert_http(409, time_adjustments.decide_cancellation, "TA-C",
                                 time_adjustments.CancellationDecisionIn(action="approve"), auth)

    # --------------------------------------------- review fixes, second round
    def test_pending_leave_forwards_to_the_new_line_manager_not_the_stale_one(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        leave_type_id = str(db["leave_types"].insert_one({"code": "CL", "name": "Casual Leave", "is_active": True}).inserted_id)
        chain = leave.resolve_leave_approval_chain(db["users"].find_one({"_id": self.employee["_id"]}), 1)
        inserted = db["leave_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "status": "pending", "days": 1.0, "from_date": "2099-01-15",
            "to_date": "2099-01-15", "approval_chain": chain, "approval_stage": "reporting_manager",
            "approver_id": str(self.manager["_id"]), "approval_history": [], "leave_type_id": leave_type_id,
            "employee_name": "Asha",
        })
        # The Reporting Manager now reports to someone else: a new Line Manager.
        self._set_user("manager", reporting_manager_id=str(self.other_manager["_id"]))
        self._reroute("manager")
        leave.approve_leave(str(inserted.inserted_id), leave.LeaveDecisionPayload(), "Bearer manager")
        record = db["leave_requests"].find_one({"_id": inserted.inserted_id})
        self.assertEqual((record["approval_stage"], record["approver_id"]), ("line_manager", str(self.other_manager["_id"])))

    def test_time_adjustment_with_reporting_manager_as_only_approver_can_be_approved(self):
        # The HOD is also the Reporting Manager and there is no Line Manager.
        self._set_user("employee", reporting_manager_id=str(self.hod["_id"]))
        self._ta(stage_index=0)
        self.assertEqual(len(self._ta_doc()["approval_chain"]), 1)
        with self.assertRaises(HTTPException) as caught:
            self._ta_decide("Bearer hod")
        # Gets past the final-stage guard; only this fixture's missing schedule stops it.
        self.assertNotIn("must provide the final approval", str(caught.exception.detail))
        self.assertIn("working schedule", str(caught.exception.detail))

    def test_rerouting_a_legacy_time_adjustment_does_not_renotify_the_same_manager(self):
        self._ta(stage_index=0)
        db["time_adjustment_requests"].update_one({"request_id": "TA-R"}, {"$unset": {"current_approver_id": ""}})
        self._reroute("employee")
        doc = self._ta_doc()
        self.assertEqual(doc["current_approver_id"], str(self.manager["_id"]))
        self.assertIsNone(db["leave_notifications"].find_one({
            "recipient_user_id": str(self.manager["_id"]), "notification_type": "time_adjustment"}))

    # ---------------------------------------------- review fixes, third round
    def test_rerouting_keeps_completed_steps_and_the_right_current_stage(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        record = self.submit_late_permission(date(2026, 12, 23))
        request_id = str(record["_id"])
        leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer manager")
        # After approving, the employee moves to a Reporting Manager without a Line Manager.
        self._set_user("employee", reporting_manager_id=str(self.other_manager["_id"]))
        self._reroute("employee")
        stored = db["permission_requests"].find_one({"_id": record["_id"]})
        self.assertEqual([(step["stage"], step["approver_id"]) for step in stored["approval_chain"]],
                         [("reporting_manager", str(self.manager["_id"])), ("hod", str(self.hod["_id"]))])
        status = leave.leave_approval_status("wfh_late_check_in", request_id, "Bearer admin")
        self.assertEqual(status["approval_stage"], "hod")  # used to report "reporting_manager"
        self.assertEqual(status["current_approver_id"], str(self.hod["_id"]))
        self.assertEqual(leave.approve_permission(request_id, leave.LeaveDecisionPayload(), "Bearer hod")["status"], "approved")

    def test_reassigned_time_adjustment_is_not_immediately_overdue(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        self._ta(stage_index=1)
        long_ago = datetime.now(timezone.utc) - timedelta(days=10)
        db["time_adjustment_requests"].update_one({"request_id": "TA-R"}, {"$set": {
            "submitted_at": long_ago,
            "approval_history": [{"approver_id": str(self.manager["_id"]), "stage": "reporting_manager",
                                  "decision": "approved", "decided_at": long_ago}],
        }})
        self._set_user("line", is_active=False)
        self._reroute("line")
        doc = self._ta_doc()
        self.assertEqual(doc["current_approver_id"], str(self.hod["_id"]))
        # Completed Reporting Manager step kept as it was.
        self.assertEqual(doc["approval_chain"][0]["user_id"], str(self.manager["_id"]))
        waited = datetime.now(timezone.utc) - approval_reminders.waiting_since(doc)
        self.assertLess(waited, timedelta(minutes=5))

    # ------------------------ re-routed back to an earlier approver: notify again
    def _bounce_reporting_manager(self, times):
        for index in range(times):
            target = "other_manager" if index % 2 == 0 else "manager"
            self._set_user("employee", reporting_manager_id=str(self.users[target]["_id"]))
            self._reroute("employee")

    def test_weekly_off_rerouted_back_notifies_the_approver_again_without_duplicates(self):
        _, request = self._weekly_off()
        query = {"weekly_off_request_id": request["id"], "recipient_user_id": str(self.manager["_id"])}
        self.assertEqual(db["leave_notifications"].count_documents(query), 1)  # on submission
        self._bounce_reporting_manager(2)   # -> other manager -> back to the manager
        self.assertEqual(db["attendance_requests"].find_one({"_id": ObjectId(request["id"])})["approver_id"], str(self.manager["_id"]))
        self.assertEqual(db["leave_notifications"].count_documents(query), 2)
        # Repeating the same event is still suppressed.
        weekly_off_selection._notify_approver(db["attendance_requests"].find_one({"_id": ObjectId(request["id"])}))
        self.assertEqual(db["leave_notifications"].count_documents(query), 2)

    def test_time_adjustment_rerouted_back_notifies_the_approver_again(self):
        self._ta(stage_index=0)
        self._bounce_reporting_manager(3)   # -> other -> manager -> other
        self.assertEqual(self._ta_doc()["current_approver_id"], str(self.other_manager["_id"]))
        self.assertEqual(db["leave_notifications"].count_documents({
            "recipient_user_id": str(self.other_manager["_id"]), "notification_type": "time_adjustment"}), 2)

    def test_weekly_off_cancellation_rerouted_back_notifies_again(self):
        day, request = self._weekly_off()
        self._decide_weekly_off(request["id"], "Bearer manager")
        self._decide_weekly_off(request["id"], "Bearer hod")
        weekly_off_selection.cancel_my_weekly_off_selection(request["id"], "Bearer employee")
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        query = {"weekly_off_request_id": request["id"], "recipient_user_id": str(hod2["_id"])}
        # HOD leaves -> HOD 2; HOD 2 leaves and HOD returns -> HOD; HOD leaves again -> HOD 2 again.
        for leaving, taking_over in (("hod", "hod2"), ("hod2", "hod"), ("hod", "hod2")):
            self._set_user(taking_over, is_active=True)
            self._set_user("employee", hod_id=str(self.users[taking_over]["_id"]))
            self._set_user(leaving, is_active=False)
            self._reroute(leaving)
            self.assertEqual(self._cancellation("attendance_requests", request["id"])["approver_id"],
                             str(self.users[taking_over]["_id"]))
        self.assertEqual(db["leave_notifications"].count_documents(query), 2)

    # ------------- requesting a cancellation after the approver has already left
    def test_leave_cancellation_can_be_requested_after_the_first_approver_left(self):
        leave_type_id = str(db["leave_types"].insert_one({"code": "CL", "name": "Casual Leave", "is_active": True}).inserted_id)
        chain = [{"stage": "reporting_manager", "approver_id": str(self.manager["_id"]), "approver_name": "Reporting Manager"},
                 {"stage": "hod", "approver_id": str(self.hod["_id"]), "approver_name": "HOD"}]
        inserted = db["leave_requests"].insert_one({
            "user_id": str(self.employee["_id"]), "status": "approved", "days": 2.0, "from_date": "2099-01-15",
            "to_date": "2099-01-16", "approval_chain": chain, "approval_stage": "hod", "leave_type_id": leave_type_id,
            "approved_by": str(self.hod["_id"]), "employee_name": "Asha",
        })
        self._set_user("manager", is_active=False)
        self._set_user("employee", reporting_manager_id=str(self.other_manager["_id"]))
        # Previously refused: "The leave approval chain is no longer available".
        leave.cancel_leave(str(inserted.inserted_id), "Bearer employee", leave.CancellationRequestPayload(reason="x"))
        cancellation = db["leave_requests"].find_one({"_id": inserted.inserted_id})["cancellation"]
        self.assertEqual(cancellation["approver_id"], str(self.other_manager["_id"]))
        notified = {item["recipient_user_id"] for item in db["leave_notifications"].find({"title": "Leave Cancellation Requested"})}
        self.assertEqual(notified, {str(self.other_manager["_id"]), str(self.hod["_id"])})  # not the one who left

    def test_permission_cancellation_can_be_requested_after_the_final_approver_left(self):
        request_id = self._approved_permission([("reporting_manager", "manager"), ("hod", "hod")])
        self._set_user("hod", is_active=False)
        self._set_user("employee", hod_id=None)
        leave.request_permission_cancellation(request_id, leave.CancellationRequestPayload(reason="x"), "Bearer employee")
        cancellation = self._cancellation("permission_requests", request_id)
        self.assertEqual((cancellation["approval_stage"], cancellation["approver_id"]), ("hr_admin", str(self.admin["_id"])))
        self.assertTrue(self._notified("admin", request_id))

    def test_weekly_off_cancellation_can_be_requested_after_the_approver_left(self):
        hod2 = {"_id": ObjectId(), "name": "New HOD", "employee_id": "HOD2", "role": "HR Manager", "is_active": True}
        self.users["hod2"] = hod2
        self._save_users()
        day, request = self._weekly_off()
        self._decide_weekly_off(request["id"], "Bearer manager")
        self._decide_weekly_off(request["id"], "Bearer hod")
        self._set_user("hod", is_active=False)
        self._set_user("employee", hod_id=str(hod2["_id"]))
        weekly_off_selection.cancel_my_weekly_off_selection(request["id"], "Bearer employee")
        cancellation = self._cancellation("attendance_requests", request["id"])
        self.assertEqual((cancellation["approval_stage"], cancellation["approver_id"]), ("hod", str(hod2["_id"])))
        self.assertTrue(self._notified("hod2", request["id"]))

    def _approved_ta(self, chain_keys, decided_by):
        chain = [{"user_id": str(self.users[key]["_id"]), "name": self.users[key]["name"], "stage": stage,
                  "label": stage.replace("_", " ").title()} for stage, key in chain_keys]
        db["time_adjustment_requests"].insert_one({
            "request_id": "TA-X", "employee_user_id": str(self.employee["_id"]), "employee_name": "Asha",
            "status": "approved", "attendance_date": "2099-01-15", "approved_check_in": "09:30",
            "approval_chain": chain, "approval_stage_index": len(chain) - 1, "decided_by": str(self.users[decided_by]["_id"]),
            "approval_history": [],
        })

    def _request_ta_cancellation(self):
        with patch.object(time_adjustments, "_current_user", side_effect=self.current_user):
            return time_adjustments.request_cancellation("TA-X", time_adjustments.CancellationRequestIn(reason="x"), "Bearer employee")

    def _ta_notices(self, key):
        return db["leave_notifications"].count_documents({
            "recipient_user_id": str(self.users[key]["_id"]), "title": "Time Adjustment Cancellation Approval Required"})

    def test_time_adjustment_cancellation_can_be_requested_after_the_final_approver_left(self):
        self._set_user("manager", reporting_manager_id=str(self.line["_id"]))
        self._approved_ta([("reporting_manager", "manager"), ("line_manager", "line")], "line")
        self._set_user("line", is_active=False)
        self._set_user("employee", hod_id=None)
        self._request_ta_cancellation()
        cancellation = self._ta_doc("TA-X")["cancellation_request"]
        self.assertEqual(cancellation["current_approver_id"], str(self.manager["_id"]))
        self.assertEqual(cancellation["approver_id"], str(self.admin["_id"]))
        self.assertEqual([item["user_id"] for item in cancellation["approval_chain"]], [str(self.manager["_id"]), str(self.admin["_id"])])
        self.assertEqual(self._ta_notices("manager"), 1)

    def test_time_adjustment_cancellation_with_a_departed_first_approver_is_not_stuck(self):
        self._approved_ta([("reporting_manager", "manager"), ("hod", "hod")], "hod")
        self._set_user("manager", is_active=False)
        self._set_user("employee", reporting_manager_id=str(self.other_manager["_id"]))
        self._request_ta_cancellation()
        cancellation = self._ta_doc("TA-X")["cancellation_request"]
        # Assigned to the new Reporting Manager (it used to stay with the one who left).
        self.assertEqual(cancellation["current_approver_id"], str(self.other_manager["_id"]))
        self.assertEqual(self._ta_notices("other_manager"), 1)
        self.assertEqual(self._ta_notices("hod"), 0)


if __name__ == "__main__":
    unittest.main()

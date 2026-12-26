"""Integration tests for the WFH GPS incident register, tamper alerts and compliance.

Run against a throwaway MongoDB database, for example:
    MONGODB_DATABASE=hrms_wfh_incidents_test python -m pytest tests/test_wfh_incidents.py
The tests skip unless the database name ends with "_test", and drop it afterwards.
"""

import os
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_wfh_incidents_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from pymongo.errors import PyMongoError  # noqa: E402

from app import attendance, wfh_incidents as wi  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402

DAY = "2027-01-04"
T0 = datetime(2027, 1, 4, 4, 0, tzinfo=timezone.utc)  # 09:30 IST
SESSION = "wfh-session-0001"


class ComplianceMathTests(unittest.TestCase):
    """compute_compliance is pure, so no database is needed."""

    def _points(self, *pairs):
        return [{"session_id": SESSION, "captured_at": T0 + timedelta(seconds=s), "status": st} for s, st in pairs]

    def test_readings_cover_up_to_stale_window_and_rest_is_no_gps(self):
        # A reading covers at most WFH_GPS_STALE_AFTER_SECONDS (5 minutes).
        session = [{"session_id": SESSION, "check_in_at": T0, "check_out_at": T0 + timedelta(seconds=1200)}]
        # 0-60 no reading yet; 60-180 inside; 180-560: next reading 380 s
        # later, so 300 s inside + 80 s no GPS; 560-1200 outside: 300 s
        # covered, then 340 s no GPS.
        points = self._points((60, "within_radius"), (180, "within_radius"), (560, "outside"))
        score = wi.compute_compliance(session, points, now=T0 + timedelta(hours=1), is_today=False)
        self.assertEqual(wi.WFH_GPS_STALE_AFTER_SECONDS, 300)
        self.assertEqual(score["session_seconds"], 1200)
        self.assertEqual(score["inside_seconds"], 120 + 300)
        self.assertEqual(score["outside_seconds"], 300)
        self.assertEqual(score["no_gps_seconds"], 60 + 80 + 340)
        self.assertAlmostEqual(score["inside_pct"] + score["outside_pct"] + score["no_gps_pct"], 100.0, delta=0.2)

    def test_open_session_today_runs_to_now_and_ignores_other_sessions(self):
        session = [{"session_id": SESSION, "check_in_at": T0}]
        points = self._points((0, "within_radius")) + [
            {"session_id": "other", "captured_at": T0, "status": "outside"}]
        score = wi.compute_compliance(session, points, now=T0 + timedelta(seconds=100), is_today=True)
        self.assertEqual(score["inside_seconds"], 100)
        self.assertEqual(score["outside_seconds"], 0)

    def test_no_session_time_gives_none(self):
        self.assertIsNone(wi.compute_compliance([], [], now=T0, is_today=True))
        open_past = [{"session_id": SESSION, "check_in_at": T0}]
        self.assertIsNone(wi.compute_compliance(open_past, [], now=T0, is_today=False))


class _IncidentFixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except PyMongoError as exc:
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        attendance.ensure_wfh_tracking_indexes()

    @classmethod
    def tearDownClass(cls):
        client.drop_database(db.name)

    def _user(self, name, role, **extra):
        user_id = ObjectId()
        db["users"].insert_one({"_id": user_id, "name": name, "role": role, "is_active": True, **extra})
        return str(user_id)

    def setUp(self):
        for name in ["users", "employee_details", "notifications", "notification_recipients",
                     "notification_sequences", "attendance", "wfh_location_violations",
                     "wfh_gps_tracking_sessions", "wfh_gps_tracking_points"]:
            db[name].delete_many({})
        self.hr = self._user("Hema HR", "HR Admin")
        self.manager = self._user("Mani Manager", "Reporting Manager")
        self.other_manager = self._user("Olga Other", "Reporting Manager")
        self.employee = self._user("Eswar Employee", "Employee", gps_track_enabled=True)
        self.outsider = self._user("Ravi Outsider", "Employee", gps_track_enabled=True)
        db["wfh_gps_tracking_settings"].update_one(
            {"_id": "organization"}, {"$set": {"gps_track_enabled": True}}, upsert=True)
        db["employee_details"].insert_many([
            {"user_id": self.employee, "employee_id": "E100", "department": "Sales",
             "reporting_manager_id": self.manager, "hr_admin_id": self.hr},
            {"user_id": self.outsider, "employee_id": "E200", "reporting_manager_id": self.other_manager},
        ])
        db["wfh_gps_tracking_sessions"].insert_one({
            "user_id": self.employee, "attendance_date": DAY, "session_id": SESSION,
            "session_number": 1, "tracking_status": "within_radius",
        })
        today = patch.object(wi, "company_today", return_value=date(2027, 1, 4))
        today.start()
        self.addCleanup(today.stop)

    def _as(self, user_id):
        actor = db["users"].find_one({"_id": ObjectId(user_id)})
        return patch.object(wi, "_current_user", return_value=actor)

    def _notified(self, prefix):
        return [n for n in db["notifications"].find({"event_key": {"$regex": f"^{prefix}"}})]

    def _tamper(self, incident_type, at=T0, user=None, session=SESSION):
        return wi.record_tamper_incident(
            user_id=user or self.employee, attendance_date=DAY, session_id=session,
            incident_type=incident_type, occurred_at=at,
        )

    def _closed_incident(self, user=None):
        incident = self._tamper(wi.LOCATION_DISABLED, user=user)
        wi.resolve_tamper_incidents(user or self.employee, SESSION, (wi.LOCATION_DISABLED,), T0 + timedelta(minutes=4))
        return incident["incident_id"]


class IncidentRegisterTests(_IncidentFixtures):
    # --- tamper incidents -------------------------------------------------

    def test_location_off_alerts_employee_then_escalates_and_dedupes(self):
        created = self._tamper(wi.LOCATION_DISABLED)
        self.assertIsNotNone(created)
        self.assertIsNone(self._tamper(wi.LOCATION_DISABLED, at=T0 + timedelta(seconds=5)))
        stored = db["wfh_location_violations"].find_one({"incident_id": created["incident_id"]})
        self.assertEqual(stored["occurrence_count"], 2)
        self.assertEqual(stored["notified_stages"], [0])
        sent = wi.process_tamper_escalations(T0 + timedelta(seconds=61))
        self.assertEqual(sent, 1)  # reporting manager; HR Admin is due a minute later
        sent = wi.process_tamper_escalations(T0 + timedelta(seconds=121))
        self.assertEqual(sent, 1)
        stored = db["wfh_location_violations"].find_one({"incident_id": created["incident_id"]})
        self.assertEqual(sorted(stored["notified_stages"]), [0, 1, 4])
        self.assertTrue(wi.has_active_location_off_incident(self.employee, SESSION))

        self.assertEqual(wi.resolve_tamper_incidents(self.employee, SESSION, (wi.LOCATION_DISABLED,), T0 + timedelta(minutes=3)), 1)
        self.assertFalse(wi.has_active_location_off_incident(self.employee, SESSION))
        self.assertEqual(len(self._notified(f"wfh-tamper:{created['incident_id']}:restored")), 3)

    def test_no_tamper_alert_when_gps_track_is_off(self):
        db["users"].update_one({"_id": ObjectId(self.employee)}, {"$set": {"gps_track_enabled": False}})
        self.assertIsNone(self._tamper(wi.LOCATION_DISABLED))
        self.assertEqual(self._notified("wfh-"), [])
        db["users"].update_one({"_id": ObjectId(self.employee)}, {"$set": {"gps_track_enabled": True}})
        self.assertIsNotNone(self._tamper(wi.LOCATION_DISABLED))
        # Switched off while the incident is open: the escalation stops.
        db["users"].update_one({"_id": ObjectId(self.employee)}, {"$set": {"gps_track_enabled": False}})
        self.assertEqual(wi.process_tamper_escalations(T0 + timedelta(hours=1)), 0)

    def test_mock_location_alerts_whole_chain_at_once_without_restore_message(self):
        created = self._tamper(wi.MOCK_LOCATION)
        stored = db["wfh_location_violations"].find_one({"incident_id": created["incident_id"]})
        self.assertEqual(sorted(stored["notified_stages"]), [0, 1, 4])
        wi.resolve_tamper_incidents(self.employee, SESSION, (wi.MOCK_LOCATION,), T0 + timedelta(minutes=1))
        self.assertEqual(self._notified(f"wfh-tamper:{created['incident_id']}:restored"), [])

    def test_tamper_and_geofence_incidents_can_be_open_together(self):
        self._tamper(wi.MOCK_LOCATION)
        db["wfh_location_violations"].insert_one({
            "incident_id": "geo-1", "incident_type": "geofence", "user_id": self.employee,
            "session_id": SESSION, "attendance_date": DAY, "status": "active", "started_at": T0,
        })
        self.assertEqual(db["wfh_location_violations"].count_documents({"status": "active"}), 2)

    def test_device_event_endpoint_opens_and_closes_incident(self):
        db["attendance"].insert_one({
            "user_id": self.employee, "attendance_date": DAY, "attendance_source": "WFH_FACE_GPS",
            "wfh_sessions": [{"session_id": SESSION, "check_in_at": T0, "check_out_at": None}],
        })
        employee = db["users"].find_one({"_id": ObjectId(self.employee)})
        payload = dict(session_id=SESSION, device_id="d" * 16, device_token="t" * 32)
        with patch.object(wi, "_require_wfh_employee", return_value=employee), \
             patch.object(wi, "_assert_wfh_email_scope"), \
             patch.object(wi, "_validate_tracking_device") as validate:
            opened = wi.report_wfh_device_event(wi.DeviceEventPayload(event="permission_revoked", **payload), "Bearer x")
            closed = wi.report_wfh_device_event(wi.DeviceEventPayload(event="permission_granted", **payload), "Bearer x")
        self.assertTrue(validate.called)
        self.assertTrue(opened["new_incident"])
        self.assertEqual(closed["resolved"], 1)

    def test_device_event_ignored_after_checkout(self):
        db["attendance"].insert_one({
            "user_id": self.employee, "attendance_date": DAY, "attendance_source": "WFH_FACE_GPS",
            "wfh_sessions": [{"session_id": SESSION, "check_in_at": T0, "check_out_at": T0 + timedelta(hours=1)}],
        })
        employee = db["users"].find_one({"_id": ObjectId(self.employee)})
        with patch.object(wi, "_require_wfh_employee", return_value=employee), \
             patch.object(wi, "_assert_wfh_email_scope"), patch.object(wi, "_validate_tracking_device"):
            result = wi.report_wfh_device_event(wi.DeviceEventPayload(
                event="location_disabled", session_id=SESSION, device_id="d" * 16, device_token="t" * 32), "Bearer x")
        self.assertFalse(result["recorded"])
        self.assertEqual(db["wfh_location_violations"].count_documents({}), 0)

    # --- register: scope, comments, review --------------------------------

    def test_register_is_scoped_to_the_viewers_team(self):
        self._closed_incident()
        self._closed_incident(user=self.outsider)
        with self._as(self.hr):
            result = wi.list_wfh_incidents(date_from=DAY, date_to=DAY, incident_type=None, review_status=None,
                                           employee_id=None, page=1, page_size=25, authorization="Bearer x")
        self.assertEqual(result["total"], 2)
        self.assertTrue(result["can_review"])
        with self._as(self.manager):
            result = wi.list_wfh_incidents(date_from=DAY, date_to=DAY, incident_type=None, review_status=None,
                                           employee_id=None, page=1, page_size=25, authorization="Bearer x")
        self.assertEqual([item["employee_id"] for item in result["items"]], ["E100"])
        self.assertFalse(result["can_review"])
        self.assertEqual(result["items"][0]["duration_seconds"], 240)
        self.assertEqual(result["items"][0]["review_status"], "pending")
        with self._as(self.employee), self.assertRaises(HTTPException) as error:
            wi.list_wfh_incidents(date_from=DAY, date_to=DAY, incident_type=None, review_status=None,
                                  employee_id=None, page=1, page_size=25, authorization="Bearer x")
        self.assertEqual(error.exception.status_code, 403)

    def test_other_team_incident_looks_missing(self):
        outsider_incident = self._closed_incident(user=self.outsider)
        with self._as(self.manager), self.assertRaises(HTTPException) as error:
            wi.get_wfh_incident(outsider_incident, "Bearer x")
        self.assertEqual(error.exception.status_code, 404)

    def test_manager_comments_but_only_hr_admin_reviews(self):
        incident_id = self._closed_incident()
        with self._as(self.manager):
            detail = wi.add_wfh_incident_comment(incident_id, wi.IncidentComment(text="  Power cut at home  "), "Bearer x")
            self.assertEqual(detail["comments"][0]["text"], "Power cut at home")
            self.assertFalse(detail["can_review"])
            with self.assertRaises(HTTPException) as error:
                wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="justified", note="ok fine"), "Bearer x")
            self.assertEqual(error.exception.status_code, 403)
        with self._as(self.hr):
            detail = wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="unjustified", note="No reason given"), "Bearer x")
            self.assertEqual(detail["review_status"], "unjustified")
            detail = wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="justified", note="Proof of power cut"), "Bearer x")
            self.assertEqual(detail["review_status"], "justified")
            self.assertEqual([r["decision"] for r in detail["review_history"]], ["unjustified", "justified"])
            pending = wi.list_wfh_incidents(date_from=DAY, date_to=DAY, incident_type=None, review_status="pending",
                                            employee_id=None, page=1, page_size=25, authorization="Bearer x")
            self.assertEqual(pending["total"], 0)
            self.assertEqual(pending["counts"]["justified"], 1)

    def test_active_incident_cannot_be_reviewed_and_note_is_required(self):
        incident = self._tamper(wi.LOCATION_DISABLED)
        with self._as(self.hr), self.assertRaises(HTTPException) as error:
            wi.review_wfh_incident(incident["incident_id"], wi.IncidentReview(decision="justified", note="early"), "Bearer x")
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(ValidationError):
            wi.IncidentReview(decision="justified", note="  ")

    def test_old_incidents_without_type_count_as_geofence(self):
        db["wfh_location_violations"].insert_one({
            "incident_id": "legacy", "user_id": self.employee, "session_id": SESSION,
            "attendance_date": DAY, "status": "recovered", "started_at": T0, "recovered_at": T0 + timedelta(minutes=5),
        })
        with self._as(self.hr):
            result = wi.list_wfh_incidents(date_from=DAY, date_to=DAY, incident_type="geofence", review_status=None,
                                           employee_id=None, page=1, page_size=25, authorization="Bearer x")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["incident_label"], "Outside approved location")
        self.assertEqual(result["items"][0]["closed_reason"], "returned")

    # --- employee's own view -------------------------------------------------

    def test_employee_sees_only_own_incidents_without_internal_comments(self):
        incident_id = self._closed_incident()
        self._closed_incident(user=self.outsider)
        with self._as(self.manager):
            wi.add_wfh_incident_comment(incident_id, wi.IncidentComment(text="Internal manager note"), "Bearer x")
        with self._as(self.employee):
            mine = wi.list_my_wfh_incidents(date_from=None, date_to=None, page=1, page_size=20, authorization="Bearer x")
        self.assertEqual(mine["total"], 1)
        item = mine["items"][0]
        self.assertEqual(item["incident_id"], incident_id)
        self.assertEqual(item["explanations"], [])
        self.assertTrue(item["can_explain"])
        self.assertNotIn("comments", item)
        self.assertNotIn("comment_count", item)
        self.assertNotIn("alerted", item)

    def test_employee_explains_until_hr_decides_and_hr_sees_it(self):
        incident_id = self._closed_incident()
        with self._as(self.employee):
            item = wi.add_my_wfh_incident_explanation(incident_id, wi.IncidentComment(text="Power cut, went to a neighbour"), "Bearer x")
        self.assertEqual(item["explanations"][0]["text"], "Power cut, went to a neighbour")
        with self._as(self.hr):
            detail = wi.get_wfh_incident(incident_id, "Bearer x")
            self.assertTrue(detail["comments"][0]["is_employee_explanation"])
            self.assertEqual(detail["comments"][0]["author_role"], "Employee explanation")
            wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="justified", note="Accepted"), "Bearer x")
        with self._as(self.employee):
            mine = wi.list_my_wfh_incidents(date_from=None, date_to=None, page=1, page_size=20, authorization="Bearer x")
            self.assertEqual(mine["items"][0]["review"]["note"], "Accepted")
            self.assertFalse(mine["items"][0]["can_explain"])
            with self.assertRaises(HTTPException) as error:
                wi.add_my_wfh_incident_explanation(incident_id, wi.IncidentComment(text="More"), "Bearer x")
            self.assertEqual(error.exception.status_code, 409)

    def test_employee_is_notified_of_each_hr_decision(self):
        incident_id = self._closed_incident()
        with self._as(self.hr):
            wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="unjustified", note="No reason given"), "Bearer x")
            wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="justified", note="Proof received"), "Bearer x")
        sent = list(db["notifications"].find({"event_key": {"$regex": f"^wfh-incident-review:{incident_id}:"}}).sort("event_key", 1))
        self.assertEqual([n["event_key"].rsplit(":", 1)[1] for n in sent], ["1", "2"])
        self.assertTrue(all(n["recipient_user_ids"] == [self.employee] for n in sent))
        self.assertEqual(sent[0]["title"], "WFH incident decision recorded: Unjustified")
        self.assertEqual(sent[1]["title"], "WFH incident decision changed: Justified")
        self.assertIn("Proof received", sent[1]["message"])
        self.assertEqual(sent[1]["action_url"], "/attendance/wfh-attendance")

    def test_review_is_saved_even_if_notification_fails(self):
        incident_id = self._closed_incident()
        with self._as(self.hr), patch("app.notifications.create_system_notification", side_effect=RuntimeError("down")):
            detail = wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="justified", note="Accepted"), "Bearer x")
        self.assertEqual(detail["review_status"], "justified")

    def test_employee_cannot_explain_someone_elses_incident(self):
        outsider_incident = self._closed_incident(user=self.outsider)
        with self._as(self.employee), self.assertRaises(HTTPException) as error:
            wi.add_my_wfh_incident_explanation(outsider_incident, wi.IncidentComment(text="Not mine"), "Bearer x")
        self.assertEqual(error.exception.status_code, 404)

    # --- compliance endpoint ------------------------------------------------

    def test_compliance_endpoint_returns_daily_split_for_team_member(self):
        db["attendance"].insert_one({
            "user_id": self.employee, "attendance_date": DAY, "attendance_source": "WFH_FACE_GPS",
            "wfh_sessions": [{"session_id": SESSION, "check_in_at": T0, "check_out_at": T0 + timedelta(seconds=240)}],
        })
        db["wfh_gps_tracking_points"].insert_many([
            {"user_id": self.employee, "attendance_date": DAY, "session_id": SESSION,
             "captured_at": T0, "status": "within_radius"},
            {"user_id": self.employee, "attendance_date": DAY, "session_id": SESSION,
             "captured_at": T0 + timedelta(seconds=120), "status": "outside"},
        ])
        with self._as(self.manager):
            result = wi.get_wfh_compliance(self.employee, date_from="2027-01-01", date_to=DAY, authorization="Bearer x")
            self.assertEqual(len(result["items"]), 1)
            self.assertEqual(result["summary"]["inside_pct"], 50.0)
            self.assertEqual(result["summary"]["outside_pct"], 50.0)
            with self.assertRaises(HTTPException) as error:
                wi.get_wfh_compliance(self.outsider, date_from=None, date_to=None, authorization="Bearer x")
            self.assertEqual(error.exception.status_code, 403)


class GpsReportExportTests(_IncidentFixtures):
    """Download the real workbook through the API and read it back."""

    def setUp(self):
        super().setUp()
        from app import wfh_reports
        self.reports = wfh_reports
        today = patch.object(wfh_reports, "company_today", return_value=date(2027, 1, 4))
        today.start()
        self.addCleanup(today.stop)
        db["attendance"].insert_one({
            "user_id": self.employee, "attendance_date": DAY, "attendance_source": "WFH_FACE_GPS",
            "wfh_sessions": [{"session_id": SESSION, "check_in_at": T0, "check_out_at": T0 + timedelta(seconds=240)}],
        })
        db["wfh_gps_tracking_points"].insert_many([
            {"user_id": self.employee, "attendance_date": DAY, "session_id": SESSION, "captured_at": T0, "status": "within_radius"},
            {"user_id": self.employee, "attendance_date": DAY, "session_id": SESSION,
             "captured_at": T0 + timedelta(seconds=120), "status": "outside"},
        ])

    def _download(self, as_user, **params):
        from fastapi.testclient import TestClient
        from openpyxl import load_workbook
        from io import BytesIO
        from app.main import app
        actor = db["users"].find_one({"_id": ObjectId(as_user)})
        with patch.object(self.reports, "_current_user", return_value=actor):
            response = TestClient(app).get("/api/attendance/wfh/reports/export.xlsx",
                                           params={"date_from": DAY, "date_to": DAY, **params})
        if response.status_code != 200:
            return response, None
        return response, load_workbook(BytesIO(response.content))

    def test_hr_export_has_three_sheets_with_incidents_and_compliance(self):
        incident_id = self._closed_incident()
        self._closed_incident(user=self.outsider)
        with self._as(self.hr):
            wi.review_wfh_incident(incident_id, wi.IncidentReview(decision="justified", note="Power cut"), "Bearer x")
        response, book = self._download(self.hr)
        self.assertEqual(response.status_code, 200)
        self.assertIn("WFH_GPS_Report_2027-01-04_to_2027-01-04.xlsx", response.headers["content-disposition"])
        self.assertEqual(book.sheetnames, ["Summary", "Incidents", "Daily compliance"])
        incidents = list(book["Incidents"].iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(incidents), 2)
        mine = next(row for row in incidents if row[1] == "E100")
        self.assertEqual(mine[3], "Location switched off")
        self.assertEqual(mine[8], 4.0)  # minutes
        self.assertEqual(mine[13], "Justified")
        self.assertEqual(mine[14], "Power cut")
        daily = list(book["Daily compliance"].iter_rows(min_row=2, values_only=True))
        self.assertEqual(daily, [("Eswar Employee", "E100", "Sales", DAY, 4.0, 2.0, 2.0, 0.0, 50.0, 50.0, 0.0)])
        summary = {row[1]: row for row in book["Summary"].iter_rows(min_row=8, values_only=True)}
        self.assertEqual(summary["E100"][3], 1)  # tracked days
        self.assertEqual(summary["E100"][5], 50.0)  # inside %
        self.assertEqual(summary["E200"][3], 0)

    def test_untracked_days_are_left_out_of_report_and_compliance(self):
        db["wfh_gps_tracking_points"].delete_many({})
        db["wfh_gps_tracking_sessions"].delete_many({})
        track = db["wfh_gps_tracking_sessions"]
        key = {"user_id": self.employee, "attendance_date": DAY, "session_id": SESSION}
        track.insert_one({**key, "tracking_status": "gps_unavailable"})

        def rows():
            daily = self.reports._daily_compliance([self.employee], DAY, DAY)
            with self._as(self.hr):
                items = wi.get_wfh_compliance(self.employee, date_from=DAY, date_to=DAY, authorization="Bearer x")["items"]
            self.assertEqual(len(daily), len(items))
            return len(daily)

        self.assertEqual(rows(), 1)  # tracked now: a real outage stays visible
        db["users"].update_one({"_id": ObjectId(self.employee)}, {"$set": {"gps_track_enabled": False}})
        self.assertEqual(rows(), 0)  # never tracked: old check-in record only
        track.update_one(key, {"$set": {"device_id": "phone-1"}})
        self.assertEqual(rows(), 1)  # tracked then, switched off since
        track.update_one(key, {"$unset": {"device_id": ""}, "$set": {"gps_track_enabled": True}})
        self.assertEqual(rows(), 1)

    def test_manager_export_is_limited_to_team_and_coordinates_are_not_exported(self):
        self._closed_incident()
        self._closed_incident(user=self.outsider)
        _, book = self._download(self.manager)
        incidents = list(book["Incidents"].iter_rows(min_row=2, values_only=True))
        self.assertEqual([row[1] for row in incidents], ["E100"])
        headers = [cell.value for cell in book["Incidents"][1]]
        self.assertFalse(any("atitude" in str(h) or "ongitude" in str(h) for h in headers))

    def test_export_rejects_long_ranges_and_employees(self):
        response, _ = self._download(self.hr, date_from="2026-12-01", date_to=DAY)
        self.assertEqual(response.status_code, 422)
        response, _ = self._download(self.employee)
        self.assertEqual(response.status_code, 403)


class MockIngestStateTests(unittest.TestCase):
    """_record_device_state with collections patched out."""

    def test_latest_battery_saved_and_mock_sample_opens_incident(self):
        from app import mobile_tracking as mt
        samples = [
            SimpleNamespace(timestamp=T0, battery=40.0, is_moving=False, is_mock=True, lat=1.0, lng=2.0),
            SimpleNamespace(timestamp=T0 + timedelta(seconds=15), battery=None, is_moving=True, is_mock=False, lat=1.0, lng=2.0),
        ]
        with patch.object(mt.wfh_tracking, "update_one") as update, \
             patch.object(wi, "record_tamper_incident") as record, \
             patch.object(wi, "resolve_tamper_incidents") as resolve:
            mt._record_device_state("emp", SESSION, DAY, {"_id": 1}, samples)
        snapshot = update.call_args.args[1]["$set"]
        self.assertEqual(snapshot["last_battery_pct"], 40.0)
        self.assertTrue(snapshot["last_is_moving"])
        self.assertEqual(record.call_args.kwargs["incident_type"], wi.MOCK_LOCATION)
        self.assertTrue(resolve.called)

    def test_older_batch_does_not_overwrite_newer_state(self):
        from app import mobile_tracking as mt
        samples = [SimpleNamespace(timestamp=T0, battery=90.0, is_moving=False, is_mock=False, lat=1.0, lng=2.0)]
        with patch.object(mt.wfh_tracking, "update_one") as update, \
             patch.object(wi, "resolve_tamper_incidents"):
            mt._record_device_state("emp", SESSION, DAY, {"_id": 1, "last_device_sample_at": T0 + timedelta(minutes=1)}, samples)
        self.assertFalse(update.called)


if __name__ == "__main__":
    unittest.main()

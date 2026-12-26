"""GPS Unavailable alerts go only to employees with GPS Track switched on.

Run against a throwaway MongoDB database, for example:
    MONGODB_DATABASE=hrms_gps_alert_test python -m pytest tests/test_wfh_gps_alert_eligibility.py
The tests skip unless the database name ends with "_test", and drop it afterwards.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MONGODB_DATABASE", "hrms_gps_alert_test")

from bson import ObjectId  # noqa: E402
from pymongo.errors import PyMongoError  # noqa: E402

from app import attendance  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402

COLLECTIONS = [
    "users", "employee_details", "notifications", "notification_recipients", "notification_sequences",
    "attendance", "wfh_location_violations", "wfh_gps_tracking_sessions", "wfh_gps_tracking_settings",
]


class GpsAlertEligibilityTests(unittest.TestCase):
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

    def setUp(self):
        for name in COLLECTIONS:
            db[name].delete_many({})
        self.today = attendance.company_today().isoformat()
        self._organization_switch(True)
        self.tracked = self._employee("Tracked", True)
        self.untracked = self._employee("Untracked", False)

    def _organization_switch(self, enabled):
        db["wfh_gps_tracking_settings"].update_one(
            {"_id": "organization"}, {"$set": {"gps_track_enabled": enabled}}, upsert=True)

    def _set_track(self, user_id, enabled):
        db["users"].update_one({"_id": ObjectId(user_id)}, {"$set": {"gps_track_enabled": enabled}})

    def _employee(self, name, gps_track):
        manager = db["users"].insert_one({"name": f"{name} manager", "role": "Employee", "is_active": True}).inserted_id
        user_id = str(db["users"].insert_one({
            "name": name, "role": "Employee", "is_active": True, "is_wfh_enabled": True,
            "gps_track_enabled": gps_track, "reporting_manager_id": str(manager),
        }).inserted_id)
        db["attendance"].insert_one({
            "user_id": user_id, "attendance_date": self.today, "attendance_source": "WFH_FACE_GPS",
            "wfh_sessions": [{"session_id": f"session-{name}", "check_out_at": None,
                              "check_in_at": datetime.now(timezone.utc) - timedelta(hours=2)}],
        })
        return user_id

    def _outage(self, user_id, name, minutes=60):
        """A tracking session that has been silent for `minutes`."""
        db["wfh_gps_tracking_sessions"].insert_one({
            "user_id": user_id, "attendance_date": self.today, "session_id": f"session-{name}",
            "session_number": 1, "tracking_status": "gps_unavailable", "gps_outage_cycle": 1,
            "gps_unavailable_since": datetime.now(timezone.utc) - timedelta(minutes=minutes),
            "gps_unavailable_notified_stages": [],
        })

    def _alerts(self, name):
        return db["notifications"].count_documents(
            {"event_key": {"$regex": f"^wfh-gps-unavailable:session-{name}:"}})

    def test_only_the_tracked_employee_and_their_manager_are_alerted(self):
        self._outage(self.tracked, "Tracked")
        self._outage(self.untracked, "Untracked")  # left over from before the fix
        attendance.process_wfh_location_escalations()
        self.assertEqual(self._alerts("Tracked"), 2)
        self.assertEqual(self._alerts("Untracked"), 0)

    def test_organization_switch_off_silences_everyone(self):
        self._organization_switch(False)
        self._outage(self.tracked, "Tracked")
        attendance.process_wfh_location_escalations()
        self.assertEqual(db["notifications"].count_documents({}), 0)

    def test_sweep_opens_a_tracking_session_only_for_tracked_employees(self):
        attendance.process_wfh_location_escalations()
        self.assertEqual(db["wfh_gps_tracking_sessions"].distinct("user_id"), [self.tracked])

    def test_switching_on_mid_session_starts_the_outage_clock_then(self):
        self._outage(self.untracked, "Untracked")
        attendance.process_wfh_location_escalations()
        self._set_track(self.untracked, True)
        attendance.process_wfh_location_escalations()
        # The employee hears about it; the manager is not alerted for the
        # hour in which tracking was off.
        self.assertEqual(self._alerts("Untracked"), 1)

    def test_geofence_alert_stops_when_gps_track_is_off(self):
        for user_id, name in ((self.tracked, "Tracked"), (self.untracked, "Untracked")):
            db["wfh_gps_tracking_sessions"].insert_one({
                "user_id": user_id, "attendance_date": self.today, "session_id": f"session-{name}",
                "tracking_status": "outside", "last_update_at": datetime.now(timezone.utc),
            })
            db["wfh_location_violations"].insert_one({
                "incident_id": name, "user_id": user_id, "attendance_date": self.today,
                "session_id": f"session-{name}", "session_number": 1, "status": "active",
                "started_at": datetime.now(timezone.utc) - timedelta(hours=1), "notified_stages": [],
            })
        attendance.process_wfh_location_escalations()
        incidents = {row["incident_id"]: row for row in db["wfh_location_violations"].find({})}
        self.assertTrue(incidents["Tracked"]["notified_stages"])
        self.assertEqual(incidents["Untracked"]["notified_stages"], [])

    def test_outage_alerts_work_again_after_switching_off_and_on(self):
        self._outage(self.tracked, "Tracked")
        attendance.process_wfh_location_escalations()
        self.assertEqual(self._alerts("Tracked"), 2)
        self._set_track(self.tracked, False)
        attendance.process_wfh_location_escalations()
        self._set_track(self.tracked, True)
        attendance.process_wfh_location_escalations()
        # A new outage: the employee is told again, the manager not yet.
        self.assertEqual(self._alerts("Tracked"), 3)

    def test_open_incidents_end_when_gps_track_is_switched_off(self):
        started = datetime.now(timezone.utc) - timedelta(hours=1)
        db["wfh_location_violations"].insert_many([
            {"incident_id": kind, "incident_type": kind, "user_id": self.untracked, "attendance_date": self.today,
             "session_id": "session-Untracked", "session_number": 1, "status": "active",
             "started_at": started, "notified_stages": []}
            for kind in ("geofence", "location_disabled")
        ])
        attendance.process_wfh_location_escalations()
        self._set_track(self.untracked, True)
        attendance.process_wfh_location_escalations()
        # Switching on later must not alert the chain about the old incidents.
        self.assertEqual(db["notifications"].count_documents({"event_key": {"$not": {"$regex": "gps-unavailable"}}}), 0)
        self.assertEqual(db["wfh_location_violations"].count_documents({"status": "active"}), 0)

    def test_wake_push_only_for_tracked_employees(self):
        from unittest.mock import patch
        from app import wfh_wake_push
        for user_id, name in ((self.tracked, "Tracked"), (self.untracked, "Untracked")):
            self._outage(user_id, name)
            db["wfh_gps_tracking_sessions"].update_one({"user_id": user_id}, {"$set": {
                "push_token": f"token-{name}", "started_at": datetime.now(timezone.utc) - timedelta(hours=1)}})
        with patch.object(wfh_wake_push, "push_configured", return_value=True), \
             patch.object(wfh_wake_push, "send_wake_push", return_value="sent") as send:
            wfh_wake_push.process_wfh_wake_pushes()
        self.assertEqual([call.args[0] for call in send.call_args_list], ["token-Tracked"])

    def test_check_in_opens_a_tracking_session_only_when_tracked(self):
        from unittest.mock import patch
        payload = attendance.WfhLocationPayload(
            latitude=0, longitude=0, accuracy_m=15, location_timestamp=datetime.now().timestamp() * 1000)
        request = attendance.Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1), "method": "POST", "path": "/"})
        db["attendance"].delete_many({})
        for user_id in (self.tracked, self.untracked):
            user = db["users"].find_one({"_id": ObjectId(user_id)})
            with patch.object(attendance, "_wfh_effective_schedule", return_value={}), \
                 patch.object(attendance, "assert_on_or_after_joining"), \
                 patch.object(attendance, "_assert_wfh_action_allowed"), \
                 patch.object(attendance, "_wfh_check_in_deadlines", return_value=(
                     attendance.company_now() - timedelta(hours=3), attendance.company_now() + timedelta(hours=3),
                     attendance.company_now() + timedelta(hours=4))):
                attendance._apply_wfh_check_in(
                    user, payload, request, attendance.company_now(), (5.0, 100, "Home", 0.0, 0.0, "home"))
        self.assertEqual(db["attendance"].count_documents({}), 2)
        self.assertEqual(db["wfh_gps_tracking_sessions"].distinct("user_id"), [self.tracked])



if __name__ == "__main__":
    unittest.main()

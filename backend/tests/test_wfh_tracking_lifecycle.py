import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException

from app import attendance, core_routes


class WfhTrackingLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.user = {"_id": "employee-user-id", "role": "Employee"}
        self.session_id = "wfh-session-123456"
        self.authorization = "Bearer valid-session"

    def test_gps_stale_window_exceeds_native_sixty_second_reporting_cadence(self):
        self.assertGreater(attendance.WFH_GPS_STALE_AFTER_SECONDS, 60)
        # Five minutes: screen-off (Doze) upload delays must not look like outages.
        self.assertEqual(attendance.WFH_GPS_STALE_AFTER_SECONDS, 300)

    def test_start_requires_an_active_owned_wfh_session(self):
        active_attendance = {
            "wfh_sessions": [{
                "session_id": self.session_id,
                "check_in_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "approved_home_latitude": 12.3,
                "approved_home_longitude": 45.6,
                "approved_radius_meters": 250,
            }]
        }
        tracking = {
            "tracking_status": "gps_unavailable",
            "started_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        }
        with patch.object(attendance, "_require_wfh_employee", return_value=self.user), \
             patch.object(attendance, "_assert_wfh_email_scope"), \
             patch.object(attendance, "company_today", return_value=date(2026, 1, 1)), \
             patch.object(attendance.attendance_collection, "find_one", return_value=active_attendance) as find_attendance, \
             patch.object(attendance.wfh_tracking_collection, "update_one") as update_tracking, \
             patch.object(attendance.wfh_tracking_collection, "find_one", return_value=tracking):
            result = attendance.start_wfh_tracking(
                attendance.WfhTrackingSessionPayload(session_id=self.session_id),
                self.authorization,
            )

        self.assertEqual(result["session_id"], self.session_id)
        self.assertEqual(result["tracking_status"], "gps_unavailable")
        self.assertEqual(find_attendance.call_args.args[0]["user_id"], self.user["_id"])
        self.assertEqual(update_tracking.call_count, 2)

    def test_start_rejects_an_inactive_or_unowned_session(self):
        with patch.object(attendance, "_require_wfh_employee", return_value=self.user), \
             patch.object(attendance, "_assert_wfh_email_scope"), \
             patch.object(attendance, "company_today", return_value=date(2026, 1, 1)), \
             patch.object(attendance.attendance_collection, "find_one", return_value={"wfh_sessions": []}):
            with self.assertRaises(HTTPException) as error:
                attendance.start_wfh_tracking(
                    attendance.WfhTrackingSessionPayload(session_id=self.session_id),
                    self.authorization,
                )

        self.assertEqual(error.exception.status_code, 409)

    def test_status_is_scoped_to_the_authenticated_employee_and_hides_coordinates(self):
        tracking = {
            "tracking_status": "outside",
            "current_latitude": 12.3,
            "current_longitude": 45.6,
            "registered_latitude": 12.0,
            "registered_longitude": 45.0,
            "last_update_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        }
        def apply_projection(_query, projection):
            return {
                key: value for key, value in tracking.items()
                if key not in projection or projection[key] != 0
            }

        with patch.object(attendance, "_require_wfh_employee", return_value=self.user), \
             patch.object(attendance.wfh_tracking_collection, "find_one", side_effect=apply_projection) as find_tracking:
            result = attendance.get_wfh_tracking_status(self.session_id, self.authorization)

        query = find_tracking.call_args.args[0]
        projection = find_tracking.call_args.args[1]
        self.assertEqual(query, {"user_id": self.user["_id"], "session_id": self.session_id})
        self.assertEqual(projection["current_latitude"], 0)
        self.assertEqual(projection["registered_longitude"], 0)
        self.assertNotIn("current_latitude", result)
        self.assertNotIn("registered_latitude", result)

    def test_update_uses_the_same_session_key_for_tracking_read_and_writes(self):
        today = datetime.now(timezone.utc).date()
        captured_at_ms = datetime.now(timezone.utc).timestamp() * 1000
        active_attendance = {
            "wfh_sessions": [{
                "session_id": self.session_id,
                "check_in_at": datetime.now(timezone.utc),
                "approved_home_latitude": 12.3,
                "approved_home_longitude": 45.6,
                "approved_radius_meters": 250,
            }]
        }
        expected_key = {
            "user_id": self.user["_id"],
            "attendance_date": today.isoformat(),
            "session_id": self.session_id,
        }
        with patch.object(attendance, "_require_wfh_employee", return_value=self.user), \
             patch.object(attendance, "_assert_wfh_email_scope"), \
             patch.object(attendance, "company_today", return_value=today), \
             patch.object(attendance.attendance_collection, "find_one", return_value=active_attendance), \
             patch.object(attendance.attendance_collection, "update_one"), \
             patch.object(attendance.wfh_gps_points_collection, "insert_one"), \
             patch.object(attendance.wfh_tracking_collection, "find_one", return_value={}) as find_tracking, \
             patch.object(attendance.wfh_tracking_collection, "update_one") as update_tracking, \
             patch.object(attendance.wfh_location_incidents_collection, "find_one", return_value=None):
            result = attendance.update_wfh_tracking(
                attendance.WfhTrackingUpdatePayload(
                    session_id=self.session_id,
                    latitude=12.3,
                    longitude=45.6,
                    accuracy_m=10,
                    location_timestamp=captured_at_ms,
                ),
                self.authorization,
            )

        self.assertEqual(result["tracking_status"], "within_radius")
        self.assertEqual(find_tracking.call_args.args[0], expected_key)
        self.assertEqual(update_tracking.call_args.args[0], expected_key)

    def test_offline_gps_point_syncs_after_checkout_without_reopening_tracking(self):
        now = datetime.now(timezone.utc)
        check_in_at = now - timedelta(minutes=2)
        check_out_at = now - timedelta(seconds=10)
        captured_at = now - timedelta(seconds=20)
        today = now.date()
        completed_attendance = {
            "attendance_date": today.isoformat(),
            "wfh_day_completed": True,
            "wfh_sessions": [{
                "session_id": self.session_id,
                "check_in_at": check_in_at,
                "check_out_at": check_out_at,
                "approved_home_latitude": 12.3,
                "approved_home_longitude": 45.6,
                "approved_radius_meters": 250,
            }],
        }
        with patch.object(attendance, "_require_wfh_employee", return_value=self.user), \
             patch.object(attendance, "_assert_wfh_email_scope"), \
             patch.object(attendance, "company_today", return_value=today), \
             patch.object(attendance.attendance_collection, "find_one", return_value=completed_attendance), \
             patch.object(attendance.attendance_collection, "update_one") as update_attendance, \
             patch.object(attendance.wfh_gps_points_collection, "update_one") as update_point, \
             patch.object(attendance.wfh_tracking_collection, "find_one", return_value={"tracking_status": "stopped", "stopped_at": check_out_at}), \
             patch.object(attendance.wfh_tracking_collection, "update_one") as update_tracking, \
             patch.object(attendance.wfh_location_incidents_collection, "find_one") as find_incident:
            update_point.return_value.upserted_id = "gps-point-id"
            result = attendance.update_wfh_tracking(
                attendance.WfhTrackingUpdatePayload(
                    session_id=self.session_id,
                    client_event_id="gps-event-123456",
                    offline_sync=True,
                    attendance_date=today.isoformat(),
                    latitude=12.3,
                    longitude=45.6,
                    accuracy_m=10,
                    location_timestamp=captured_at.timestamp() * 1000,
                    location_age_ms=1000,
                ),
                self.authorization,
            )

        self.assertTrue(result["historical_sync"])
        self.assertEqual(result["tracking_status"], "stopped")
        update_attendance.assert_not_called()
        update_tracking.assert_not_called()
        find_incident.assert_not_called()
        self.assertEqual(update_point.call_count, 2)
        self.assertEqual(update_point.call_args_list[-1].args[1], {"$set": {"processed": True}})

    def test_reading_after_sign_out_stop_is_kept_as_history_without_reviving_live_status(self):
        now = datetime.now(timezone.utc)
        today = now.date()
        stopped_at = now - timedelta(seconds=10)
        open_attendance = {"wfh_sessions": [{
            "session_id": self.session_id, "check_in_at": now - timedelta(minutes=5),
            "approved_home_latitude": 12.3, "approved_home_longitude": 45.6, "approved_radius_meters": 250,
        }]}
        payload = dict(session_id=self.session_id, client_event_id="gps-event-123456", offline_sync=True,
                       attendance_date=today.isoformat(), latitude=12.3, longitude=45.6, accuracy_m=10,
                       location_age_ms=1000)
        with patch.object(attendance, "_require_wfh_employee", return_value=self.user), \
             patch.object(attendance, "_assert_wfh_email_scope"), \
             patch.object(attendance, "_wfh_gps_tracking_enabled", return_value=True), \
             patch.object(attendance, "_validate_tracking_device"), \
             patch.object(attendance, "company_today", return_value=today), \
             patch.object(attendance.attendance_collection, "find_one", return_value=open_attendance), \
             patch.object(attendance.attendance_collection, "update_one") as update_attendance, \
             patch.object(attendance.wfh_gps_points_collection, "update_one") as update_point, \
             patch.object(attendance.wfh_tracking_collection, "find_one",
                          return_value={"tracking_status": "stopped", "stopped_at": stopped_at, "stop_reason": "logout"}), \
             patch.object(attendance.wfh_tracking_collection, "update_one") as update_tracking:
            update_point.return_value.upserted_id = "gps-point-id"
            result = attendance.update_wfh_tracking(attendance.WfhTrackingUpdatePayload(
                **payload, location_timestamp=(stopped_at - timedelta(seconds=20)).timestamp() * 1000,
            ), self.authorization)
            self.assertTrue(result["historical_sync"])
            self.assertEqual(result["tracking_status"], "stopped")
            update_tracking.assert_not_called()
            update_attendance.assert_not_called()
            with self.assertRaises(HTTPException) as late:
                attendance.update_wfh_tracking(attendance.WfhTrackingUpdatePayload(
                    **payload, location_timestamp=(stopped_at + timedelta(seconds=5)).timestamp() * 1000,
                ), self.authorization)
        self.assertEqual(late.exception.status_code, 422)

    def test_revoking_a_device_keeps_a_checked_out_session_stop_time(self):
        lock = {"_id": "lock-1", "session_id": self.session_id, "device_name": "Phone"}
        with patch.object(attendance, "_require_hr_admin"), \
             patch.object(attendance.wfh_tracking_device_locks_collection, "find_one", return_value=lock), \
             patch.object(attendance.wfh_tracking_device_locks_collection, "update_one"), \
             patch.object(attendance.wfh_tracking_collection, "update_one") as update_tracking:
            result = attendance.revoke_wfh_tracking_device({"user_id": "employee-user-id"}, self.authorization)
        self.assertTrue(result["revoked"])
        stop_call, flag_call = update_tracking.call_args_list
        # The stop time is written only when the session is still running.
        self.assertEqual(stop_call.args[0]["tracking_status"], {"$ne": "stopped"})
        self.assertIn("stopped_at", stop_call.args[1]["$set"])
        # The revocation flag and time never touch the stop time.
        self.assertNotIn("tracking_status", flag_call.args[0])
        self.assertEqual(set(flag_call.args[1]["$set"]), {"device_revoked", "revoked_at"})

    def test_checkout_device_lock_release_is_scoped_to_the_completed_session(self):
        released_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch.object(attendance.wfh_tracking_device_locks_collection, "update_one") as update_lock:
            attendance._release_wfh_tracking_device_lock(
                self.user["_id"], self.session_id, released_at
            )

        update_lock.assert_called_once_with(
            {"user_id": self.user["_id"], "session_id": self.session_id},
            {"$set": {"released_at": released_at}},
        )

    def test_logout_stops_active_tracking_before_revoking_session(self):
        with patch.object(core_routes, "get_session_user_id", return_value=self.user["_id"]), \
             patch.object(core_routes, "revoke_session") as revoke_session, \
             patch.object(attendance, "stop_active_wfh_tracking_for_user") as stop_tracking:
            response = core_routes.logout_user(self.authorization)

        self.assertEqual(response["message"], "Logged out successfully")
        stop_tracking.assert_called_once_with(self.user["_id"])
        revoke_session.assert_called_once_with("valid-session")


if __name__ == "__main__":
    unittest.main()

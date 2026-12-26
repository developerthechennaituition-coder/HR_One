"""Native Android GPS batch ingestion: offline sync after checkout and batch resilience."""
import hashlib
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app import attendance, mobile_tracking
from app.mobile_tracking import LocationBatch, ingest_mobile_locations

DEVICE_TOKEN = "t" * 64
TOKEN_HASH = hashlib.sha256(DEVICE_TOKEN.encode("utf-8")).hexdigest()


def batch(*timestamps):
    return LocationBatch.model_validate({
        "employee_id": "employee-1",
        "session_id": "session-12345678",
        "device_id": "device-1234567890123456",
        "device_token": DEVICE_TOKEN,
        "locations": [
            {"lat": 12.97, "lng": 77.59, "accuracy": 10, "timestamp": ts.isoformat(), "event_id": f"native-event-{index:04d}"}
            for index, ts in enumerate(timestamps)
        ],
    })


class NativeIngestTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.user = {"_id": "employee-1", "role": "Employee"}
        self.lock = {"_id": "lock-1", "device_token_hash": TOKEN_HASH, "released_at": None}
        gps_track = patch.object(attendance, "_wfh_gps_tracking_enabled", return_value=True)
        self.gps_track = gps_track.start()
        self.addCleanup(gps_track.stop)

    def tracking(self, **values):
        return {
            "_id": "track-1", "user_id": "employee-1", "session_id": "session-12345678",
            "attendance_date": self.now.date().isoformat(), "device_id": "device-1234567890123456",
            "device_token_hash": TOKEN_HASH, "tracking_status": "within_radius", **values,
        }

    @staticmethod
    def find_tracking(tracking, query):
        # The "does this device still have an active session" lookup filters
        # out stopped sessions.
        if "device_revoked" in query:
            return tracking if tracking and tracking.get("device_revoked") else None
        if "tracking_status" in query and tracking and tracking.get("tracking_status") == "stopped":
            return None
        return tracking

    @staticmethod
    def active_candidates(tracking, open_session=True):
        # wfh_tracking.find for unstopped records; the attendance lookup says
        # whether that session is still open.
        rows = [tracking] if tracking and tracking.get("tracking_status") != "stopped" else []
        return MagicMock(return_value=rows), MagicMock(return_value={"_id": 1} if open_session else None)

    def run_ingest(self, payload, tracking, lock, update_side_effect=None, open_session=True):
        find_candidates, find_attendance = self.active_candidates(tracking, open_session)
        gps_locations = MagicMock()
        gps_locations.insert_many.side_effect = lambda docs, ordered=False: MagicMock(inserted_ids=list(range(len(docs))))
        update = MagicMock(side_effect=update_side_effect)
        with patch.object(mobile_tracking, "_authenticated_user", return_value=self.user), \
             patch.object(mobile_tracking.wfh_tracking, "find_one", side_effect=lambda query, *args, **kwargs: self.find_tracking(tracking, query)), \
             patch.object(mobile_tracking.wfh_tracking, "update_one"), \
             patch.object(mobile_tracking.wfh_device_locks, "find_one", return_value=lock) as find_lock, \
             patch.object(mobile_tracking.wfh_device_locks, "update_one"), \
             patch.object(mobile_tracking, "mobile_gps_locations", gps_locations), \
             patch.object(mobile_tracking.wfh_tracking, "find", find_candidates), \
             patch.object(attendance.attendance_collection, "find_one", find_attendance), \
             patch.object(attendance, "update_wfh_tracking", update):
            result = ingest_mobile_locations(payload, "Bearer token", "android_native")
        return result, gps_locations, update, find_lock

    def test_raw_sdk_records_from_the_native_uploader_are_accepted(self):
        # WfhGpsUploader.java posts the SDK's queued records unchanged: coords,
        # uuid and the session credentials inside extras.
        captured = self.now - timedelta(seconds=40)
        payload = LocationBatch.model_validate({
            "employee_id": "employee-1",
            "session_id": "session-12345678",
            "device_id": "device-1234567890123456",
            "device_token": DEVICE_TOKEN,
            "locations": [{
                "uuid": "3f1c2a9e-1111-4222-8333-944455556666",
                "timestamp": captured.isoformat(),
                "is_moving": False,
                "mock": False,
                "coords": {"latitude": 12.97, "longitude": 77.59, "accuracy": 12.5},
                "battery": {"level": 0.64, "is_charging": False},
                "extras": {
                    "employee_id": "employee-1", "session_id": "session-12345678",
                    "device_id": "device-1234567890123456", "device_token": DEVICE_TOKEN,
                },
            }],
        })
        result, gps_locations, update, _ = self.run_ingest(payload, self.tracking(), self.lock)
        self.assertEqual(result["accepted"], 1)
        stored = gps_locations.insert_many.call_args.args[0][0]
        self.assertEqual(stored["event_id"], "3f1c2a9e-1111-4222-8333-944455556666")
        self.assertEqual(stored["battery"], 64.0)
        # The geofence point uses the same uuid, so a second delivery of this
        # reading (SDK uploader or app) is stored once.
        self.assertEqual(update.call_args.args[0].client_event_id, "3f1c2a9e-1111-4222-8333-944455556666")

    def test_offline_readings_from_a_checked_out_session_are_accepted_up_to_the_stop_time(self):
        stopped_at = self.now - timedelta(minutes=5)
        tracking = self.tracking(tracking_status="stopped", stopped_at=stopped_at)
        released_lock = {**self.lock, "released_at": stopped_at}
        payload = batch(stopped_at - timedelta(minutes=10), stopped_at + timedelta(minutes=1))
        result, gps_locations, update, find_lock = self.run_ingest(payload, tracking, released_lock)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["discarded_after_checkout"], 1)
        stored = gps_locations.insert_many.call_args.args[0]
        self.assertEqual(len(stored), 1)
        # A stopped session's readings are always processed as historical sync.
        self.assertTrue(update.call_args.args[0].offline_sync)
        self.assertNotIn("released_at", find_lock.call_args.args[0])

    def test_native_timestamp_is_passed_to_the_geofence_pipeline_in_milliseconds(self):
        captured = self.now - timedelta(seconds=30)
        _, _, update, _ = self.run_ingest(batch(captured), self.tracking(), self.lock)
        self.assertAlmostEqual(update.call_args.args[0].location_timestamp, captured.timestamp() * 1000.0, delta=1)

    def test_active_session_still_requires_an_unreleased_device_lock(self):
        payload = batch(self.now - timedelta(seconds=30))
        _, _, _, find_lock = self.run_ingest(payload, self.tracking(), self.lock)
        self.assertIn("released_at", find_lock.call_args.args[0])
        self.assertIsNone(find_lock.call_args.args[0]["released_at"])

    def test_wrong_device_token_is_rejected(self):
        payload = batch(self.now - timedelta(seconds=30))
        bad_lock = {**self.lock, "device_token_hash": "0" * 64}
        with self.assertRaises(HTTPException) as raised:
            self.run_ingest(payload, self.tracking(), bad_lock)
        self.assertEqual(raised.exception.status_code, 403)

    def test_one_rejected_reading_does_not_fail_the_whole_batch(self):
        payload = batch(self.now - timedelta(seconds=60), self.now - timedelta(seconds=30))
        rejections = [HTTPException(422, "GPS reading predates the WFH session."), None]
        result, _, update, _ = self.run_ingest(payload, self.tracking(), self.lock, update_side_effect=rejections)
        self.assertEqual(update.call_count, 2)
        self.assertEqual(result["geofence_rejected"], 1)
        self.assertEqual(result["accepted"], 2)

    def test_all_readings_after_checkout_are_acknowledged_without_storing(self):
        stopped_at = self.now - timedelta(minutes=5)
        tracking = self.tracking(tracking_status="stopped", stopped_at=stopped_at)
        payload = batch(stopped_at + timedelta(minutes=1))
        result, gps_locations, update, _ = self.run_ingest(payload, tracking, {**self.lock, "released_at": stopped_at})
        self.assertEqual(result["accepted"], 0)
        gps_locations.insert_many.assert_not_called()
        update.assert_not_called()


    def test_stopped_session_is_authorised_by_its_tracking_record_after_a_new_check_in_replaced_the_lock(self):
        stopped_at = self.now - timedelta(minutes=5)
        tracking = self.tracking(tracking_status="stopped", stopped_at=stopped_at)
        result, gps_locations, _, _ = self.run_ingest(batch(stopped_at - timedelta(minutes=2)), tracking, None)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(len(gps_locations.insert_many.call_args.args[0]), 1)

    def test_active_session_without_a_lock_is_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            self.run_ingest(batch(self.now - timedelta(seconds=30)), self.tracking(), None)
        self.assertEqual(raised.exception.status_code, 403)

    def test_revoked_device_readings_are_acknowledged_but_not_stored(self):
        stopped_at = self.now - timedelta(minutes=5)
        tracking = self.tracking(tracking_status="stopped", stopped_at=stopped_at, device_revoked=True)
        result, gps_locations, update, _ = self.run_ingest(batch(stopped_at - timedelta(minutes=2)), tracking, None)
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["discarded_revoked"], 1)
        self.assertFalse(result["tracking_active"])
        gps_locations.insert_many.assert_not_called()
        update.assert_not_called()

    def test_response_reports_whether_the_device_still_has_an_active_session(self):
        result, _, _, _ = self.run_ingest(batch(self.now - timedelta(seconds=30)), self.tracking(), self.lock)
        self.assertTrue(result["tracking_active"])
        stopped_at = self.now - timedelta(minutes=5)
        result, _, _, _ = self.run_ingest(
            batch(stopped_at - timedelta(minutes=1)),
            self.tracking(tracking_status="stopped", stopped_at=stopped_at), {**self.lock, "released_at": stopped_at},
        )
        self.assertFalse(result["tracking_active"])

    def test_batch_mixing_an_earlier_session_and_the_current_session_stores_both(self):
        stopped_at = self.now - timedelta(minutes=30)
        old_session = self.tracking(_id="track-old", session_id="session-old-1234", tracking_status="stopped", stopped_at=stopped_at)
        new_session = self.tracking(_id="track-new", session_id="session-new-1234")
        trackings = {"session-old-1234": old_session, "session-new-1234": new_session}
        payload = LocationBatch.model_validate({"locations": [
            {"lat": 12.97, "lng": 77.59, "accuracy": 10, "timestamp": (stopped_at - timedelta(minutes=1)).isoformat(),
             "uuid": "native-old-0001", "extras": {"session_id": "session-old-1234", "device_id": "device-1234567890123456", "device_token": DEVICE_TOKEN}},
            {"lat": 12.97, "lng": 77.59, "accuracy": 10, "timestamp": (self.now - timedelta(seconds=20)).isoformat(),
             "uuid": "native-new-0001", "extras": {"session_id": "session-new-1234", "device_id": "device-1234567890123456", "device_token": DEVICE_TOKEN}},
        ]})

        def find_tracking(query, *args, **kwargs):
            if "device_revoked" in query:
                return None
            return trackings.get(query.get("session_id"))

        def find_lock(query, *args, **kwargs):
            # A new check-in replaced the old session's lock.
            return self.lock if query.get("session_id") == "session-new-1234" else None

        gps_locations = MagicMock()
        gps_locations.insert_many.side_effect = lambda docs, ordered=False: MagicMock(inserted_ids=list(range(len(docs))))
        update = MagicMock()
        with patch.object(mobile_tracking, "_authenticated_user", return_value=self.user), \
             patch.object(mobile_tracking.wfh_tracking, "find_one", side_effect=find_tracking), \
             patch.object(mobile_tracking.wfh_tracking, "update_one"), \
             patch.object(mobile_tracking.wfh_device_locks, "find_one", side_effect=find_lock), \
             patch.object(mobile_tracking.wfh_device_locks, "update_one"), \
             patch.object(mobile_tracking, "_record_device_state"), \
             patch.object(mobile_tracking.wfh_tracking, "find", return_value=[new_session]), \
             patch.object(attendance.attendance_collection, "find_one", return_value={"_id": 1}), \
             patch.object(mobile_tracking, "mobile_gps_locations", gps_locations), \
             patch.object(attendance, "update_wfh_tracking", update):
            result = ingest_mobile_locations(payload, "Bearer token", "android_native")
        self.assertEqual(result["accepted"], 2)
        self.assertTrue(result["tracking_active"])
        stored = gps_locations.insert_many.call_args.args[0]
        self.assertEqual({doc["session_id"] for doc in stored}, {"session-old-1234", "session-new-1234"})
        sent = {call.args[0].session_id: call.args[0] for call in update.call_args_list}
        self.assertTrue(sent["session-old-1234"].offline_sync)
        self.assertEqual(sent["session-new-1234"].session_id, "session-new-1234")

    def test_batch_with_one_forged_session_group_is_rejected_whole(self):
        other = self.tracking(_id="track-x", session_id="session-xyz-1234", device_token_hash="0" * 64)
        trackings = {"session-12345678": self.tracking(), "session-xyz-1234": other}
        payload = LocationBatch.model_validate({"locations": [
            {"lat": 12.97, "lng": 77.59, "accuracy": 10, "timestamp": (self.now - timedelta(seconds=20)).isoformat(),
             "uuid": f"native-{name}-0001", "extras": {"session_id": name, "device_id": "device-1234567890123456", "device_token": DEVICE_TOKEN}}
            for name in ("session-12345678", "session-xyz-1234")
        ]})
        gps_locations = MagicMock()
        with patch.object(mobile_tracking, "_authenticated_user", return_value=self.user), \
             patch.object(mobile_tracking.wfh_tracking, "find_one", side_effect=lambda q, *a, **k: None if "device_revoked" in q else trackings.get(q.get("session_id"))), \
             patch.object(mobile_tracking.wfh_tracking, "update_one"), \
             patch.object(mobile_tracking.wfh_device_locks, "find_one", return_value=self.lock), \
             patch.object(mobile_tracking.wfh_device_locks, "update_one"), \
             patch.object(mobile_tracking, "mobile_gps_locations", gps_locations):
            with self.assertRaises(HTTPException) as raised:
                ingest_mobile_locations(payload, "Bearer token", "android_native")
        self.assertEqual(raised.exception.status_code, 403)
        gps_locations.insert_many.assert_not_called()


    def test_gps_track_off_stores_nothing_and_stops_the_phone(self):
        self.gps_track.return_value = False
        result, gps_locations, update, _ = self.run_ingest(
            batch(self.now - timedelta(seconds=60), self.now - timedelta(seconds=30)), self.tracking(), self.lock)
        self.assertIs(result["tracking_active"], False)  # the app ignores null
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["discarded_gps_track_off"], 2)
        gps_locations.insert_many.assert_not_called()
        update.assert_not_called()

    def test_unstopped_record_of_a_missed_checkout_does_not_keep_tracking_active(self):
        result, _, _, _ = self.run_ingest(batch(self.now - timedelta(seconds=30)), self.tracking(), self.lock, open_session=False)
        self.assertFalse(result["tracking_active"])

    def test_earlier_session_readings_from_a_since_revoked_device_are_not_stored(self):
        stopped_at = self.now - timedelta(hours=2)
        earlier = self.tracking(tracking_status="stopped", stopped_at=stopped_at)
        revoked_later = {"_id": "track-revoked"}

        def find_tracking(query, *args, **kwargs):
            if "device_revoked" in query:
                self.assertIn({"revoked_at": {"$gte": stopped_at}}, query["$or"])
                return revoked_later
            return self.find_tracking(earlier, query)

        gps_locations = MagicMock()
        with patch.object(mobile_tracking, "_authenticated_user", return_value=self.user), \
             patch.object(mobile_tracking.wfh_tracking, "find_one", side_effect=find_tracking), \
             patch.object(mobile_tracking.wfh_tracking, "find", return_value=[]), \
             patch.object(mobile_tracking.wfh_device_locks, "find_one", return_value=None), \
             patch.object(mobile_tracking, "mobile_gps_locations", gps_locations):
            result = ingest_mobile_locations(batch(stopped_at - timedelta(minutes=5)), "Bearer token", "android_native")
        self.assertEqual(result["discarded_revoked"], 1)
        gps_locations.insert_many.assert_not_called()


class LeftoverQueueTests(unittest.TestCase):
    """Old readings left in the phone's queue must never block new uploads."""

    setUp = NativeIngestTests.setUp
    tracking = NativeIngestTests.tracking

    def reading(self, session_id, seconds_ago=20, token=DEVICE_TOKEN, employee_id=None, uuid=None):
        extras = {"session_id": session_id, "device_id": "device-1234567890123456", "device_token": token}
        if employee_id:
            extras["employee_id"] = employee_id
        return {"lat": 12.97, "lng": 77.59, "accuracy": 10,
                "timestamp": (self.now - timedelta(seconds=seconds_ago)).isoformat(),
                "uuid": uuid or f"native-{session_id}-{seconds_ago}", "extras": extras}

    def ingest(self, readings, trackings, open_session=True):
        payload = LocationBatch.model_validate({"locations": readings})

        def find_tracking(query, *args, **kwargs):
            if "device_revoked" in query:
                return None
            row = trackings.get(query.get("session_id"))
            if row and row.get("user_id") != query.get("user_id"):
                return None
            return row

        def find_lock(query, *args, **kwargs):
            row = trackings.get(query.get("session_id"))
            return self.lock if row and row.get("tracking_status") != "stopped" else None

        active = [row for row in trackings.values()
                  if row.get("user_id") == "employee-1" and row.get("tracking_status") != "stopped"]
        gps_locations = MagicMock()
        gps_locations.insert_many.side_effect = lambda docs, ordered=False: MagicMock(inserted_ids=list(range(len(docs))))
        with patch.object(mobile_tracking, "_authenticated_user", return_value=self.user), \
             patch.object(mobile_tracking.wfh_tracking, "find_one", side_effect=find_tracking), \
             patch.object(mobile_tracking.wfh_tracking, "update_one"), \
             patch.object(mobile_tracking.wfh_device_locks, "find_one", side_effect=find_lock), \
             patch.object(mobile_tracking.wfh_device_locks, "update_one"), \
             patch.object(mobile_tracking, "_record_device_state"), \
             patch.object(mobile_tracking.wfh_tracking, "find", return_value=active), \
             patch.object(attendance.attendance_collection, "find_one", return_value={"_id": 1} if open_session else None), \
             patch.object(mobile_tracking, "mobile_gps_locations", gps_locations), \
             patch.object(attendance, "update_wfh_tracking"):
            result = ingest_mobile_locations(payload, "Bearer token", "android_native")
        stored = gps_locations.insert_many.call_args.args[0] if gps_locations.insert_many.called else []
        return result, stored

    def test_another_employees_readings_are_dropped_and_own_readings_stored(self):
        current = self.tracking()
        other = self.tracking(_id="track-o", user_id="employee-2", session_id="session-other-1")
        result, stored = self.ingest([
            self.reading("session-other-1", seconds_ago=90000, employee_id="employee-2"),
            self.reading("session-12345678"),
        ], {"session-12345678": current, "session-other-1": other})
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["discarded_other_employee"], 1)
        self.assertEqual([doc["session_id"] for doc in stored], ["session-12345678"])
        self.assertTrue(result["tracking_active"])

    def test_reading_from_a_session_unknown_to_this_employee_is_acknowledged(self):
        # No employee id in the reading (older app), session belongs to nobody we know.
        result, stored = self.ingest([
            self.reading("session-unknown-1", seconds_ago=90000),
            self.reading("session-12345678"),
        ], {"session-12345678": self.tracking()})
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["discarded_unauthorized"], 1)
        self.assertEqual(len(stored), 1)

    def test_finished_session_with_old_credentials_is_acknowledged_not_refused(self):
        stopped_at = self.now - timedelta(hours=3)
        old = self.tracking(_id="track-old", session_id="session-old-1234", tracking_status="stopped",
                            stopped_at=stopped_at, device_token_hash="0" * 64)
        result, stored = self.ingest([
            self.reading("session-old-1234", seconds_ago=4 * 3600),
            self.reading("session-12345678"),
        ], {"session-old-1234": old, "session-12345678": self.tracking()})
        self.assertEqual(result["discarded_unauthorized"], 1)
        self.assertEqual([doc["session_id"] for doc in stored], ["session-12345678"])

    def test_readings_without_credentials_are_acknowledged(self):
        payload_reading = {"lat": 12.97, "lng": 77.59, "accuracy": 10,
                           "timestamp": (self.now - timedelta(hours=5)).isoformat(), "uuid": "native-bare-1"}
        result, stored = self.ingest([payload_reading, self.reading("session-12345678")],
                                     {"session-12345678": self.tracking()})
        self.assertEqual(result["discarded_unauthorized"], 1)
        self.assertEqual(len(stored), 1)

    def test_batch_of_only_leftovers_clears_without_telling_the_phone_to_stop(self):
        other = self.tracking(_id="track-o", user_id="employee-2", session_id="session-other-1")
        result, stored = self.ingest(
            [self.reading("session-other-1", seconds_ago=90000 + n, employee_id="employee-2", uuid=f"o-{n}") for n in range(3)],
            {"session-other-1": other, "session-12345678": self.tracking()},
        )
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["discarded_other_employee"], 3)
        self.assertEqual(stored, [])
        # This phone still owns the employee's open session: keep tracking.
        self.assertTrue(result["tracking_active"])

    def test_only_leftovers_and_no_open_session_reports_unknown_not_stop(self):
        result, _ = self.ingest([self.reading("session-unknown-1", seconds_ago=90000)], {}, open_session=False)
        self.assertEqual(result["accepted"], 0)
        self.assertIsNone(result["tracking_active"])

    def test_current_session_with_a_wrong_token_is_still_refused(self):
        with self.assertRaises(HTTPException) as raised:
            self.ingest([self.reading("session-12345678", token="w" * 64)],
                        {"session-12345678": self.tracking()})
        self.assertEqual(raised.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()

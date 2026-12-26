import unittest
from datetime import datetime, timedelta, timezone
from time import time
from unittest.mock import patch

from bson import ObjectId
from fastapi import HTTPException

from app import attendance
from app.attendance import WfhAttendancePayload, _validate_wfh_biometric_attendance
from app.wfh_biometrics import FaceCheckError
from app.wfh_face_attempts import (
    normalize_attempt_id,
    record_attempt_event,
    summarize_attempts,
    wfh_face_attempts_collection,
)


def _payload(**extra):
    return WfhAttendancePayload(
        latitude=0,
        longitude=0,
        accuracy_m=10,
        location_timestamp=time() * 1000,
        challenge_id="single-use-challenge-id-123456",
        frames=["frame"] * 8,
        **extra,
    )


class RecordAttemptEventTests(unittest.TestCase):
    def setUp(self):
        self.user = {"_id": ObjectId(), "employee_id": "T-ATTEMPT"}
        self.user_id = str(self.user["_id"])
        self.addCleanup(wfh_face_attempts_collection.delete_many, {"user_id": self.user_id})

    def record(self, **event):
        defaults = {"user": self.user, "purpose": "check_in", "attempt_id": "attempt-0001"}
        record_attempt_event(**{**defaults, **event})

    def test_failures_and_success_share_one_attempt(self):
        self.record(result="failed", stage="location", reason="Outdated location", client_elapsed_ms=4000)
        self.record(result="success", stage="verified", metrics={"median_distance": 0.3})
        docs = list(wfh_face_attempts_collection.find({"user_id": self.user_id}))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["result"], "success")
        self.assertIsNone(docs[0]["failed_stage"])
        self.assertEqual([event["stage"] for event in docs[0]["events"]], ["location", "verified"])
        self.assertEqual(docs[0]["face_metrics"], {"median_distance": 0.3})

    def test_late_client_failure_does_not_undo_a_success(self):
        self.record(result="success", stage="verified")
        self.record(result="failed", stage="network", source="client")
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["result"], "success")

    def test_missing_attempt_id_gets_its_own_attempt(self):
        self.record(attempt_id=None, result="failed", stage="liveness")
        self.record(attempt_id="bad id!", result="failed", stage="liveness")
        self.assertEqual(wfh_face_attempts_collection.count_documents({"user_id": self.user_id}), 2)
        self.assertTrue(normalize_attempt_id(None).startswith("srv-"))

    def test_start_time_uses_device_elapsed_time(self):
        now = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)
        self.record(result="failed", stage="face_match", client_elapsed_ms=60_000, now=now)
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        started = doc["started_at"].replace(tzinfo=timezone.utc)
        self.assertEqual(now - started, timedelta(minutes=1))


class VerificationTrackingTests(unittest.TestCase):
    def setUp(self):
        self.user = {"_id": ObjectId(), "employee_id": "T-TRACK"}
        self.user_id = str(self.user["_id"])
        self.addCleanup(wfh_face_attempts_collection.delete_many, {"user_id": self.user_id})

    def run_check_in(self, verify_side_effect=None):
        with (
            patch.object(attendance, "_assert_wfh_action_allowed"),
            patch.object(attendance, "_validate_wfh_location", return_value=(0, 100, "Home", 0.0, 0.0, "home")),
            patch.object(attendance, "_consume_wfh_face_challenge", return_value={"actions": ["turn_left"]}),
            patch.object(attendance.wfh_face_templates_collection, "find_one", return_value={"template_encrypted": b"x"}),
            patch.object(attendance, "decode_frames", return_value=[b"f"] * 8),
            patch.object(attendance, "verify_face_templates", side_effect=verify_side_effect, return_value={"median_distance": 0.31}),
        ):
            _validate_wfh_biometric_attendance(self.user, _payload(attempt_id="attempt-track1", client_platform="web-mobile", capture_mode="guided"), "check_in")

    def test_success_is_recorded_with_metrics(self):
        self.run_check_in()
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["result"], "success")
        self.assertEqual(doc["client_platform"], "web-mobile")
        self.assertEqual(doc["capture_mode"], "guided")
        self.assertEqual(doc["face_metrics"]["median_distance"], 0.31)

    def test_face_match_failure_records_the_stage_and_distances(self):
        error = FaceCheckError("Face verification failed.", "face_match", {"median_distance": 0.45, "worst_distance": 0.63})
        with self.assertRaises(HTTPException):
            self.run_check_in(verify_side_effect=error)
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["result"], "failed")
        self.assertEqual(doc["failed_stage"], "face_match")
        self.assertEqual(doc["face_metrics"]["worst_distance"], 0.63)

    def test_liveness_failure_records_the_stage(self):
        with self.assertRaises(HTTPException):
            self.run_check_in(verify_side_effect=FaceCheckError("Head-turn check failed.", "liveness"))
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["failed_stage"], "liveness")

    def test_location_failure_records_the_stage(self):
        with (
            patch.object(attendance, "_assert_wfh_action_allowed"),
            patch.object(attendance, "_validate_wfh_location", side_effect=HTTPException(422, "Too far")),
            self.assertRaises(HTTPException),
        ):
            _validate_wfh_biometric_attendance(self.user, _payload(attempt_id="attempt-track2"), "check_in")
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["failed_stage"], "location")


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.user = {"_id": ObjectId(), "employee_id": "T-ENDPOINT", "name": "Test"}
        self.user_id = str(self.user["_id"])
        self.addCleanup(wfh_face_attempts_collection.delete_many, {"user_id": self.user_id})

    def test_client_failure_is_recorded_and_appears_in_the_admin_report(self):
        payload = attendance.WfhClientAttemptPayload(
            purpose="check_in", stage="gps", reason="Location timed out",
            attempt_id="attempt-endpoint1", client_platform="web-desktop", client_elapsed_ms=20000,
        )
        with (
            patch.object(attendance, "_require_wfh_employee", return_value=self.user),
            patch.object(attendance, "_assert_wfh_email_scope"),
        ):
            self.assertEqual(attendance.report_wfh_client_attempt_failure(payload, "Bearer x"), {"recorded": True})
        with patch.object(attendance, "_require_wfh_admin"):
            report = attendance.get_wfh_face_attempt_report(None, None, None, "Bearer admin")
            detail = attendance.get_wfh_employee_face_attempts(self.user_id, None, None, "Bearer admin")
        row = next(row for row in report["employees"] if row["user_id"] == self.user_id)
        self.assertEqual(row["failed_stages"], {"gps": 1})
        self.assertEqual(row["platforms"], {"web-desktop": 1})
        self.assertEqual(detail["attempts"][0]["events"][0]["source"], "client")

    def test_report_rejects_long_ranges(self):
        with patch.object(attendance, "_require_wfh_admin"), self.assertRaises(HTTPException):
            attendance.get_wfh_face_attempt_report("2026-01-01", "2026-12-24", None, "Bearer admin")


class SaveOutcomeTests(unittest.TestCase):
    """Success is recorded only once the verified punch is saved."""

    def setUp(self):
        self.user = {"_id": ObjectId(), "employee_id": "T-SAVE"}
        self.user_id = str(self.user["_id"])
        self.addCleanup(wfh_face_attempts_collection.delete_many, {"user_id": self.user_id})

    def check_in(self, apply_side_effect=None):
        record = {"_id": ObjectId()}
        with (
            patch.object(attendance, "_ensure_wfh_attendance_enabled"),
            patch.object(attendance, "_require_wfh_employee", return_value=self.user),
            patch.object(attendance, "_assert_wfh_email_scope"),
            patch.object(attendance, "_consume_wfh_email_scope"),
            patch.object(attendance, "assert_on_or_after_joining"),
            patch.object(attendance, "_assert_wfh_action_allowed"),
            patch.object(attendance, "_validate_wfh_location", return_value=(0, 100, "Home", 0.0, 0.0, "home")),
            patch.object(attendance, "_consume_wfh_face_challenge", return_value={"actions": ["turn_left"], "created_at": datetime.now(timezone.utc)}),
            patch.object(attendance, "_decode_and_verify_face"),
            patch.object(attendance, "_apply_wfh_check_in", side_effect=apply_side_effect, return_value=(record, "s1")),
            patch.object(attendance, "_to_response", return_value={"ok": True}),
        ):
            return attendance.wfh_check_in(_payload(attempt_id="attempt-save01"), None, "Bearer x")

    def test_saved_punch_is_a_success(self):
        self.assertEqual(self.check_in(), {"ok": True})
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["result"], "success")

    def test_verified_but_not_saved_is_a_failure_at_the_save_step(self):
        with self.assertRaises(HTTPException):
            self.check_in(apply_side_effect=HTTPException(409, "Attendance has already been marked for today."))
        doc = wfh_face_attempts_collection.find_one({"user_id": self.user_id})
        self.assertEqual(doc["result"], "failed")
        self.assertEqual(doc["failed_stage"], "save")
        self.assertIn("already been marked", doc["reason"])


class SummaryTests(unittest.TestCase):
    def attempt(self, minute, result, stage=None, user="u1", day="2026-12-24", purpose="check_in"):
        start = datetime(2026, 12, 24, 4, minute, tzinfo=timezone.utc)
        return {
            "user_id": user, "attendance_date": day, "purpose": purpose,
            "started_at": start, "updated_at": start + timedelta(seconds=30),
            "completed_at": start + timedelta(seconds=30) if result == "success" else None,
            "result": result, "failed_stage": stage, "client_platform": "web-mobile",
        }

    def test_counts_attempts_until_success_and_minutes_taken(self):
        attempts = [
            self.attempt(0, "failed", "liveness"),
            self.attempt(4, "failed", "face_match"),
            self.attempt(12, "success"),
            self.attempt(0, "success", user="u2"),
        ]
        attempts[0]["capture_mode"] = "timed"
        attempts[2]["capture_mode"] = "guided"
        report = summarize_attempts(attempts)
        rows = {row["user_id"]: row for row in report["employees"]}
        self.assertEqual(report["summary"]["capture_modes"], {
            "timed": {"attempts": 1, "successes": 0, "success_pct": 0},
            "guided": {"attempts": 1, "successes": 1, "success_pct": 100},
        })
        self.assertEqual(rows["u1"]["attempts"], 3)
        self.assertEqual(rows["u1"]["failed_stages"], {"liveness": 1, "face_match": 1})
        self.assertEqual(rows["u1"]["max_minutes_to_success"], 12.5)
        self.assertEqual(rows["u1"]["first_try_success_pct"], 0)
        self.assertEqual(rows["u2"]["first_try_success_pct"], 100)
        self.assertEqual(report["summary"]["first_try_success_pct"], 50)
        self.assertEqual(report["employees"][0]["user_id"], "u1")

    def test_day_without_success_is_unresolved(self):
        report = summarize_attempts([self.attempt(0, "failed", "gps")])
        self.assertEqual(report["employees"][0]["unresolved"], 1)
        self.assertIsNone(report["employees"][0]["max_minutes_to_success"])


if __name__ == "__main__":
    unittest.main()

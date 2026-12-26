import unittest
from unittest.mock import patch

from bson import ObjectId
from pydantic import ValidationError

from app import attendance


class LivenessModeTests(unittest.TestCase):
    def setUp(self):
        settings = attendance.wfh_tracking_settings_collection
        saved = settings.find_one({"_id": "organization"})

        def restore():
            if saved is None:
                settings.delete_one({"_id": "organization"})
            else:
                settings.replace_one({"_id": "organization"}, saved, upsert=True)

        self.addCleanup(restore)
        self.user_id = str(ObjectId())
        self.addCleanup(attendance.wfh_location_incidents_collection.delete_many, {"user_id": self.user_id})
        self.admin = {"_id": ObjectId(), "role": "HR Admin"}

    def set_mode(self, mode):
        with patch.object(attendance, "_require_wfh_admin", return_value=self.admin):
            return attendance.update_wfh_liveness_settings(attendance.WfhLivenessSettingsPayload(liveness_mode=mode), "Bearer x")

    def test_head_turn_is_the_default(self):
        attendance.wfh_tracking_settings_collection.update_one({"_id": "organization"}, {"$unset": {"liveness_mode": ""}}, upsert=True)
        self.assertEqual(attendance._wfh_liveness_mode(), "head_turn")
        self.assertIn(attendance._wfh_attendance_liveness_actions(self.user_id)[0], {"turn_left", "turn_right"})

    def test_blink_mode_asks_for_a_blink(self):
        self.assertEqual(self.set_mode("blink"), {"liveness_mode": "blink"})
        with patch.object(attendance, "_require_wfh_admin", return_value=self.admin):
            self.assertEqual(attendance.get_wfh_liveness_settings("Bearer x"), {"liveness_mode": "blink"})
        self.assertEqual(attendance._wfh_attendance_liveness_actions(self.user_id), ["blink"])

    def test_a_tamper_incident_today_brings_back_the_head_turn(self):
        self.set_mode("blink")
        attendance.wfh_location_incidents_collection.insert_one({
            "user_id": self.user_id, "attendance_date": attendance.company_today().isoformat(),
            "incident_type": "mock_location", "status": "resolved", "incident_id": str(ObjectId()),
            "session_id": "s1",
        })
        self.assertIn(attendance._wfh_attendance_liveness_actions(self.user_id)[0], {"turn_left", "turn_right"})

    def test_a_geofence_incident_does_not(self):
        self.set_mode("blink")
        attendance.wfh_location_incidents_collection.insert_one({
            "user_id": self.user_id, "attendance_date": attendance.company_today().isoformat(),
            "incident_type": "geofence", "status": "active", "incident_id": str(ObjectId()), "session_id": "s2",
        })
        self.assertEqual(attendance._wfh_attendance_liveness_actions(self.user_id), ["blink"])

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(ValidationError):
            attendance.WfhLivenessSettingsPayload(liveness_mode="smile")

    def test_registration_always_uses_both_turns_and_blink_is_a_valid_verification(self):
        self.set_mode("blink")
        with (
            patch.object(attendance, "decode_frames", return_value=[b"f"] * 8),
            patch.object(attendance.wfh_face_templates_collection, "find_one", return_value={"template_encrypted": b"t"}),
            patch.object(attendance, "verify_face_templates", return_value={}) as verify,
        ):
            attendance._decode_and_verify_face(["f"] * 8, ["blink"], self.user_id)
        self.assertEqual(verify.call_args.args[2], ["blink"])


if __name__ == "__main__":
    unittest.main()

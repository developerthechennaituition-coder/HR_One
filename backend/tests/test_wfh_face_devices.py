import unittest
from contextlib import ExitStack
from unittest.mock import patch

from bson import ObjectId
from fastapi import HTTPException

from app import attendance, wfh_face_devices as devices
from app.wfh_face_devices import FaceDevicePayload, wfh_face_device_templates_collection


def _payload(platform="web-desktop"):
    return FaceDevicePayload(challenge_id="device-challenge-id-1234567890", frames=["frame"] * 10, client_platform=platform)


class FaceDeviceTests(unittest.TestCase):
    def setUp(self):
        self.user = {"_id": ObjectId(), "employee_id": "T-DEVICE", "name": "Test"}
        self.user_id = str(self.user["_id"])
        self.admin = {"_id": ObjectId(), "name": "HR", "role": "HR Admin"}
        devices.ensure_wfh_face_device_indexes()
        self.addCleanup(wfh_face_device_templates_collection.delete_many, {"user_id": self.user_id})
        self.addCleanup(attendance.wfh_face_templates_collection.delete_many, {"user_id": self.user_id})

    def add_primary(self, device_class="phone"):
        attendance.wfh_face_templates_collection.insert_one({
            "user_id": self.user_id, "template_encrypted": b"primary", "photo_encrypted": None, "device_class": device_class,
        })

    def register(self, platform="web-desktop"):
        with ExitStack() as stack:
            stack.enter_context(patch.object(attendance, "_consume_wfh_face_challenge", return_value={"actions": ["turn_left", "turn_right"]}))
            stack.enter_context(patch.object(attendance, "_decode_and_verify_face", return_value=[0.1] * 128))
            stack.enter_context(patch.object(devices, "template_distance", return_value=0.31))
            stack.enter_context(patch.object(devices, "encrypt_face_template", return_value=b"device-template"))
            stack.enter_context(patch.object(devices, "encrypt_face_photo", return_value=b"photo"))
            stack.enter_context(patch.object(devices, "decode_frames", return_value=[b"\xff\xd8frame"]))
            stack.enter_context(patch.object(devices, "_hr_admin_ids", return_value=[]))
            return devices._register(attendance, self.user, _payload(platform), {"stage": "eligibility"})

    def test_registration_is_pending_with_its_similarity(self):
        self.add_primary("phone")
        result = self.register("web-desktop")
        self.assertEqual(result, {"device_class": "laptop", "status": "pending", "id": result["id"]})
        record = wfh_face_device_templates_collection.find_one({"user_id": self.user_id})
        self.assertEqual(record["distance_to_primary"], 0.31)
        self.assertEqual(devices.similarity_label(record["distance_to_primary"]), "likely_same")
        # Pending templates are not used for verification.
        self.assertIsNone(devices.active_device_template(self.user_id, "laptop"))

    def test_needs_a_main_registration_and_a_different_device_type(self):
        with self.assertRaises(HTTPException):
            self.register("web-desktop")  # no main template yet
        self.add_primary("laptop")
        with self.assertRaises(HTTPException) as caught:
            self.register("web-desktop")
        self.assertIn("already registered on a laptop", caught.exception.detail)

    def test_only_one_open_registration_per_device_type(self):
        self.add_primary("phone")
        self.register("web-desktop")
        with self.assertRaises(HTTPException) as caught:
            self.register("web-desktop")
        self.assertIn("waiting for HR Admin approval", caught.exception.detail)

    def decide(self, action, remarks=None, admin=None):
        record = wfh_face_device_templates_collection.find_one({"user_id": self.user_id})
        with patch.object(attendance, "_require_wfh_admin", return_value=admin or self.admin), patch.object(devices, "_notify") as notify:
            result = devices.decide_face_device(str(record["_id"]), devices.FaceDeviceDecision(action=action, remarks=remarks), "Bearer x")
        return result, notify

    def test_approval_makes_the_template_active(self):
        self.add_primary("phone")
        self.register("web-desktop")
        result, notify = self.decide("approve")
        self.assertEqual(result["status"], "active")
        self.assertEqual(devices.active_device_template(self.user_id, "laptop"), b"device-template")
        self.assertIsNone(devices.active_device_template(self.user_id, "phone"))
        self.assertEqual(notify.call_args.args[0], self.user_id)
        with self.assertRaises(HTTPException):
            self.decide("approve")  # already decided

    def test_rejection_needs_remarks_and_allows_registering_again(self):
        self.add_primary("phone")
        self.register("web-desktop")
        with self.assertRaises(HTTPException):
            self.decide("reject")
        result, _ = self.decide("reject", "Photo is of someone else")
        self.assertEqual(result["status"], "rejected")
        self.register("web-desktop")  # a rejected one does not block a new attempt
        self.assertEqual(wfh_face_device_templates_collection.count_documents({"user_id": self.user_id}), 2)

    def test_hr_admin_cannot_approve_their_own(self):
        self.add_primary("phone")
        self.register("web-desktop")
        with self.assertRaises(HTTPException) as caught:
            self.decide("approve", admin={**self.user, "role": "HR Admin"})
        self.assertEqual(caught.exception.status_code, 403)

    def test_verification_adds_the_active_template_for_this_device_type_only(self):
        self.add_primary("phone")
        wfh_face_device_templates_collection.insert_one({"user_id": self.user_id, "device_class": "laptop", "status": "active", "template_encrypted": b"laptop"})
        with (
            patch.object(attendance, "decode_frames", return_value=[b"f"] * 8),
            patch.object(attendance, "verify_face_templates", return_value={}) as verify,
        ):
            attendance._decode_and_verify_face(["f"] * 8, ["turn_left"], self.user_id, None, "laptop")
            self.assertEqual([label for label, _ in verify.call_args.args[0]], ["device:laptop", "primary"])
            attendance._decode_and_verify_face(["f"] * 8, ["turn_left"], self.user_id, None, "phone")
            self.assertEqual([label for label, _ in verify.call_args.args[0]], ["primary"])
            attendance._decode_and_verify_face(["f"] * 8, ["turn_left"], self.user_id, None, None)
            self.assertEqual([label for label, _ in verify.call_args.args[0]], ["primary"])

    def test_face_reset_removes_device_templates(self):
        self.add_primary("phone")
        wfh_face_device_templates_collection.insert_one({"user_id": self.user_id, "device_class": "laptop", "status": "active"})
        with patch.object(attendance, "_require_wfh_admin"), patch.object(attendance.users_collection, "find_one", return_value={"_id": self.user["_id"]}):
            attendance.reset_wfh_employee_face(self.user_id, "Bearer x")
        self.assertEqual(wfh_face_device_templates_collection.count_documents({"user_id": self.user_id}), 0)

    def test_offer_goes_to_the_other_device_type_or_where_the_face_check_failed(self):
        from datetime import datetime, timedelta, timezone

        from app.wfh_face_attempts import wfh_face_attempts_collection

        self.addCleanup(wfh_face_attempts_collection.delete_many, {"user_id": self.user_id})
        self.assertEqual(devices.suggested_device_classes(self.user_id, "phone"), ["laptop"])
        self.assertEqual(devices.suggested_device_classes(self.user_id, None), [])  # older registration, no failures
        now = datetime.now(timezone.utc)
        for platform, stage, age in (("web-desktop", "face_match", 2), ("android-app", "liveness", 1), ("web-mobile", "face_match", 30)):
            wfh_face_attempts_collection.insert_one({
                "user_id": self.user_id, "attempt_id": f"a-{ObjectId()}", "result": "failed",
                "failed_stage": stage, "client_platform": platform, "started_at": now - timedelta(days=age),
            })
        # Laptop face-match failure 2 days ago counts; a liveness failure and a 30-day-old one do not.
        self.assertEqual(devices.suggested_device_classes(self.user_id, None), ["laptop"])

    def test_device_types(self):
        self.assertEqual(devices.device_class_for("android-app"), "phone")
        self.assertEqual(devices.device_class_for("web-mobile"), "phone")
        self.assertEqual(devices.device_class_for("web-desktop"), "laptop")
        self.assertIsNone(devices.device_class_for(None))


if __name__ == "__main__":
    unittest.main()

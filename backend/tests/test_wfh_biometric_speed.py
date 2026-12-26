"""Speed-related WFH biometric behaviour: identity sampling must stay secure.

The vision libraries are replaced with small fakes so these tests check the
frame selection and decision rules deterministically.
"""

import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from bson import ObjectId
from cryptography.fernet import Fernet

from app import attendance, wfh_biometrics
from app.attendance import WfhChallengePayload


def _frame(index: int) -> bytes:
    return bytes([index])


class _FakeFaceRecognition:
    """Each frame's image carries its index; identity comes from a table."""

    def __init__(self, identities):
        self.identities = identities
        self.encoded_frames: list[int] = []

    def load_image_file(self, stream):
        index = stream.read()[0]
        return np.full((48, 64, 3), index, dtype=np.uint8)

    def face_encodings(self, image, known_face_locations, num_jitters):
        index = int(image[0, 0, 0])
        self.encoded_frames.append(index)
        return [self.identities[index]]

    @staticmethod
    def face_distance(embeddings, expected):
        return np.linalg.norm(np.asarray(embeddings) - expected, axis=1)


def _fake_mediapipe(yaws, eyes=None):
    """eyes: optional per-frame eye openness (1.0 open, 0.2 nearly closed)."""
    def landmarks_for(yaw, openness=1.0):
        points = [SimpleNamespace(x=0.5, y=0.5, z=0.0) for _ in range(478)]
        points[33] = SimpleNamespace(x=0.4, y=0.45, z=0.0)
        points[263] = SimpleNamespace(x=0.6, y=0.45, z=0.0)
        # yaw = (nose.x - eye midpoint) / eye width, eye width = 0.2
        points[1] = SimpleNamespace(x=0.5 + yaw * 0.2, y=0.55, z=0.0)
        gap = 0.01 * openness
        for top, bottom in ((160, 144), (158, 153), (385, 380), (387, 373)):
            points[top] = SimpleNamespace(x=0.45, y=0.45 - gap, z=0.0)
            points[bottom] = SimpleNamespace(x=0.45, y=0.45 + gap, z=0.0)
        return SimpleNamespace(landmark=points)

    class FaceMesh:
        def __init__(self, **_kwargs):
            pass

        def process(self, image):
            index = int(image[0, 0, 0])
            openness = eyes[index] if eyes else 1.0
            return SimpleNamespace(multi_face_landmarks=[landmarks_for(yaws[index], openness)])

        def close(self):
            pass

    return SimpleNamespace(solutions=SimpleNamespace(face_mesh=SimpleNamespace(FaceMesh=FaceMesh)))


# The attendance capture: two frames looking straight, then a turn and return.
TURN_YAWS = [0.0, 0.0, 0.02, 0.09, 0.16, 0.18, 0.12, 0.05, 0.01, 0.0]
PEAK_FRAME = 5


class IdentitySamplingTests(unittest.TestCase):
    def setUp(self):
        self.employee = np.zeros(128)
        self.key = Fernet.generate_key()
        env = patch.dict("os.environ", {"WFH_TEMPLATE_ENCRYPTION_KEY": self.key.decode()})
        env.start()
        self.addCleanup(env.stop)
        self.template = Fernet(self.key).encrypt(json.dumps(self.employee.tolist()).encode())
        # The fakes tag each image with its frame index; exposure
        # normalization would alter those pixels, so it is skipped here.
        skip_normalize = patch("PIL.ImageOps.autocontrast", side_effect=ValueError)
        skip_normalize.start()
        self.addCleanup(skip_normalize.stop)

    def run_verification(self, identities, yaws=TURN_YAWS):
        fake = _FakeFaceRecognition(identities)
        with patch.object(wfh_biometrics, "_vision_modules", return_value=(fake, _fake_mediapipe(yaws), np)):
            wfh_biometrics.verify_face_template(
                self.template, [_frame(i) for i in range(len(yaws))], ["turn_left"]
            )
        return fake

    def test_attendance_encodes_a_sample_that_includes_the_head_turn(self):
        identities = [self.employee + 0.01 for _ in TURN_YAWS]
        fake = self.run_verification(identities)
        self.assertIn(PEAK_FRAME, fake.encoded_frames)
        self.assertIn(0, fake.encoded_frames)
        self.assertIn(len(TURN_YAWS) - 1, fake.encoded_frames)
        self.assertLessEqual(len(fake.encoded_frames), wfh_biometrics.IDENTITY_SAMPLE_FRAMES + 1)

    def test_different_face_during_the_head_turn_is_rejected(self):
        # A photo of the employee for most frames, someone else turning:
        # the median matches, but the turning face does not.
        identities = [self.employee + 0.01 for _ in TURN_YAWS]
        identities[PEAK_FRAME] = self.employee + 0.08  # distance ~0.9
        with self.assertRaisesRegex(ValueError, "Face verification failed"):
            self.run_verification(identities)

    def test_another_person_is_rejected(self):
        identities = [self.employee + 0.06 for _ in TURN_YAWS]  # distance ~0.68
        with self.assertRaisesRegex(ValueError, "Face verification failed"):
            self.run_verification(identities)

    def test_liveness_still_required(self):
        identities = [self.employee for _ in TURN_YAWS]
        with self.assertRaisesRegex(ValueError, "Head-turn check failed"):
            self.run_verification(identities, yaws=[0.0] * len(TURN_YAWS))

    def test_turn_not_seen_says_so(self):
        identities = [self.employee for _ in TURN_YAWS]
        with self.assertRaises(wfh_biometrics.FaceCheckError) as caught:
            self.run_verification(identities, yaws=[0.0] * len(TURN_YAWS))
        self.assertEqual(caught.exception.stage, "liveness")
        self.assertEqual(caught.exception.metrics["liveness_issue"], "no_turn")
        self.assertIn("did not see your head turn", str(caught.exception))

    def test_turn_without_looking_back_says_so(self):
        identities = [self.employee for _ in TURN_YAWS]
        still_turned = [0.0, 0.0, 0.02, 0.09, 0.16, 0.18, 0.18, 0.18, 0.18, 0.18]
        with self.assertRaises(wfh_biometrics.FaceCheckError) as caught:
            self.run_verification(identities, yaws=still_turned)
        self.assertEqual(caught.exception.metrics["liveness_issue"], "not_returned")
        self.assertIn("were not facing the camera again", str(caught.exception))

    def test_turn_to_either_side_still_passes(self):
        identities = [self.employee + 0.01 for _ in TURN_YAWS]
        self.run_verification(identities, yaws=[-value for value in TURN_YAWS])

    def test_worst_frame_failure_explains_the_turning_frame(self):
        identities = [self.employee + 0.01 for _ in TURN_YAWS]
        identities[PEAK_FRAME] = self.employee + 0.08
        with self.assertRaises(wfh_biometrics.FaceCheckError) as caught:
            self.run_verification(identities)
        self.assertEqual(caught.exception.stage, "face_match")
        self.assertIn("but not while turning", str(caught.exception))
        self.assertGreater(caught.exception.metrics["worst_distance"], 0.6)

    def test_poor_overall_match_explains_lighting_and_reregistration(self):
        identities = [self.employee + 0.06 for _ in TURN_YAWS]
        with self.assertRaises(wfh_biometrics.FaceCheckError) as caught:
            self.run_verification(identities)
        self.assertIn("did not clearly match your registered face", str(caught.exception))

    def run_multi(self, identities, templates):
        fake = _FakeFaceRecognition(identities)
        with patch.object(wfh_biometrics, "_vision_modules", return_value=(fake, _fake_mediapipe(TURN_YAWS), np)):
            return wfh_biometrics.verify_face_templates(
                templates, [_frame(i) for i in range(len(TURN_YAWS))], ["turn_left"]
            )

    def encrypted(self, vector):
        return Fernet(self.key).encrypt(json.dumps(vector.tolist()).encode())

    def test_device_template_matches_when_the_main_one_does_not(self):
        laptop_face = self.employee + 0.06  # ~0.68 from the main template
        identities = [laptop_face + 0.001 for _ in TURN_YAWS]
        with self.assertRaises(wfh_biometrics.FaceCheckError):
            self.run_multi(identities, [("primary", self.template)])
        metrics = self.run_multi(identities, [("device:laptop", self.encrypted(laptop_face)), ("primary", self.template)])
        self.assertEqual(metrics["template"], "device:laptop")
        self.assertEqual(metrics["templates_checked"], 2)

    def test_a_second_template_does_not_let_a_stranger_in(self):
        stranger = [self.employee + 0.07 for _ in TURN_YAWS]
        other = self.encrypted(self.employee - 0.07)
        with self.assertRaises(wfh_biometrics.FaceCheckError) as caught:
            self.run_multi(stranger, [("device:phone", other), ("primary", self.template)])
        self.assertEqual(caught.exception.metrics["templates_checked"], 2)

    def test_template_distance_is_symmetric_and_zero_for_the_same_face(self):
        self.assertAlmostEqual(wfh_biometrics.template_distance(self.template, self.template), 0.0)
        other = self.encrypted(self.employee + 0.01)
        self.assertAlmostEqual(
            wfh_biometrics.template_distance(self.template, other),
            wfh_biometrics.template_distance(other, self.template),
        )

    def run_blink(self, identities, eyes):
        fake = _FakeFaceRecognition(identities)
        yaws = [0.0] * len(eyes)
        with patch.object(wfh_biometrics, "_vision_modules", return_value=(fake, _fake_mediapipe(yaws, eyes), np)):
            wfh_biometrics.verify_face_template(self.template, [_frame(i) for i in range(len(eyes))], ["blink"])
        return fake

    def test_blink_challenge_passes_and_skips_the_closed_eye_frame_for_identity(self):
        eyes = [1.0, 1.0, 1.0, 1.0, 0.2, 1.0, 1.0, 1.0, 1.0, 1.0]
        identities = [self.employee + 0.01 for _ in eyes]
        identities[4] = self.employee + 0.08  # a closed-eye embedding is further away
        fake = self.run_blink(identities, eyes)
        self.assertNotIn(4, fake.encoded_frames)

    def test_blink_challenge_without_a_blink_fails_clearly(self):
        eyes = [1.0] * 10
        with self.assertRaises(wfh_biometrics.FaceCheckError) as caught:
            self.run_blink([self.employee for _ in eyes], eyes)
        self.assertEqual(caught.exception.stage, "liveness")
        self.assertEqual(caught.exception.metrics["liveness_issue"], "no_blink")

    def test_blink_does_not_replace_a_head_turn_challenge(self):
        eyes = [1.0, 1.0, 1.0, 1.0, 0.2, 1.0, 1.0, 1.0, 1.0, 1.0]
        fake = _FakeFaceRecognition([self.employee for _ in eyes])
        with patch.object(wfh_biometrics, "_vision_modules", return_value=(fake, _fake_mediapipe([0.0] * 10, eyes), np)):
            with self.assertRaisesRegex(wfh_biometrics.FaceCheckError, "Head-turn check failed"):
                wfh_biometrics.verify_face_template(self.template, [_frame(i) for i in range(10)], ["turn_left"])

    def test_frames_without_a_face_still_need_eight_observations(self):
        identities = [self.employee for _ in TURN_YAWS]
        fake = _FakeFaceRecognition(identities)
        mesh = _fake_mediapipe(TURN_YAWS)
        original = mesh.solutions.face_mesh.FaceMesh

        class FaceMeshMissingThree(original):
            def process(self, image):
                if int(image[0, 0, 0]) in {2, 6, 8}:
                    return SimpleNamespace(multi_face_landmarks=None)
                return super().process(image)

        mesh.solutions.face_mesh.FaceMesh = FaceMeshMissingThree
        with patch.object(wfh_biometrics, "_vision_modules", return_value=(fake, mesh, np)):
            with self.assertRaisesRegex(ValueError, "enough camera frames"):
                wfh_biometrics.verify_face_template(
                    self.template, [_frame(i) for i in range(len(TURN_YAWS))], ["turn_left"]
                )

    def test_registration_template_uses_every_frame(self):
        yaws = [0.0, 0.1, 0.16, 0.05, 0.0, 0.0, -0.1, -0.16, -0.05, 0.0]
        fake = _FakeFaceRecognition([self.employee for _ in yaws])
        with patch.object(wfh_biometrics, "_vision_modules", return_value=(fake, _fake_mediapipe(yaws), np)):
            wfh_biometrics.create_face_template([_frame(i) for i in range(len(yaws))], ["turn_left", "turn_right"])
        self.assertEqual(sorted(fake.encoded_frames), list(range(len(yaws))))


class LivenessReturnTests(unittest.TestCase):
    def test_return_to_centre_is_judged_the_same_for_both_directions(self):
        # The second-to-last frame is still turned, the last frame is back.
        for sign in (1, -1):
            yaws = [0.0, 0.0, 0.0] + [sign * value for value in (0.08, 0.16, 0.18, 0.15)] + [0.0]
            with self.subTest(direction=sign):
                wfh_biometrics._verify_liveness([(0.3, yaw) for yaw in yaws], ["turn_left"])

    def test_head_that_never_returns_fails(self):
        yaws = [0.0, 0.0, 0.0, 0.08, 0.16, 0.18, 0.18, 0.18]
        with self.assertRaisesRegex(ValueError, "Head-turn check failed"):
            wfh_biometrics._verify_liveness([(0.3, yaw) for yaw in yaws], ["turn_right"])


class ChallengeLocationTests(unittest.TestCase):
    def test_attendance_challenge_returns_location_and_replaces_older_challenges(self):
        user = {"_id": ObjectId()}
        payload = WfhChallengePayload(
            purpose="check_in", latitude=0, longitude=0, accuracy_m=10,
            location_timestamp=datetime.now(timezone.utc).timestamp() * 1000,
        )
        collection = MagicMock()
        with (
            patch.object(attendance, "WFH_ATTENDANCE_ENABLED", True),
            patch.object(attendance, "_require_wfh_employee", return_value=user),
            patch.object(attendance, "_assert_wfh_email_scope"),
            patch.object(attendance, "_assert_wfh_action_allowed"),
            patch.object(attendance, "_face_is_registered", return_value=True),
            patch.object(attendance, "_validate_wfh_location", return_value=(12.34, 100, "Home", 0.0, 0.0, "loc-1")),
            patch.object(attendance, "wfh_liveness_challenges_collection", collection),
        ):
            result = attendance.create_wfh_face_challenge(payload)

        self.assertEqual(result["distance_meters"], 12.3)
        self.assertEqual(result["allowed_radius"], 100)
        collection.delete_many.assert_called_once_with({"user_id": str(user["_id"]), "purpose": "check_in"})
        collection.insert_one.assert_called_once()

    def test_registration_challenge_has_no_location_fields(self):
        user = {"_id": ObjectId()}
        collection = MagicMock()
        with (
            patch.object(attendance, "_require_wfh_employee", return_value=user),
            patch.object(attendance, "_assert_wfh_email_scope"),
            patch.object(attendance, "_face_is_registered", return_value=False),
            patch.object(attendance, "wfh_liveness_challenges_collection", collection),
        ):
            result = attendance.create_wfh_face_challenge(WfhChallengePayload(purpose="register"))
        self.assertNotIn("distance_meters", result)
        self.assertEqual(len(result["actions"]), 2)


if __name__ == "__main__":
    unittest.main()

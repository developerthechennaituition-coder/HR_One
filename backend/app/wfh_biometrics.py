"""Local face matching and challenge-response liveness helpers for WFH attendance."""

from __future__ import annotations

import io
import json
import logging
import math
import os
import time
import warnings
from typing import Any

logger = logging.getLogger(__name__)


MAX_FRAME_BYTES = 180_000
MIN_LIVE_FRAMES = 8
MAX_LIVE_FRAMES = 16
DEFAULT_FACE_MATCH_TOLERANCE = 0.48
# dlib's face embedding is ~90% of verification time (about 0.3 s a frame on
# a typical CPU), while the MediaPipe landmarks used for liveness are cheap.
# Liveness is therefore measured on every frame, and identity on a spread of
# frames that always includes the head-turn peak, so the moving face itself
# must be the registered employee.
IDENTITY_SAMPLE_FRAMES = 4
# Every sampled frame must also be within dlib's standard same-person bound.
# The median alone would let a minority of frames show a different face.
FACE_FRAME_MAX_DISTANCE = 0.6


class FaceCheckError(ValueError):
    """A face check failure that says which step failed.

    It is still a ValueError, so callers that only show the message keep
    working. ``stage`` and ``metrics`` (match distances only, never biometric
    data) let attendance record why an attempt failed.
    """

    def __init__(self, message: str, stage: str, metrics: dict[str, Any] | None = None):
        super().__init__(message)
        self.stage = stage
        self.metrics = metrics or {}


def _configured_face_match_tolerance() -> float:
    configured = os.getenv(
        "WFH_FACE_MATCH_TOLERANCE",
        str(DEFAULT_FACE_MATCH_TOLERANCE),
    )
    try:
        tolerance = float(configured)
    except ValueError as exc:
        raise RuntimeError(
            "WFH_FACE_MATCH_TOLERANCE must be greater than 0 and no more than 0.48."
        ) from exc
    if (
        not math.isfinite(tolerance)
        or tolerance <= 0
        or tolerance > DEFAULT_FACE_MATCH_TOLERANCE
    ):
        raise RuntimeError(
            "WFH_FACE_MATCH_TOLERANCE must be greater than 0 and no more than 0.48."
        )
    return tolerance


FACE_MATCH_TOLERANCE = _configured_face_match_tolerance()


def decode_frames(encoded_frames: list[str]) -> list[bytes]:
    import base64
    import binascii

    if not MIN_LIVE_FRAMES <= len(encoded_frames) <= MAX_LIVE_FRAMES:
        raise FaceCheckError("Capture must contain between 8 and 16 camera frames.", "capture")

    frames = []
    for encoded in encoded_frames:
        value = encoded.split(",", 1)[-1]
        try:
            frame = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise FaceCheckError("A camera frame could not be read. Please try again.", "capture") from exc
        if not frame or len(frame) > MAX_FRAME_BYTES:
            raise FaceCheckError("Camera frame size is invalid. Please try again.", "capture")
        frames.append(frame)
    return frames


def _vision_modules() -> tuple[Any, Any, Any]:
    try:
        with warnings.catch_warnings():
            # face_recognition_models still imports the deprecated pkg_resources
            # API. It works with the pinned setuptools (<81, see requirements.txt).
            warnings.filterwarnings(
                "ignore",
                message="pkg_resources is deprecated",
                category=UserWarning,
            )
            import face_recognition
        import mediapipe as mp
        import numpy as np
    except ImportError as exc:
        raise RuntimeError(
            "Local face verification is not installed. Install the WFH biometric dependencies."
        ) from exc
    return face_recognition, mp, np


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError(
            "Local face-template encryption is not installed."
        ) from exc

    try:
        key = os.getenv("WFH_TEMPLATE_ENCRYPTION_KEY", "").encode("ascii")
    except UnicodeEncodeError as exc:
        raise RuntimeError(
            "WFH_TEMPLATE_ENCRYPTION_KEY must be a valid Fernet key."
        ) from exc
    if not key:
        raise RuntimeError("WFH_TEMPLATE_ENCRYPTION_KEY is not configured.")
    try:
        return Fernet(key)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "WFH_TEMPLATE_ENCRYPTION_KEY must be a valid Fernet key."
        ) from exc


def _eye_ratio(landmarks: Any, points: tuple[int, ...], np: Any) -> float:
    first, upper_a, upper_b, last, lower_b, lower_a = points
    width = np.linalg.norm(
        np.array(landmarks[first][:2]) - np.array(landmarks[last][:2])
    )
    if width <= 0:
        return 0.0
    vertical_a = np.linalg.norm(
        np.array(landmarks[upper_a][:2]) - np.array(landmarks[lower_a][:2])
    )
    vertical_b = np.linalg.norm(
        np.array(landmarks[upper_b][:2]) - np.array(landmarks[lower_b][:2])
    )
    return float((vertical_a + vertical_b) / (2 * width))


def _frame_observations(
    frames: list[bytes],
    identity_sample: int | None = None,
) -> tuple[list[Any], list[float]]:
    """Return face embeddings and per-frame (blink, yaw) liveness observations.

    Landmarks are read for every frame. Embeddings are computed for every
    frame when ``identity_sample`` is None (registration, where the template
    quality matters), otherwise for that many frames spread across the
    capture plus the frame with the largest head turn.
    """
    face_recognition, mp, np = _vision_modules()
    face_mesh = mp.solutions.face_mesh.FaceMesh(
        static_image_mode=True,
        max_num_faces=2,
        refine_landmarks=True,
        min_detection_confidence=0.5,
    )
    faces: list[tuple[Any, tuple[int, int, int, int]]] = []
    yaw_values: list[float] = []
    blink_values: list[float] = []

    try:
        for frame_bytes in frames:
            try:
                image = face_recognition.load_image_file(io.BytesIO(frame_bytes))
            except (OSError, ValueError) as exc:
                raise FaceCheckError(
                    "A camera frame could not be read. Please try again.", "capture"
                ) from exc

            # Normalize exposure/contrast before landmark and embedding extraction.
            # This improves robustness to dim indoor webcams without relaxing the
            # server-side identity threshold or liveness requirements.
            try:
                from PIL import Image, ImageEnhance, ImageOps
                normalized = ImageOps.autocontrast(Image.fromarray(image), cutoff=1)
                normalized = ImageEnhance.Brightness(normalized).enhance(1.12)
                normalized = ImageEnhance.Contrast(normalized).enhance(1.10)
                image = np.asarray(normalized.convert("RGB"))
            except (ImportError, OSError, ValueError):
                pass

            result = face_mesh.process(image)
            if not result.multi_face_landmarks:
                continue
            if len(result.multi_face_landmarks) != 1:
                raise FaceCheckError(
                    "Keep only one face in view during camera verification.", "multiple_faces"
                )

            landmarks = [
                (item.x, item.y, item.z)
                for item in result.multi_face_landmarks[0].landmark
            ]
            height, width = image.shape[:2]
            x_values = [point[0] * width for point in landmarks]
            y_values = [point[1] * height for point in landmarks]
            left, right = min(x_values), max(x_values)
            top, bottom = min(y_values), max(y_values)
            padding = int(max(right - left, bottom - top) * 0.12)
            # MediaPipe has already located exactly one face. Reuse its bounds
            # instead of running a second full-frame HOG detector.
            location = (
                max(0, int(top) - padding),
                min(width, int(right) + padding),
                min(height, int(bottom) + padding),
                max(0, int(left) - padding),
            )

            eye_midpoint = (landmarks[33][0] + landmarks[263][0]) / 2
            eye_width = abs(landmarks[33][0] - landmarks[263][0])
            if eye_width <= 0:
                raise FaceCheckError("Face liveness could not be verified. Please try again.", "liveness")
            eye_left = _eye_ratio(landmarks, (33, 160, 158, 133, 153, 144), np)
            eye_right = _eye_ratio(landmarks, (362, 385, 387, 263, 373, 380), np)

            faces.append((image, location))
            blink_values.append((eye_left + eye_right) / 2)
            yaw_values.append((landmarks[1][0] - eye_midpoint) / eye_width)
    finally:
        face_mesh.close()

    if len(faces) < MIN_LIVE_FRAMES:
        raise FaceCheckError(
            "Face verification could not read enough camera frames: your face was not visible in enough of the photos. "
            "Hold the device at eye level, keep your whole face inside the frame while you turn, and make sure the room is well lit.",
            "face_not_detected",
            {"frames": len(frames), "face_frames": len(faces)},
        )

    if identity_sample is None or identity_sample >= len(faces):
        selected = list(range(len(faces)))
    else:
        # Closed eyes change the face embedding; compare frames with open
        # eyes (a blink challenge always includes a closed-eye frame).
        open_eyes = sorted(blink_values)[len(blink_values) // 2] * 0.85
        candidates = [index for index, ratio in enumerate(blink_values) if ratio >= open_eyes]
        if len(candidates) < identity_sample:
            candidates = list(range(len(faces)))
        last = len(candidates) - 1
        spread = {
            candidates[round(position * last / (identity_sample - 1))]
            for position in range(identity_sample)
        }
        centre = sorted(yaw_values)[len(yaw_values) // 2]
        peak = max(candidates, key=lambda index: abs(yaw_values[index] - centre))
        selected = sorted(spread | {peak})

    embeddings: list[Any] = []
    for index in selected:
        image, location = faces[index]
        encodings = face_recognition.face_encodings(
            image,
            known_face_locations=[location],
            num_jitters=1,
        )
        if len(encodings) == 1:
            embeddings.append(encodings[0])
    minimum_embeddings = MIN_LIVE_FRAMES if identity_sample is None else min(len(selected), 3)
    if len(embeddings) < minimum_embeddings:
        raise FaceCheckError(
            "Face verification could not read enough camera frames. "
            "Move to even front-facing light, keep your face within the camera frame, and try again.",
            "face_not_detected",
            {"frames": len(frames), "face_frames": len(faces), "samples": len(embeddings)},
        )

    return embeddings, list(zip(blink_values, yaw_values))


def _returned_to_centre(yaws: list[float], baseline: float) -> bool:
    """True when the head is back near its starting position at the end.

    Either of the last two frames may show the return. The previous check
    took the larger *signed* value of the two, so a turn in one direction had
    to be back in both frames while the other direction needed only one. That
    made one of the two challenges fail far more often, depending on whether
    the camera mirrors the picture.
    """
    return min(abs(float(value) - baseline) for value in yaws[-2:]) <= 0.14


def _verify_liveness(observations: list[Any], actions: list[str]) -> None:
    """Validate the exact server-issued action set for registration or attendance."""
    if actions not in (
        ["turn_left"], ["turn_right"], ["blink"],
        ["turn_left", "turn_right"], ["turn_right", "turn_left"],
    ):
        raise FaceCheckError("The camera liveness challenge is invalid.", "liveness")

    if len(observations) < MIN_LIVE_FRAMES:
        raise FaceCheckError("Keep your face visible and retry the camera check.", "liveness")

    blinks = [float(item[0]) for item in observations]
    yaws = [float(item[1]) for item in observations]
    baseline = float(sorted(yaws[: max(2, min(3, len(yaws) // 3))])[len(yaws[: max(2, min(3, len(yaws) // 3))]) // 2])

    def detected_blink() -> bool:
        open_ratio = float(sorted(blinks)[len(blinks) // 2])
        closed_threshold = open_ratio * 0.78
        open_threshold = open_ratio * 0.90
        return any(
            ratio < closed_threshold
            and any(value >= open_threshold for value in blinks[:index])
            and any(value >= open_threshold for value in blinks[index + 1:])
            for index, ratio in enumerate(blinks)
        )

    if "blink" in actions and not detected_blink():
        raise FaceCheckError(
            "Blink check failed: HRMS did not see you blink. Look straight at the camera, "
            "then close your eyes fully for a moment and open them again.",
            "liveness",
            {"liveness_issue": "no_blink"},
        )

    if len(actions) == 2:
        deviations = [value - baseline for value in yaws]
        positive = any(value >= 0.055 for value in deviations)
        negative = any(value <= -0.055 for value in deviations)
        returned = _returned_to_centre(yaws, baseline)
        if not (positive and negative and returned):
            raise FaceCheckError("Registration needs both head turns. Turn left and right as prompted, returning to the centre each time.", "liveness")

    if len(actions) == 1 and actions[0] != "blink":
        # Camera mirroring differs by device/browser, so a turn to either side
        # is accepted for a single turn. Registration (above) needs both.
        deviations = [value - baseline for value in yaws]
        turned = any(abs(value) >= 0.055 for value in deviations)
        if not turned:
            raise FaceCheckError(
                "Head-turn check failed: HRMS did not see your head turn. When the prompt appears, "
                "turn your head clearly to the side (about a quarter turn), then look straight at the camera again.",
                "liveness",
                {"liveness_issue": "no_turn"},
            )
        if not _returned_to_centre(yaws, baseline):
            raise FaceCheckError(
                "Head-turn check failed: you turned, but were not facing the camera again when the capture ended. "
                "Turn, then look straight back at the camera straight away and hold still until the countdown ends.",
                "liveness",
                {"liveness_issue": "not_returned"},
            )



def create_face_template(frames: list[bytes], actions: list[str]) -> list[float]:
    _, _, np = _vision_modules()
    embeddings, observations = _frame_observations(frames)
    _verify_liveness(observations, actions)
    template = np.mean(np.asarray(embeddings), axis=0)
    if not all(math.isfinite(float(value)) for value in template):
        raise ValueError("Face registration failed. Please try again.")
    return np.asarray(template, dtype=float).tolist()


def _decrypt_template(encrypted_template: bytes) -> list[float]:
    try:
        from cryptography.fernet import InvalidToken
    except ImportError as exc:
        raise RuntimeError(
            "Local face-template encryption is not installed."
        ) from exc
    try:
        stored = json.loads(_fernet().decrypt(encrypted_template).decode("utf-8"))
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("The registered face template could not be decrypted.") from exc
    if not isinstance(stored, list) or len(stored) != 128:
        raise RuntimeError("The registered face template is invalid.")
    if not all(
        isinstance(value, (int, float)) and math.isfinite(value)
        for value in stored
    ):
        raise RuntimeError("The registered face template is invalid.")
    return stored


def template_distance(first: bytes | list[float], second: bytes | list[float]) -> float:
    """Distance between two face templates (same scale as the match limits:
    under 0.48 is very likely the same person, over 0.6 likely not)."""
    a = _decrypt_template(first) if isinstance(first, (bytes, bytearray)) else first
    b = _decrypt_template(second) if isinstance(second, (bytes, bytearray)) else second
    return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


def verify_face_template(
    encrypted_template: bytes,
    frames: list[bytes],
    actions: list[str],
) -> dict[str, Any]:
    """Raise FaceCheckError on failure; return match metrics on success."""
    return verify_face_templates([("primary", encrypted_template)], frames, actions)


def verify_face_templates(
    templates: list[tuple[str, bytes]],
    frames: list[bytes],
    actions: list[str],
) -> dict[str, Any]:
    """Verify liveness once and the face against each (label, template).

    Passes when any template passes both limits (median and worst frame),
    so an employee with a phone and a laptop template is matched against the
    one closest to this camera. The frames are processed once; comparing
    against a second template costs microseconds. Raises FaceCheckError on
    failure; returns metrics of the matching (or closest) template.
    """
    if not templates:
        raise RuntimeError("No registered face template was provided.")
    face_recognition, _, np = _vision_modules()
    stored = [(label, _decrypt_template(encrypted)) for label, encrypted in templates]

    started = time.perf_counter()
    embeddings, observations = _frame_observations(frames, IDENTITY_SAMPLE_FRAMES)
    try:
        _verify_liveness(observations, actions)
    except FaceCheckError as exc:
        logger.info(
            "WFH face verification failed at liveness in %.0f ms (%d frames): %s",
            (time.perf_counter() - started) * 1000,
            len(frames),
            exc,
        )
        raise

    results = []
    for label, template in stored:
        distances = face_recognition.face_distance(embeddings, np.asarray(template, dtype=float))
        median_distance = float(np.median(distances)) if len(distances) else float("inf")
        worst_distance = float(np.max(distances)) if len(distances) else float("inf")
        passed = median_distance <= FACE_MATCH_TOLERANCE and worst_distance <= FACE_FRAME_MAX_DISTANCE
        results.append((passed, median_distance, worst_distance, label))
    # The passing template, else the closest one (lowest median).
    passed, median_distance, worst_distance, label = min(results, key=lambda item: (not item[0], item[1]))
    # Distances only (no biometric data), so the thresholds can be checked
    # against real check-ins: the worst frame is usually the head-turn frame.
    logger.info(
        "WFH face verification %s in %.0f ms (%d frames, %d samples, median %.3f/%.2f, worst %.3f/%.2f). template=%s of %d",
        "passed" if passed else "failed",
        (time.perf_counter() - started) * 1000,
        len(frames),
        len(embeddings),
        median_distance,
        FACE_MATCH_TOLERANCE,
        worst_distance,
        FACE_FRAME_MAX_DISTANCE,
        label,
        len(stored),
    )
    metrics = {
        "median_distance": round(median_distance, 4) if math.isfinite(median_distance) else None,
        "worst_distance": round(worst_distance, 4) if math.isfinite(worst_distance) else None,
        "median_limit": FACE_MATCH_TOLERANCE,
        "worst_limit": FACE_FRAME_MAX_DISTANCE,
        "frames": len(frames),
        "samples": len(embeddings),
        "duration_ms": round((time.perf_counter() - started) * 1000),
        "template": label,
        "templates_checked": len(stored),
    }
    if not passed:
        if median_distance <= FACE_MATCH_TOLERANCE:
            # Matched when facing the camera; the head-turned frame did not.
            message = (
                "Face verification failed: your face matched while looking straight, but not while turning. "
                "Turn your head slowly and only about a quarter turn, and keep your whole face inside the frame."
            )
        else:
            message = (
                "Face verification failed: your face did not clearly match your registered face. "
                "Face a light (a window or lamp in front of you, not behind), hold the device at eye level about "
                "an arm's length away, and remove a mask or tinted glasses. If this keeps happening on this "
                "device, register your face for this device on the WFH Attendance page (HR Admin approves it)."
            )
        raise FaceCheckError(message, "face_match", metrics)
    return metrics


def warm_up() -> None:
    """Load the face models before the first check-in instead of during it.

    Importing face_recognition/MediaPipe and the first inference take about
    two seconds. Running them once at server start removes that delay from
    the first employee who checks in after a restart.
    """
    started = time.perf_counter()
    try:
        face_recognition, mp, np = _vision_modules()
        blank = np.zeros((160, 160, 3), dtype=np.uint8)
        with mp.solutions.face_mesh.FaceMesh(static_image_mode=True, max_num_faces=1, refine_landmarks=True) as mesh:
            mesh.process(blank)
        face_recognition.face_encodings(blank, known_face_locations=[(5, 155, 155, 5)], num_jitters=1)
    except Exception:  # noqa: BLE001 - warm-up is best effort; requests report real errors
        logger.warning("WFH biometric warm-up skipped.", exc_info=True)
        return
    logger.info("WFH biometric models warmed up in %.0f ms.", (time.perf_counter() - started) * 1000)


def encrypt_face_template(template: list[float]) -> bytes:
    return _fernet().encrypt(json.dumps(template).encode("utf-8"))


def encrypt_face_photo(photo_bytes: bytes) -> bytes:
    """Encrypt a retained registration photograph with the existing biometric key."""
    if not photo_bytes or len(photo_bytes) > MAX_FRAME_BYTES:
        raise ValueError("Face photograph size is invalid.")
    return _fernet().encrypt(photo_bytes)


def decrypt_face_photo(encrypted_photo: bytes) -> bytes:
    """Decrypt a retained registration photograph for authorized server-side use."""
    try:
        from cryptography.fernet import InvalidToken
    except ImportError as exc:
        raise RuntimeError(
            "Local face-template encryption is not installed."
        ) from exc
    try:
        photo = _fernet().decrypt(encrypted_photo)
    except (InvalidToken, TypeError, ValueError) as exc:
        raise RuntimeError("The registered face photograph could not be decrypted.") from exc
    if not photo or len(photo) > MAX_FRAME_BYTES:
        raise RuntimeError("The registered face photograph is invalid.")
    return photo

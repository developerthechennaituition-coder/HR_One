// Live on-camera guidance for WFH face verification.
//
// Runs MediaPipe's face landmarker on the device, on the live camera picture,
// so the employee is told what to fix (distance, centring, light) before any
// frame is taken, and the head turn is followed as it happens instead of on a
// fixed timer. Nothing here is a security check: the server verifies
// liveness and identity on the frames sent, exactly as before.
//
// The runtime (about 3–4 MB to download) loads only when verification starts
// and is cached by the browser afterwards. If it cannot load, the caller uses
// the timed capture instead.

import {
  BASELINE_FRAMES,
  blinkProgress,
  eyeRatioFromLandmarks,
  FINAL_FRAMES,
  MAX_FRAMES,
  MIN_FRAMES,
  faceBox,
  median,
  positionIssue,
  selectFrames,
  turnProgress,
  yawFromLandmarks,
} from "./faceGuideLogic.js";

const POSITION_TIMEOUT_MS = 12000;
const TURN_WAIT_MS = 9000; // give up waiting for a turn after this
const RETURN_WAIT_MS = 5000; // ... or for the look back after the turn
const TURN_HINT_AFTER_MS = 3000;
const GRAB_INTERVAL_MS = 220;
const ANALYZE_INTERVAL_MS = 70;
const MAX_BUFFERED_FRAMES = 60;
const REGISTRATION_MAX_FRAMES = 14;
const BLINK_WAIT_MS = 8000;
const BLINK_HINT_AFTER_MS = 3000;
// A blink lasts about a tenth of a second: watch faster than for a turn.
const BLINK_ANALYZE_INTERVAL_MS = 25;

let loading = null;

export function loadFaceGuide() {
  if (!loading) {
    loading = (async () => {
      const { FaceLandmarker, FilesetResolver } = await import("@mediapipe/tasks-vision");
      const base = (import.meta.env.BASE_URL || "/").replace(/\/?$/, "/");
      const fileset = await FilesetResolver.forVisionTasks(`${base}mediapipe/wasm`);
      return FaceLandmarker.createFromOptions(fileset, {
        baseOptions: {
          modelAssetPath: `${base}mediapipe/face_landmarker.task`,
          // CPU is predictable across phones and WebViews; a 640×480 frame
          // takes a few tens of milliseconds.
          delegate: "CPU",
        },
        runningMode: "VIDEO",
        numFaces: 2,
      });
    })().catch((error) => {
      loading = null; // allow a later retry
      throw error;
    });
  }
  return loading;
}

const sleep = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

class CameraStoppedError extends Error {
  constructor() {
    super("The camera stopped during face verification. Keep HRMS open and retry.");
    this.code = "camera_stopped";
  }
}

const luminance = (data) => {
  let total = 0;
  for (let index = 0; index < data.length; index += 4) {
    total += 0.299 * data[index] + 0.587 * data[index + 1] + 0.114 * data[index + 2];
  }
  return total / (data.length / 4);
};

/**
 * Guide the employee through the face capture and return the JPEG frames to
 * send (8–14, in capture order).
 *
 * actions: the server's challenge: ["turn_left"], ["turn_right"] or ["blink"]
 * for attendance, both turns for registration.
 * onGuide({ stage, tone, message }): called whenever the instruction changes.
 * stage is "position", "straight", "turn", "return" or "done"; tone is "ok",
 * "warn" or "info".
 */
export async function guidedCapture(landmarker, video, actions, { onGuide } = {}) {
  const isBlink = Array.isArray(actions) && actions.length === 1 && actions[0] === "blink";
  const valid = isBlink || (Array.isArray(actions) && actions.length >= 1 && actions.length <= 2 &&
    actions.every((action) => action === "turn_left" || action === "turn_right"));
  if (!valid) throw new Error("Unsupported face challenge.");

  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  const probe = document.createElement("canvas");
  probe.width = 32;
  probe.height = 24;
  const probeContext = probe.getContext("2d", { willReadFrequently: true });
  const faceProbe = document.createElement("canvas");
  faceProbe.width = 16;
  faceProbe.height = 16;
  const faceProbeContext = faceProbe.getContext("2d", { willReadFrequently: true });
  if (!context || !probeContext || !faceProbeContext) throw new Error("Canvas unavailable.");

  let lastGuide = "";
  const guide = (stage, tone, message) => {
    const key = `${stage}|${tone}|${message}`;
    if (key === lastGuide) return;
    lastGuide = key;
    onGuide?.({ stage, tone, message });
  };

  // Each reading draws the current video picture onto the canvas once and
  // analyses that picture, so a frame that is kept is exactly the frame that
  // was analysed (needed to catch the closed eyes of a blink).
  let lastTimestamp = 0;
  const analyze = () => {
    if (!video.videoWidth || !video.videoHeight || video.readyState < 2) throw new CameraStoppedError();
    // Same size as the timed capture, so the server sees the same.
    const scale = Math.min(1, 640 / video.videoWidth, 480 / video.videoHeight);
    const width = Math.max(1, Math.round(video.videoWidth * scale));
    const height = Math.max(1, Math.round(video.videoHeight * scale));
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    context.drawImage(video, 0, 0, width, height);
    const timestamp = Math.max(lastTimestamp + 1, performance.now());
    lastTimestamp = timestamp;
    const result = landmarker.detectForVideo(canvas, timestamp);
    const faces = result?.faceLandmarks?.length || 0;
    const landmarks = faces ? result.faceLandmarks[0] : null;
    const box = landmarks ? faceBox(landmarks) : null;

    probeContext.drawImage(canvas, 0, 0, probe.width, probe.height);
    const frameBrightness = luminance(probeContext.getImageData(0, 0, probe.width, probe.height).data);
    let faceBrightness = null;
    if (box && box.width > 0 && box.height > 0) {
      const sx = Math.max(0, box.minX * width);
      const sy = Math.max(0, box.minY * height);
      const sw = Math.min(width - sx, box.width * width);
      const sh = Math.min(height - sy, box.height * height);
      if (sw > 1 && sh > 1) {
        faceProbeContext.drawImage(canvas, sx, sy, sw, sh, 0, 0, faceProbe.width, faceProbe.height);
        faceBrightness = luminance(faceProbeContext.getImageData(0, 0, faceProbe.width, faceProbe.height).data);
      }
    }
    return {
      faces,
      box,
      yaw: landmarks ? yawFromLandmarks(landmarks) : null,
      eyes: landmarks ? eyeRatioFromLandmarks(landmarks) : null,
      faceBrightness,
      frameBrightness,
    };
  };

  // The picture of the latest reading, as a JPEG.
  const grab = () => canvas.toDataURL("image/jpeg", 0.68);

  const frames = [];
  const keep = (reading, turn, extra = {}) => {
    if (frames.length >= MAX_BUFFERED_FRAMES) {
      const drop = frames.findIndex((frame, index) => index >= BASELINE_FRAMES && !frame.keep);
      if (drop >= 0) frames.splice(drop, 1);
    }
    frames.push({ data: grab(), yaw: reading.yaw, eyes: reading.eyes, turn, ...extra });
  };

  // 1. Position: wait for one face, close enough, centred and lit.
  const positionStarted = performance.now();
  let goodStreak = 0;
  while (performance.now() - positionStarted < POSITION_TIMEOUT_MS) {
    const reading = analyze();
    const issue = positionIssue(reading);
    if (issue) {
      goodStreak = 0;
      guide("position", "warn", issue.message);
    } else {
      goodStreak += 1;
      guide("position", "ok", "Good. Hold still…");
      if (goodStreak >= 3) break;
    }
    await sleep(ANALYZE_INTERVAL_MS);
  }

  // 2. Looking straight: the server's baseline.
  guide("straight", "info", "Look straight at the camera…");
  const straightStarted = performance.now();
  while (frames.length < BASELINE_FRAMES && performance.now() - straightStarted < 3000) {
    const reading = analyze();
    if (reading.faces === 1 && Number.isFinite(reading.yaw)) keep(reading, -1);
    await sleep(150);
  }
  const baseline = median(frames.map((frame) => frame.yaw));
  const openEyes = median(frames.map((frame) => frame.eyes));

  // 3a. Blink, followed live: keep the closed-eye picture and the reopened one.
  if (isBlink) {
    let state = { phase: "waiting" };
    const started = performance.now();
    let lastGrab = 0;
    while (state.phase !== "done" && performance.now() - started < BLINK_WAIT_MS) {
      const now = performance.now();
      const reading = analyze();
      if (reading.faces === 1 && Number.isFinite(reading.eyes)) {
        const before = state.phase;
        state = blinkProgress(state, reading.eyes, openEyes);
        if (before !== state.phase) {
          keep(reading, -1, { keep: true });
        } else if (state.phase === "waiting" && now - lastGrab >= GRAB_INTERVAL_MS) {
          keep(reading, -1);
          lastGrab = now;
        }
      }
      if (reading.faces === 0) guide("blink", "warn", "Keep your face inside the frame and look at the camera.");
      else if (reading.faces > 1) guide("blink", "warn", "Only your face should be in view.");
      else if (state.phase === "closed") guide("blink", "ok", "Now open your eyes.");
      else if (now - started > BLINK_HINT_AFTER_MS) guide("blink", "warn", "Close your eyes fully for a moment, then open them.");
      else guide("blink", "info", "Now blink once, slowly.");
      await sleep(BLINK_ANALYZE_INTERVAL_MS);
    }
  }

  // 3b. Each head turn, followed live.
  let firstSign = 0;
  for (let turn = 0; !isBlink && turn < actions.length; turn += 1) {
    const direction = actions[turn] === "turn_left" ? "left" : "right";
    const sign = turn === 1 ? -firstSign : 0;
    const step = actions.length > 1 ? `Step ${turn + 1} of ${actions.length}: ` : "";
    let state = { phase: "waiting" };
    const started = performance.now();
    let turnedAt = 0;
    let lastGrab = 0;
    while (true) {
      const now = performance.now();
      const reading = analyze();
      if (reading.faces === 1 && Number.isFinite(reading.yaw)) {
        const before = state.phase;
        state = turnProgress(state, reading.yaw, baseline, sign);
        if (before === "waiting" && state.phase === "turned") turnedAt = now;
        if (now - lastGrab >= GRAB_INTERVAL_MS) {
          keep(reading, turn);
          lastGrab = now;
        }
      }
      if (state.phase === "returned") break;
      if (state.phase === "waiting" && now - started > TURN_WAIT_MS) break;
      if (state.phase === "turned" && now - turnedAt > RETURN_WAIT_MS) break;

      if (reading.faces === 0) guide("turn", "warn", "Keep your face inside the frame while you turn.");
      else if (reading.faces > 1) guide("turn", "warn", "Only your face should be in view.");
      else if (state.phase === "turned") guide("return", "ok", "Good. Now look straight back at the camera.");
      else if (now - started > TURN_HINT_AFTER_MS) guide("turn", "warn", `${step}Turn a little further to your ${direction}…`);
      else guide("turn", "info", `${step}Slowly turn your head to your ${direction}…`);
      await sleep(ANALYZE_INTERVAL_MS);
    }
    if (turn === 0) firstSign = state.sign || 0;
  }

  // 4. Back at the camera: the server checks the last two frames.
  guide("done", "ok", "Hold still…");
  let finalFrames = 0;
  const finalStarted = performance.now();
  while ((finalFrames < FINAL_FRAMES || frames.length < MIN_FRAMES) && performance.now() - finalStarted < 3000) {
    const reading = analyze();
    if (reading.faces === 1 && Number.isFinite(reading.yaw)) {
      keep(reading, -1);
      finalFrames += 1;
    }
    await sleep(150);
  }
  if (frames.length < MIN_FRAMES) {
    throw new Error("Not enough usable frames from the face guide.");
  }

  const maxFrames = actions.length > 1 ? REGISTRATION_MAX_FRAMES : MAX_FRAMES;
  return selectFrames(frames, Number.isFinite(baseline) ? baseline : 0, { maxFrames })
    .map((index) => frames[index].data);
}

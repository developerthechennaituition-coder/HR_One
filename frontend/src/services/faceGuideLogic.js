// Pure decision rules for the live face guide used by WFH face verification.
// No browser APIs here, so the rules can be tested on their own.
//
// The server is authoritative: it repeats liveness and identity checks on
// the frames sent. These rules only help the employee give it frames that
// pass, by waiting for a usable picture and watching the head turn live.
//
// Yaw uses the same formula and landmarks as the server
// (backend/app/wfh_biometrics.py): (nose.x - eye midpoint.x) / eye width,
// with MediaPipe face-mesh points 1 (nose tip), 33 and 263 (eye corners).

// Server: a turn is any frame at least 0.055 from the baseline, and the head
// is back when either of the last two frames is within 0.14. The guide asks
// for clearly more, so the server's check passes with margin.
export const TURN_TARGET = 0.1;
export const RETURN_TARGET = 0.06;
// Frames turned further than this match the registered face poorly (the
// server's 0.60 worst-frame limit), so the guide prefers a moderate turn.
export const TURN_PREFERRED_MAX = 0.25;

export const MIN_FRAMES = 8; // server minimum
export const MAX_FRAMES = 12; // server maximum is 16; fewer is faster to verify
export const BASELINE_FRAMES = 3; // the server's baseline is the first 2–3 frames
export const FINAL_FRAMES = 2; // the server checks the last two frames for the return

// Blink: eye openness as on the server (average of both eyes, vertical
// lid distance over eye width). The server sees a blink when one frame is
// under 0.78 of the typical (median) openness, with open frames (0.9) before
// and after it. The guide asks for a clearer closure.
const LEFT_EYE = [33, 160, 158, 133, 153, 144];
const RIGHT_EYE = [362, 385, 387, 263, 373, 380];
export const BLINK_CLOSED = 0.7;
export const BLINK_OPEN = 0.9;

const eyeOpenness = (landmarks, [first, upperA, upperB, last, lowerB, lowerA]) => {
  const distance = (a, b) => Math.hypot(landmarks[a].x - landmarks[b].x, landmarks[a].y - landmarks[b].y);
  const width = distance(first, last);
  if (!(width > 0)) return 0;
  return (distance(upperA, lowerA) + distance(upperB, lowerB)) / (2 * width);
};

export function eyeRatioFromLandmarks(landmarks) {
  if (!landmarks?.[33] || !landmarks?.[263] || !landmarks?.[387]) return null;
  return (eyeOpenness(landmarks, LEFT_EYE) + eyeOpenness(landmarks, RIGHT_EYE)) / 2;
}

// The state of one blink: "waiting" -> "closed" -> "done".
export function blinkProgress(state, ratio, openRatio) {
  if (!Number.isFinite(ratio) || !(openRatio > 0)) return state;
  if (state.phase === "waiting" && ratio < openRatio * BLINK_CLOSED) return { phase: "closed" };
  if (state.phase === "closed" && ratio >= openRatio * BLINK_OPEN) return { phase: "done" };
  return state;
}

export function yawFromLandmarks(landmarks) {
  const nose = landmarks?.[1];
  const left = landmarks?.[33];
  const right = landmarks?.[263];
  if (!nose || !left || !right) return null;
  const width = Math.abs(left.x - right.x);
  if (!(width > 0)) return null;
  return (nose.x - (left.x + right.x) / 2) / width;
}

export function faceBox(landmarks) {
  let minX = 1;
  let maxX = 0;
  let minY = 1;
  let maxY = 0;
  for (const point of landmarks || []) {
    if (point.x < minX) minX = point.x;
    if (point.x > maxX) maxX = point.x;
    if (point.y < minY) minY = point.y;
    if (point.y > maxY) maxY = point.y;
  }
  return { minX, maxX, minY, maxY, width: maxX - minX, height: maxY - minY };
}

// What the employee should fix before capture starts, or null when the
// picture is usable. `faces` is the number of faces found; `box` is in
// 0–1 frame coordinates; brightness values are 0–255 luminance.
export function positionIssue({ faces, box, faceBrightness, frameBrightness }) {
  if (!faces) return { code: "no_face", message: "Look at the camera so your face is inside the oval." };
  if (faces > 1) return { code: "multiple_faces", message: "Only your face should be in view. Ask others to step away." };
  if (box.width < 0.22) return { code: "too_far", message: "Move closer to the camera." };
  if (box.width > 0.75 || box.minY < 0.01 || box.maxY > 0.99) {
    return { code: "too_close", message: "Move back a little so your whole face fits in the oval." };
  }
  const centreX = (box.minX + box.maxX) / 2;
  const centreY = (box.minY + box.maxY) / 2;
  if (centreX < 0.3 || centreX > 0.7 || centreY < 0.25 || centreY > 0.75) {
    return { code: "off_centre", message: "Move your face into the middle of the oval." };
  }
  if (Number.isFinite(faceBrightness) && faceBrightness < 45) {
    return { code: "too_dark", message: "It is too dark. Face a window or lamp, or turn on a light." };
  }
  if (Number.isFinite(faceBrightness) && Number.isFinite(frameBrightness) && frameBrightness - faceBrightness > 55) {
    return { code: "backlit", message: "The light is behind you. Turn so the light falls on your face." };
  }
  return null;
}

export function median(values) {
  const sorted = values.filter(Number.isFinite).sort((a, b) => a - b);
  if (!sorted.length) return null;
  return sorted[Math.floor(sorted.length / 2)];
}

// Pick the frames to send, in capture order:
//  - the first BASELINE_FRAMES (looking straight),
//  - the last FINAL_FRAMES (back at the camera),
//  - for each turn, the frame closest to a moderate turn (it must still be
//    past TURN_TARGET when one is), because an extreme turn matches poorly,
//  - then evenly spread fill, skipping frames turned further than
//    TURN_PREFERRED_MAX when possible.
// Each frame is { yaw, turn } where turn is the index of the head turn it
// was captured in (-1 for straight frames).
export function selectFrames(frames, baseline, { maxFrames = MAX_FRAMES } = {}) {
  const count = frames.length;
  if (count <= maxFrames) return frames.map((_, index) => index);
  const chosen = new Set();
  // Frames marked keep (the closed-eye and reopened frames of a blink) are
  // the evidence the server looks for.
  frames.forEach((frame, index) => { if (frame.keep) chosen.add(index); });
  for (let index = 0; index < Math.min(BASELINE_FRAMES, count); index += 1) chosen.add(index);
  for (let index = Math.max(0, count - FINAL_FRAMES); index < count; index += 1) chosen.add(index);

  const deviation = (index) => Math.abs(frames[index].yaw - baseline);
  const turns = [...new Set(frames.map((frame) => frame.turn).filter((turn) => turn >= 0))];
  for (const turn of turns) {
    const inTurn = frames.map((frame, index) => (frame.turn === turn ? index : -1)).filter((index) => index >= 0);
    const ideal = (TURN_TARGET + TURN_PREFERRED_MAX) / 2;
    const passing = inTurn.filter((index) => deviation(index) >= TURN_TARGET && deviation(index) <= TURN_PREFERRED_MAX);
    const pool = passing.length ? passing : inTurn;
    let best = null;
    for (const index of pool) {
      if (best === null || Math.abs(deviation(index) - ideal) < Math.abs(deviation(best) - ideal)) best = index;
    }
    if (best !== null) chosen.add(best);
  }

  const remaining = frames.map((_, index) => index).filter((index) => !chosen.has(index));
  const moderate = remaining.filter((index) => deviation(index) <= TURN_PREFERRED_MAX);
  const fillPool = moderate.length >= maxFrames - chosen.size ? moderate : remaining;
  const slots = Math.max(0, maxFrames - chosen.size);
  for (let slot = 0; slot < slots && fillPool.length; slot += 1) {
    chosen.add(fillPool[Math.min(fillPool.length - 1, Math.round(((slot + 0.5) * fillPool.length) / slots - 0.5))]);
  }
  // Rounding can pick the same frame twice; top up in order if needed.
  for (const index of fillPool) {
    if (chosen.size >= maxFrames) break;
    chosen.add(index);
  }
  return [...chosen].sort((a, b) => a - b).slice(0, maxFrames);
}

// The state of one head turn from the latest yaw readings.
// `sign` (optional) is the direction the turn must go: registration's second
// turn must be opposite the first. Returns "waiting", "turned" or "returned".
export function turnProgress(state, yaw, baseline, sign = 0) {
  if (!Number.isFinite(yaw) || !Number.isFinite(baseline)) return state;
  const deviation = yaw - baseline;
  if (state.phase === "waiting") {
    const farEnough = Math.abs(deviation) >= TURN_TARGET;
    const rightWay = !sign || Math.sign(deviation) === sign;
    if (farEnough && rightWay) return { phase: "turned", sign: Math.sign(deviation), straight: 0 };
    return state;
  }
  if (state.phase === "turned") {
    const straight = Math.abs(deviation) <= RETURN_TARGET ? state.straight + 1 : 0;
    if (straight >= 2) return { ...state, phase: "returned", straight };
    return { ...state, straight };
  }
  return state;
}

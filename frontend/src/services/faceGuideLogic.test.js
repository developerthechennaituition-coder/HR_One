// Run with: node --test src/services/faceGuideLogic.test.js
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_FRAMES,
  RETURN_TARGET,
  TURN_PREFERRED_MAX,
  TURN_TARGET,
  positionIssue,
  selectFrames,
  turnProgress,
  yawFromLandmarks,
} from "./faceGuideLogic.js";

const box = (minX, maxX, minY, maxY) => ({ minX, maxX, minY, maxY, width: maxX - minX, height: maxY - minY });
const goodBox = box(0.35, 0.65, 0.3, 0.7);

test("yaw uses the server's formula", () => {
  const landmarks = [];
  landmarks[1] = { x: 0.55 };
  landmarks[33] = { x: 0.4 };
  landmarks[263] = { x: 0.6 };
  assert.ok(Math.abs(yawFromLandmarks(landmarks) - 0.25) < 1e-9);
  assert.equal(yawFromLandmarks([]), null);
});

test("positioning asks for the right fix", () => {
  assert.equal(positionIssue({ faces: 0 }).code, "no_face");
  assert.equal(positionIssue({ faces: 2, box: goodBox }).code, "multiple_faces");
  assert.equal(positionIssue({ faces: 1, box: box(0.45, 0.6, 0.4, 0.6) }).code, "too_far");
  assert.equal(positionIssue({ faces: 1, box: box(0.05, 0.9, 0.1, 0.9) }).code, "too_close");
  assert.equal(positionIssue({ faces: 1, box: box(0.05, 0.35, 0.3, 0.7) }).code, "off_centre");
  assert.equal(positionIssue({ faces: 1, box: goodBox, faceBrightness: 30, frameBrightness: 30 }).code, "too_dark");
  assert.equal(positionIssue({ faces: 1, box: goodBox, faceBrightness: 80, frameBrightness: 160 }).code, "backlit");
  assert.equal(positionIssue({ faces: 1, box: goodBox, faceBrightness: 120, frameBrightness: 130 }), null);
});

test("a turn must go far enough, then come back for two readings", () => {
  let state = { phase: "waiting" };
  state = turnProgress(state, 0.05, 0);
  assert.equal(state.phase, "waiting");
  state = turnProgress(state, -(TURN_TARGET + 0.01), 0);
  assert.equal(state.phase, "turned");
  assert.equal(state.sign, -1);
  state = turnProgress(state, RETURN_TARGET / 2, 0);
  assert.equal(state.phase, "turned");
  state = turnProgress(state, 0, 0);
  assert.equal(state.phase, "returned");
});

test("registration's second turn must be the opposite way", () => {
  let state = turnProgress({ phase: "waiting" }, TURN_TARGET + 0.05, 0, -1);
  assert.equal(state.phase, "waiting");
  state = turnProgress(state, -(TURN_TARGET + 0.05), 0, -1);
  assert.equal(state.phase, "turned");
});

test("frame selection keeps baseline, return, a moderate peak and stays within limits", () => {
  const yaws = [0, 0, 0, 0.03, 0.08, 0.12, 0.18, 0.24, 0.32, 0.4, 0.33, 0.2, 0.1, 0.04, 0.02, 0.01, 0, 0];
  const frames = yaws.map((yaw, index) => ({ yaw, turn: index >= 3 && index < yaws.length - 2 ? 0 : -1 }));
  const chosen = selectFrames(frames, 0);
  assert.equal(chosen.length, MAX_FRAMES);
  assert.deepEqual(chosen.slice(0, 3), [0, 1, 2]);
  assert.deepEqual(chosen.slice(-2), [yaws.length - 2, yaws.length - 1]);
  assert.deepEqual([...chosen].sort((a, b) => a - b), chosen);
  assert.ok(chosen.some((index) => yaws[index] >= TURN_TARGET && yaws[index] <= TURN_PREFERRED_MAX));
  // The extreme turn (0.40) is avoided when moderate frames are enough.
  assert.ok(!chosen.includes(9));
});

test("fewer frames than the limit are all sent", () => {
  const frames = Array.from({ length: 9 }, (_, index) => ({ yaw: 0, turn: index }));
  assert.deepEqual(selectFrames(frames, 0), [0, 1, 2, 3, 4, 5, 6, 7, 8]);
});

test("blink: closed below the threshold, then open again", async () => {
  const { blinkProgress, eyeRatioFromLandmarks, BLINK_CLOSED } = await import("./faceGuideLogic.js");
  let state = { phase: "waiting" };
  state = blinkProgress(state, 0.3 * 0.8, 0.3);
  assert.equal(state.phase, "waiting"); // not closed enough
  state = blinkProgress(state, 0.3 * (BLINK_CLOSED - 0.05), 0.3);
  assert.equal(state.phase, "closed");
  state = blinkProgress(state, 0.3 * 0.85, 0.3);
  assert.equal(state.phase, "closed");
  state = blinkProgress(state, 0.3, 0.3);
  assert.equal(state.phase, "done");

  const points = Array.from({ length: 478 }, () => ({ x: 0.5, y: 0.5 }));
  const eye = ([first, upperA, upperB, last, lowerB, lowerA], x0) => {
    points[first] = { x: x0, y: 0.45 };
    points[last] = { x: x0 + 0.1, y: 0.45 };
    points[upperA] = { x: x0 + 0.03, y: 0.44 };
    points[lowerA] = { x: x0 + 0.03, y: 0.46 };
    points[upperB] = { x: x0 + 0.07, y: 0.44 };
    points[lowerB] = { x: x0 + 0.07, y: 0.46 };
  };
  eye([33, 160, 158, 133, 153, 144], 0.3);
  eye([362, 385, 387, 263, 373, 380], 0.6);
  assert.ok(Math.abs(eyeRatioFromLandmarks(points) - 0.2) < 1e-9);
});

test("frames marked keep are always sent", async () => {
  const { selectFrames } = await import("./faceGuideLogic.js");
  const frames = Array.from({ length: 30 }, () => ({ yaw: 0, turn: -1 }));
  frames[17].keep = true;
  frames[18].keep = true;
  const chosen = selectFrames(frames, 0);
  assert.ok(chosen.includes(17) && chosen.includes(18));
  assert.equal(chosen.length, 12);
});

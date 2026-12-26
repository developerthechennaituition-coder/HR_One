// Run with: node --test src/services/wfhMap.test.js
import assert from "node:assert/strict";
import { test } from "node:test";
import { bearingBetweenWfhPoints, cleanWfhTrail } from "./wfhMap.js";

const at = (minute) => `2026-12-24T10:${String(minute).padStart(2, "0")}:00Z`;
const point = (latitude, longitude, minute, accuracy = 5) => ({ latitude, longitude, captured_at: at(minute), accuracy_m: accuracy });

test("GPS jitter while standing still collapses into one point", () => {
  const trail = cleanWfhTrail([point(9.6, 77.9, 0), point(9.60003, 77.90002, 1), point(9.60001, 77.89998, 2)]);
  assert.equal(trail.length, 1);
  assert.equal(trail[0].last_seen_at, at(2));
});

test("real movement is kept and low-accuracy readings are dropped", () => {
  const trail = cleanWfhTrail([point(9.6, 77.9, 0), point(9.601, 77.9, 1, 80), point(9.602, 77.9, 2)]);
  assert.deepEqual(trail.map((item) => item.latitude), [9.6, 9.602]);
});

test("readings before the time window are skipped", () => {
  const trail = cleanWfhTrail([point(9.6, 77.9, 0), point(9.602, 77.9, 30), point(9.604, 77.9, 40)], { sinceMs: Date.parse(at(20)) });
  assert.deepEqual(trail.map((item) => item.captured_at), [at(30), at(40)]);
});

test("bearing: north is 0, east is 90", () => {
  assert.ok(Math.abs(bearingBetweenWfhPoints({ latitude: 9.6, longitude: 77.9 }, { latitude: 9.7, longitude: 77.9 })) < 0.01);
  assert.ok(Math.abs(bearingBetweenWfhPoints({ latitude: 9.6, longitude: 77.9 }, { latitude: 9.6, longitude: 78.0 }) - 90) < 0.1);
});

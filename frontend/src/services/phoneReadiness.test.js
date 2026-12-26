// Run with: node --test src/services/phoneReadiness.test.js
import assert from "node:assert/strict";
import { test } from "node:test";
import { buildReadinessItems, oemConfirmationKey } from "./phoneReadiness.js";

const allAndroid = { fineLocation: true, locationEnabled: true, backgroundLocation: true, batteryExempt: true, notifications: true };

test("OPPO needs background activity, auto launch, sleep standby and lock in recents", () => {
  const items = buildReadinessItems({ ...allAndroid, oemGroup: "coloros" }, { trackingRequired: true });
  assert.deepEqual(items.filter((item) => item.manual).map((item) => item.key), ["bg_activity", "autostart", "sleep_standby", "lock_recents"]);
  assert.equal(items.every((item) => item.ok), false);
});

test("ticked phone-maker steps make the phone ready", () => {
  const confirmed = Object.fromEntries(["bg_activity", "autostart", "sleep_standby", "lock_recents"].map((key) => [oemConfirmationKey("coloros", key), true]));
  const items = buildReadinessItems({ ...allAndroid, oemGroup: "coloros" }, { trackingRequired: true, confirmed });
  assert.equal(items.every((item) => item.ok), true);
});

test("each maker gets its own steps; stock Android needs none", () => {
  const manual = (group) => buildReadinessItems({ ...allAndroid, oemGroup: group }, { trackingRequired: true }).filter((item) => item.manual).length;
  assert.equal(manual("samsung"), 1);
  assert.equal(manual("funtouch"), 3);
  assert.equal(manual("miui"), 3);
  assert.equal(manual("stock"), 0);
  assert.equal(manual("unknown-brand"), 0);
});

test("without GPS tracking only location for check-in is required", () => {
  const items = buildReadinessItems({ ...allAndroid, oemGroup: "coloros" }, { trackingRequired: false });
  assert.deepEqual(items.map((item) => item.key), ["precise", "gps"]);
});

test("a missing Android permission is never hidden by ticks", () => {
  const items = buildReadinessItems({ ...allAndroid, batteryExempt: false, oemGroup: "stock" }, { trackingRequired: true });
  assert.equal(items.find((item) => item.key === "battery").ok, false);
});

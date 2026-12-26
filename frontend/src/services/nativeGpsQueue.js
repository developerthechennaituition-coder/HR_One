// Keeps the Android location queue from carrying readings across accounts
// or WFH sessions.
//
// The location plugin stores every reading on the phone and uploads the
// oldest first. Readings left from another account or an earlier session used
// to be refused by the server and then resent first forever, blocking every
// new reading. The server now acknowledges such leftovers without storing
// them; this module also clears them on the phone.
//
// Rule everywhere: try to upload what is queued; if the phone is offline keep
// the readings (they upload later, and the server ignores any that no longer
// belong to the signed-in account); otherwise clear whatever is still left.
import { Capacitor } from "@capacitor/core";
import BackgroundGeolocation from "./backgroundGeolocation.js";
import { disableNativeGpsUploader, flushNativeGpsUploader } from "./wfhBackgroundSettings.js";

const QUEUE_OWNER_KEY = "hrms_native_gps_queue_owner";
const SYNC_TIMEOUT_MS = 20000;

function isAndroidNative() {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === "android";
}

function readOwner() {
  try { return JSON.parse(localStorage.getItem(QUEUE_OWNER_KEY) || "null"); } catch { return null; }
}

function writeOwner(owner) {
  try {
    if (owner) localStorage.setItem(QUEUE_OWNER_KEY, JSON.stringify(owner));
    else localStorage.removeItem(QUEUE_OWNER_KEY);
  } catch { /* storage unavailable: the server still ignores leftovers */ }
}

async function syncWithTimeout() {
  let timer;
  try {
    await Promise.race([
      BackgroundGeolocation.sync(),
      new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("sync timeout")), SYNC_TIMEOUT_MS); }),
    ]);
  } catch { /* refused or timed out: handled by the caller's clear step */ } finally {
    clearTimeout(timer);
  }
}

async function uploadThenClear(reason) {
  // The native uploader first (it works without the plugin's HTTP layer),
  // then the plugin's own sync for anything still left.
  await flushNativeGpsUploader();
  await syncWithTimeout();
  if (typeof navigator !== "undefined" && navigator.onLine === false) return false;
  let left = 0;
  try { left = await BackgroundGeolocation.getCount(); } catch { left = 0; }
  if (left > 0) {
    try {
      await BackgroundGeolocation.destroyLocations();
      if (import.meta.env.DEV) console.info(`[WFH GPS] Cleared ${left} leftover queued readings (${reason}).`);
    } catch { /* the server still acknowledges leftovers without storing them */ }
  }
  return true;
}

// Logout: stop tracking, upload with the still-valid login, then clear.
export async function flushAndClearNativeGpsQueue() {
  if (!isAndroidNative()) return;
  try {
    const state = await BackgroundGeolocation.getState();
    if (state?.enabled) await BackgroundGeolocation.stop();
  } catch { /* plugin not ready: nothing is being recorded */ }
  const cleared = await uploadThenClear("logout");
  // The login token ends with logout: never upload under it again.
  await disableNativeGpsUploader();
  if (cleared) writeOwner(null);
}

// Check-in: call after the native plugin is configured for the new session
// and before it starts. Clears readings left by another employee or an
// earlier session; a resume of the same session changes nothing.
export async function clearNativeQueueIfOwnerChanged(employeeId, sessionId) {
  if (!isAndroidNative() || !employeeId || !sessionId) return;
  const previous = readOwner();
  const owner = { employee_id: String(employeeId), session_id: String(sessionId) };
  if (previous?.employee_id === owner.employee_id && previous?.session_id === owner.session_id) return;
  const reason = previous?.employee_id && previous.employee_id !== owner.employee_id ? "account switch" : "new check-in";
  await uploadThenClear(reason);
  writeOwner(owner);
}

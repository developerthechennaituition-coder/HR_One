// The app's own Android plugin (WfhBackgroundSettingsPlugin.java): device
// settings shortcuts and the native WFH GPS uploader. Registered once here.
import { registerPlugin } from "@capacitor/core";

export const WfhBackgroundSettings = registerPlugin("WfhBackgroundSettings");

const UPLOADER_FLUSH_TIMEOUT_MS = 25000;

// Uploads whatever the phone still holds through the native uploader.
// Resolves even when offline or on timeout: readings then stay on the phone.
export async function flushNativeGpsUploader() {
  let timer;
  try {
    return await Promise.race([
      WfhBackgroundSettings.flushGpsUploads(),
      new Promise((resolve) => { timer = setTimeout(() => resolve({ status: "timeout" }), UPLOADER_FLUSH_TIMEOUT_MS); }),
    ]);
  } catch {
    return { status: "unavailable" };
  } finally {
    clearTimeout(timer);
  }
}

export async function disableNativeGpsUploader() {
  try { await WfhBackgroundSettings.disableGpsUploader(); } catch { /* older app build */ }
}

// Sends this phone's Firebase token to HRMS for the session it tracks, so
// the server can wake the phone if HR One is closed during the shift.
// Quietly does nothing when the app was built without Firebase.
export async function registerWakePushToken(postJson, token, sessionId, deviceId) {
  try {
    const result = await WfhBackgroundSettings.getPushToken();
    if (!result?.available || !result.token) return false;
    await postJson("/wfh/tracking/push-token", token, { session_id: sessionId, device_id: deviceId, push_token: result.token });
    return true;
  } catch {
    return false;
  }
}

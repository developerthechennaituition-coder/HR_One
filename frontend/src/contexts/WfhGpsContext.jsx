import { App } from "@capacitor/app";
import { Capacitor, CapacitorHttp } from "@capacitor/core";
import { Geolocation } from "@capacitor/geolocation";
import { SecureStorage } from "@aparajita/capacitor-secure-storage";
import { LocalNotifications } from "@capacitor/local-notifications";
import BackgroundGeolocation, { LIVE_TRACKING_UNAVAILABLE_MESSAGE, liveTrackingSupported } from "../services/backgroundGeolocation.js";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { clearNativeQueueIfOwnerChanged } from "../services/nativeGpsQueue.js";
import {
  WfhBackgroundSettings,
  disableNativeGpsUploader,
  flushNativeGpsUploader,
  registerWakePushToken,
} from "../services/wfhBackgroundSettings.js";
import {
  createGpsEventId,
  getGpsQueueSummary,
  readGpsSamples,
  saveGpsSample,
  updateGpsSample,
} from "../services/gpsOutbox.js";

const WfhGpsContext = createContext(null);
const WEB_REPORT_INTERVAL_MS = 30000;
// Keep a regular native heartbeat while the Android foreground location service is active.
const NATIVE_REPORT_INTERVAL_MS = 30 * 1000;
const ACTIVE_SESSION_KEY = "hrms_wfh_active_session";

const BACKGROUND_GEO_READY_KEY = "__hrmsBackgroundGeoReady";
// Native status refresh after successful background uploads (UI only).
const NATIVE_STATUS_REFRESH_MS = 15000;

function isAndroidNative() {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === "android";
}

// Stop the foreground location service first, so no further reading is
// recorded under the finished session, then upload whatever the native queue
// still holds. Readings captured during the session stay valid after checkout;
// the backend accepts them only up to the session stop time. If the upload
// fails (offline) the queue stays persisted and is sent with a later session.
async function stopNativeTracking() {
  if (!isAndroidNative()) return;
  let enabled = true;
  try {
    const state = await BackgroundGeolocation.getState();
    enabled = Boolean(state?.enabled);
  } catch { /* plugin not ready yet: still attempt a stop below */ }
  if (enabled) {
    try { await BackgroundGeolocation.stop(); } catch { /* already stopped */ }
  }
  // Deliver the session's last readings through the native uploader, then
  // stop it. Offline readings stay queued and go with the next session.
  await flushNativeGpsUploader();
  await disableNativeGpsUploader();
  if (enabled) {
    try { await BackgroundGeolocation.sync(); } catch { /* queue stays persisted */ }
  }
}

// The plugin starts every session in its "stationary" state and only asks
// for continuous readings in the "moving" state. It would switch by itself
// on detected motion, which is off (activity.disableMotionActivityUpdates),
// so it is switched here; with stop detection off it then stays moving until
// check-out. Without this, only the heartbeat produced readings, which the
// phone delays to every 5+ minutes with the screen off (OPPO A12 test,
// 24 Dec 2026: is_moving false, a reading every 2-5 minutes, then none).
// The native side does the same after a reboot or wake push
// (BackgroundGeolocationHeadlessTask.ensureMoving).
async function forceContinuousTracking() {
  if (!isAndroidNative()) return;
  try {
    const state = await BackgroundGeolocation.getState();
    if (state?.enabled && !state.isMoving) await BackgroundGeolocation.changePace(true);
  } catch { /* not started yet: the next start or heartbeat retries */ }
}

// The upload response says whether this device still owns an active WFH
// tracking session (false after checkout elsewhere, automatic absence or an
// HR device revocation).
function trackingInactiveInResponse(responseText) {
  if (typeof responseText !== "string" || !responseText) return false;
  try { return JSON.parse(responseText)?.tracking_active === false; } catch { return false; }
}

async function fetchTrackingStatus(token, sessionId) {
  const url = `${HRONE_API_BASE}/api/attendance/wfh/tracking/status/${encodeURIComponent(sessionId)}`;
  const response = await CapacitorHttp.request({
    url, method: "GET",
    headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
    connectTimeout: 15000, readTimeout: 15000,
  });
  if (response.status < 200 || response.status >= 300) return null;
  return typeof response.data === "string" ? JSON.parse(response.data || "{}") : (response.data || {});
}

// A reading from the native plugin, either a live onLocation/getCurrentPosition
// result or a record from its queue (getLocations may return the raw location
// or the locationTemplate JSON). Returns null for mock or unusable readings:
// the app path must never deliver a reading the native ingest would refuse.
function nativeRecordToReading(record) {
  let value = record;
  if (typeof value === "string") {
    try { value = JSON.parse(value); } catch { return null; }
  }
  if (!value || typeof value !== "object" || value.sample) return null;
  if (value.mock || value.is_mock) return null;
  const coords = value.coords || {};
  const latitude = Number(coords.latitude ?? value.lat);
  const longitude = Number(coords.longitude ?? value.lng);
  const accuracy = Number(coords.accuracy ?? value.accuracy);
  const timestamp = typeof value.timestamp === "number" ? value.timestamp : Date.parse(value.timestamp);
  const uuid = String(value.uuid || value.event_id || "");
  if (!uuid || !Number.isFinite(latitude) || !Number.isFinite(longitude) ||
      !Number.isFinite(accuracy) || !Number.isFinite(timestamp)) return null;
  const speed = Number(coords.speed);
  const altitude = Number(coords.altitude);
  return {
    uuid,
    extras: value.extras || {},
    position: {
      coords: {
        latitude, longitude, accuracy,
        speed: Number.isFinite(speed) && speed >= 0 ? speed : null,
        altitude: Number.isFinite(altitude) ? altitude : null,
      },
      timestamp,
    },
  };
}

function trackingStatusMessage(status) {
  if (status === "outside") return "Your latest verified location is outside the approved WFH area. Return to the approved area or contact HR if this is incorrect.";
  if (status === "within_radius") return "Your latest verified location is inside the approved WFH area.";
  if (status === "gps_unavailable") return "HRMS has not received a usable GPS reading recently. Keep Location turned on and HRMS allowed to run in the background.";
  return "GPS tracking is active. Waiting for the first verified location.";
}

async function configureNativeBackgroundGeolocation(token, employeeId, session, deviceIdentity) {
  const config = {
    // Continuous tracking for the whole WFH shift (check-in to check-out).
    //
    // Tested on an OPPO A12 (ColorOS) on 24 Dec 2026: with stop detection on,
    // the plugin rested GPS after a few still minutes and relied on its
    // heartbeat, which Android Doze and ColorOS delay to every 5-15 minutes
    // with the screen off (gaps of 5-14 minutes). A foreground location
    // service that keeps an active location request is not throttled that
    // way, so stop detection stays off and the phone asks for a reading every
    // minute, moving or not. Costs more battery than motion-based tracking;
    // it ends at check-out.
    geolocation: {
      desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High,
      distanceFilter: 0,
      disableElasticity: true,
      locationUpdateInterval: 60000,
      fastestLocationUpdateInterval: 30000,
      // A still phone often reports the same coordinates: keep them, they
      // prove the phone is alive and where it is.
      allowIdenticalLocations: true,
      pausesLocationUpdatesAutomatically: false,
      locationAuthorizationRequest: "Always",
    },
    activity: {
      // v9 reads stop detection from this group.
      disableStopDetection: true,
      // Motion sensing is not needed when GPS never rests; this also avoids
      // the extra "Physical activity" permission prompt.
      disableMotionActivityUpdates: true,
    },
    http: {
      url: `${HRONE_API_BASE}/api/v1/tracking/locations`,
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-GPS-Source": "android_native",
      },
      autoSync: true,
      autoSyncThreshold: 1,
      batchSync: true,
      maxBatchSize: 100,
      rootProperty: "locations",
      timeout: 30000,
    },
    // Transistorsoft refreshes the Bearer token natively on 401/expiry. The
    // refresh secret is the already-registered device token; the backend
    // derives employee ownership from the active lock, never from client IDs.
    authorization: {
      strategy: "JWT",
      accessToken: String(token),
      refreshToken: String(deviceIdentity.device_token),
      refreshUrl: `${HRONE_API_BASE}/api/v1/tracking/authorization/refresh`,
      refreshPayload: {
        refresh_token: "{refreshToken}",
        session_id: String(session.session_id),
        device_id: String(deviceIdentity.device_id),
      },
      refreshHeaders: {},
    },
    persistence: {
      persistMode: BackgroundGeolocation.PersistMode.All,
      maxDaysToPersist: 14,
      maxRecordsToPersist: 30000,
      locationsOrderDirection: "ASC",
      disableProviderChangeRecord: true,
      // v9 stores per-record metadata under PersistenceConfig.extras.
      // Keeping credentials here ensures every SQLite-queued location has
      // the same authorized WFH employee/session/device identity.
      extras: {
        employee_id: String(employeeId),
        session_id: String(session.session_id),
        device_id: String(deviceIdentity.device_id),
        device_token: String(deviceIdentity.device_token),
      },
      // JSON.stringify preserves the metadata object as JSON without unsafe
      // manual interpolation of credential strings into the template.
      locationTemplate: '{"lat":<%= latitude %>,"lng":<%= longitude %>,"timestamp":"<%= timestamp %>","battery":<%= (battery && battery.level != null) ? Math.max(0, Math.min(100, Math.round(battery.level <= 1 ? battery.level * 100 : battery.level))) : null %>,"is_moving":<%= Boolean(is_moving) %>,"is_mock":<%= Boolean(is_mock) %>,"accuracy":<%= accuracy %>,"event_id":"<%= uuid %>","extras":<%= JSON.stringify(extras) %>}',
    },
    app: {
      stopOnTerminate: false,
      startOnBoot: true,
      enableHeadless: true,
      heartbeatInterval: 60,
      preventSuspend: true,
      notification: {
        title: "HR One — WFH shift active",
        text: "Background location monitoring is active. Check out in HRMS to stop tracking.",
        channelName: "HR One background location",
        sticky: true,
      },
      backgroundPermissionRationale: {
        title: "Allow HR One to access location in the background?",
        message: "HR One records WFH attendance location while your shift is active, including when the screen is off.",
        positiveAction: "Change to {backgroundPermissionOptionLabel}",
        negativeAction: "Cancel",
      },
    },
    logger: { debug: false, logLevel: BackgroundGeolocation.LogLevel.Info },
  };
  if (!window[BACKGROUND_GEO_READY_KEY]) {
    window[BACKGROUND_GEO_READY_KEY] = BackgroundGeolocation.ready(config).catch((error) => {
      delete window[BACKGROUND_GEO_READY_KEY];
      throw error;
    });
  }
  await window[BACKGROUND_GEO_READY_KEY];
  await BackgroundGeolocation.setConfig(config);
  // Native uploader: delivers the queue while the screen is off, during
  // calls, with HR One closed and after a restart (WfhGpsUploader.java).
  if (isAndroidNative() && /^https?:\/\//i.test(HRONE_API_BASE)) {
    await WfhBackgroundSettings.configureGpsUploader({
      apiBase: HRONE_API_BASE,
      accessToken: String(token),
      employeeId: String(employeeId),
      sessionId: String(session.session_id),
      deviceId: String(deviceIdentity.device_id),
      deviceToken: String(deviceIdentity.device_token),
    }).catch((error) => {
      if (import.meta.env.DEV) console.warn("[WFH GPS] Native uploader not configured", error);
    });
  }
}


const WHEN_IN_USE_MESSAGE = "Location access is set to \"While using the app\", so tracking pauses when the screen is off. Open Settings > Apps > HR One > Permissions > Location and choose \"Allow all the time\".";

function backgroundPermissionFromStatus(status) {
  if (status === BackgroundGeolocation.AuthorizationStatus.Always) return "always";
  if (status === BackgroundGeolocation.AuthorizationStatus.WhenInUse) return "when_in_use";
  if (status === BackgroundGeolocation.AuthorizationStatus.Denied ||
      status === BackgroundGeolocation.AuthorizationStatus.DeniedAlways) return "denied";
  return "unknown";
}

// Drop the "While using the app" warning from a status message once the
// employee has switched to "Allow all the time".
function withoutWhenInUseWarning(message) {
  if (typeof message !== "string" || !message.includes(WHEN_IN_USE_MESSAGE)) return message;
  const rest = message.replace(WHEN_IN_USE_MESSAGE, "").replace(/\s{2,}/g, " ").trim();
  return rest === "" || rest === "Location is active while HRMS is open." ? "GPS tracking is active." : rest;
}

// Shortcuts for the employee to fix device settings that block tracking.
async function openGpsSettings(target) {
  if (!isAndroidNative()) return;
  if (target === "location") {
    await WfhBackgroundSettings.openLocationSettings().catch(() => null);
  } else {
    await WfhBackgroundSettings.openAppSettings().catch(() => null);
  }
}

const DEVICE_CREDENTIAL_KEY = "hrms_wfh_tracking_device_credential";
async function getTrackingDeviceIdentity() {
  const native = Capacitor.isNativePlatform();
  let saved = null;
  if (native) {
    saved = await SecureStorage.get(DEVICE_CREDENTIAL_KEY);
  } else {
    try { saved = JSON.parse(localStorage.getItem(DEVICE_CREDENTIAL_KEY) || "null"); } catch { saved = null; }
  }
  if (!saved?.device_id || !saved?.device_token) {
    const bytes = new Uint8Array(32);
    crypto.getRandomValues(bytes);
    const token = Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
    saved = { device_id: crypto.randomUUID(), device_token: token };
    if (native) await SecureStorage.set(DEVICE_CREDENTIAL_KEY, saved);
    else localStorage.setItem(DEVICE_CREDENTIAL_KEY, JSON.stringify(saved));
  }
  return {
    ...saved,
    device_name: native ? (Capacitor.getPlatform() === "android" ? "Android device" : "Mobile app device") : "Web browser",
    device_type: native ? Capacitor.getPlatform() : "web",
  };
}


function getUserId(session) {
  const value = session?.user?.id || session?.user?._id;
  return value == null ? "" : String(value);
}

function getRole(session) {
  return String(session?.user?.role || "").trim().toLowerCase();
}

function formatGpsError(error) {
  const code = error?.code;
  if (code === 1 || error?.message === "NOT_AUTHORIZED") {
    return "Location permission is denied. Allow precise location for HRMS in device settings, then resume tracking.";
  }
  if (code === 2) return "Device location is unavailable. Enable Location Services and retry.";
  if (code === 3) return "The GPS fix timed out. Move to an open area and keep location services enabled.";
  return error?.message || "GPS is temporarily unavailable. Check location permission and try again.";
}

async function postJson(path, token, body) {
  const url = `${HRONE_API_BASE}/api/attendance${path}`;
  const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  if (Capacitor.isNativePlatform()) {
    const response = await CapacitorHttp.request({
      url,
      method: "POST",
      headers,
      data: body,
      connectTimeout: 20000,
      readTimeout: 20000,
    });
    if (response.status < 200 || response.status >= 300) {
      if (response.status === 401) window.dispatchEvent(new Event("hrms-authentication-expired"));
      const detail = response.data?.detail || response.data?.message;
      const error = new Error(
        typeof detail === "string" ? detail :
          typeof detail?.message === "string" ? detail.message :
            `GPS update failed (${response.status}).`
      );
      error.status = response.status;
      throw error;
    }
    return response.data || {};
  }
  const response = await fetch(url, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    cache: "no-store",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401) window.dispatchEvent(new Event("hrms-authentication-expired"));
    const detail = data?.detail;
    const error = new Error(
      typeof detail === "string" ? detail :
        typeof detail?.message === "string" ? detail.message :
          `GPS update failed (${response.status}).`
    );
    error.status = response.status;
    throw error;
  }
  return data;
}

async function postNativeTelemetryBatch(token, employeeId, samples, trackingSession, deviceIdentity) {
  if (!Capacitor.isNativePlatform() || !samples.length) return;
  const url = `${HRONE_API_BASE}/api/v1/tracking/locations`;
  const batteryInfo = await WfhBackgroundSettings.getDeviceInfo().catch(() => ({}));
  const battery = Number.isFinite(Number(batteryInfo.batteryLevel))
    ? Math.max(0, Math.min(100, Math.round(Number(batteryInfo.batteryLevel)))) : null;
  const locations = samples.map((sample) => ({
    lat: sample.latitude,
    lng: sample.longitude,
    timestamp: new Date(sample.captured_at).toISOString(),
    battery,
    is_moving: Number(sample.speed || 0) > 0.5,
    accuracy: sample.accuracy_m,
    event_id: sample.id,
  }));
  const response = await CapacitorHttp.request({
    url, method: "POST",
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", "X-GPS-Source": "android_native" },
    data: { employee_id: String(employeeId), session_id: String(trackingSession.session_id), device_id: String(deviceIdentity.device_id), device_token: String(deviceIdentity.device_token), locations },
    connectTimeout: 20000, readTimeout: 20000,
  });
  if (response.status < 200 || response.status >= 300) {
    const error = new Error(
      typeof response.data?.detail === "string"
        ? response.data.detail
        : typeof response.data?.detail?.message === "string"
          ? response.data.detail.message
          : `Native GPS batch upload failed (${response.status}).`
    );
    error.status = response.status;
    throw error;
  }
}

export function WfhGpsProvider({ session, children }) {
  const token = session?.token || "";
  const ownerId = getUserId(session);
  const eligibleRole = new Set([
    "employee", "hr admin", "hr_admin", "administrator", "admin", "hr manager", "manager",
  ]).has(getRole(session));
  const [activeSession, setActiveSession] = useState(null);
  const [gpsTracking, setGpsTracking] = useState({
    status: "stopped",
    permission: "unknown",
    online: typeof navigator === "undefined" ? true : navigator.onLine,
    pending: 0,
    synced: 0,
    failed: 0,
    device_name: "",
    device_type: "",
    active_session_status: "unknown",
    last_update_at: null,
    process_state: "stopped",
    message: "GPS tracking starts after a successful WFH Check-In.",
  });
  const syncingRef = useRef(false);
  const deviceAuthorizedRef = useRef(false);
  const lastCaptureRef = useRef(0);
  const sessionRef = useRef(null);
  // Whether HR Admin has GPS Track on for this employee (from /wfh/me).
  const gpsTrackEnabledRef = useRef(false);

  const updateQueueSummary = useCallback(async () => {
    if (!ownerId) return;
    const summary = await getGpsQueueSummary(ownerId);
    setGpsTracking((current) => ({
      ...current,
      pending: summary.pending + summary.syncing,
      synced: summary.synced,
      failed: summary.failed,
    }));
  }, [ownerId]);

  const syncPending = useCallback(async (currentSession) => {
    // Android WebView can report navigator.onLine=false even when the native
    // network stack is connected. Always attempt CapacitorHttp on native; a
    // genuine request failure is queued by the existing retry path.
    if (!token || !ownerId || !deviceAuthorizedRef.current || syncingRef.current ||
        (!Capacitor.isNativePlatform() && !navigator.onLine)) return;
    syncingRef.current = true;
    try {
      const samples = await readGpsSamples(ownerId);
      if (Capacitor.isNativePlatform()) {
        const telemetryPending = samples.filter((sample) => sample.status !== "synced" && !sample.telemetry_synced);
        if (telemetryPending.length) {
          try {
            await postNativeTelemetryBatch(token, ownerId, telemetryPending.slice(0, 500), currentSession, await getTrackingDeviceIdentity());
            await Promise.all(telemetryPending.slice(0, 500).map((sample) =>
              updateGpsSample(sample.id, { telemetry_synced: true, telemetry_synced_at: Date.now() })
            ));
          } catch (telemetryError) {
            // The existing authoritative WFH tracking endpoint below remains
            // responsible for geofence state. Keep telemetry queued for retry.
            if (import.meta.env.DEV) console.warn("[WFH] Native telemetry batch deferred", telemetryError);
          }
        }
      }
      for (const sample of samples) {
        if (sample.status === "synced") continue;
        await updateGpsSample(sample.id, { status: "syncing", last_error: "" });
        try {
          const result = await postJson("/wfh/tracking/update", token, {
            session_id: sample.session_id,
            attendance_date: sample.attendance_date,
            client_event_id: sample.id,
            latitude: sample.latitude,
            longitude: sample.longitude,
            accuracy_m: sample.accuracy_m,
            location_timestamp: sample.captured_at,
            location_age_ms: sample.location_age_ms,
            speed: sample.speed,
            altitude: sample.altitude,
            offline_sync: sample.offline_sync ||
              sample.session_id !== currentSession?.session_id ||
              Date.now() - sample.captured_at > 120000,
            device_source: sample.device_source || "web_browser",
            ...(await getTrackingDeviceIdentity()),
          });
          if (result.tracking_status === "gps_inaccurate") {
            await updateGpsSample(sample.id, {
              status: "failed",
              last_error: "GPS accuracy exceeds the allowed limit; this reading was not recorded.",
            });
            setGpsTracking((current) => ({
              ...current,
              status: "gps_inaccurate",
              message: "GPS accuracy is insufficient. Enable precise location and wait for a better reading.",
            }));
          } else {
            await updateGpsSample(sample.id, { status: "synced", synced_at: Date.now(), last_error: "" });
            if (result.historical_sync) continue;
            setGpsTracking((current) => ({
              ...current,
              status: result.tracking_status || "available",
              distance_m: result.distance_m ?? current.distance_m,
              radius_m: result.radius_m ?? current.radius_m,
              last_update_at: result.last_update_at || new Date().toISOString(),
              process_state: "running",
              message: result.tracking_status === "outside"
                ? "Your latest verified location is outside the approved WFH area. Return to the approved area or contact HR if this is incorrect."
                : result.tracking_status === "within_radius"
                  ? "Your latest verified location is inside the approved WFH area."
                  : "Your GPS location has been securely synchronized with HRMS.",
            }));
          }
        } catch (error) {
          const statusCode = Number(error?.status || 0);
          const networkFailure = error instanceof TypeError ||
            (!Capacitor.isNativePlatform() && !navigator.onLine) ||
            /network|timeout|connection|internet|offline/i.test(error?.message || "");
          const retryable = networkFailure || statusCode >= 500 || statusCode === 408 || statusCode === 429;
          const category = statusCode === 401 ? "Authentication expired. Sign in again to resume secure GPS synchronization." :
            statusCode === 403 ? "WFH device is not authorized for this tracking session. Reopen WFH Attendance to re-authorize the registered device." :
            statusCode === 409 ? "The WFH tracking session is no longer active. Refresh WFH Attendance before synchronizing queued samples." :
            statusCode === 422 ? "The backend rejected an invalid GPS sample. The sample was retained for diagnosis and will not be retried automatically." :
            networkFailure ? "Network disconnected. GPS samples remain queued on this device." :
            statusCode >= 500 ? "HRMS backend is temporarily unavailable. GPS samples remain queued for retry." :
            (error?.message || "GPS synchronization failed.");
          const categoryWithCode = statusCode > 0 ? `${category} (HTTP ${statusCode})` : category;
          await updateGpsSample(sample.id, {
            status: retryable ? "pending" : "failed",
            attempts: (sample.attempts || 0) + 1,
            next_retry_at: Date.now() + Math.min(15 * 60 * 1000, 1000 * (2 ** Math.min((sample.attempts || 0) + 1, 10))),
            last_error: categoryWithCode,
          });
          setGpsTracking((current) => ({
            ...current,
            status: statusCode === 401 ? "authentication_expired" :
              statusCode === 403 ? "device_blocked" :
              statusCode === 422 ? "invalid_payload" :
              retryable ? "offline" : "unavailable",
            process_state: retryable ? "queued_offline" : "error",
            online: !networkFailure,
            last_http_status: statusCode || null,
            message: categoryWithCode,
          }));
          if (networkFailure || statusCode >= 500 || statusCode === 408 || statusCode === 429) break;
        }
      }
    } finally {
      syncingRef.current = false;
      await updateQueueSummary();
    }
  }, [ownerId, token, updateQueueSummary]);

  const refreshActiveSession = useCallback(async () => {
    if (!token || !eligibleRole) {
      setActiveSession(null);
      return;
    }
    try {
      const response = await fetch(`${HRONE_API_BASE}/api/attendance/wfh/me`, {
        cache: "no-store",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) {
        if (response.status === 401) window.dispatchEvent(new Event("hrms-authentication-expired"));
        setActiveSession(null);
        return;
      }
      const data = await response.json();
      const sessions = data?.attendance?.wfh_sessions || [];
      const active = [...sessions].reverse().find((item) => item?.session_id && !item?.check_out_at);
      // GPS Track off: no location request and no tracking. Rechecked every
      // minute, so switching it on or off mid-session takes effect.
      gpsTrackEnabledRef.current = data?.gps_track_enabled === true && data?.wfh_gps_tracking_globally_enabled === true;
      if (active && gpsTrackEnabledRef.current && !liveTrackingSupported()) {
        setGpsTracking((current) => ({ ...current, status: "unavailable", message: LIVE_TRACKING_UNAVAILABLE_MESSAGE }));
      }
      const next = active && gpsTrackEnabledRef.current && liveTrackingSupported() ? {
        session_id: String(active.session_id),
        attendance_date: String(data?.attendance?.attendance_date || ""),
      } : null;
      if (next) {
        localStorage.setItem(ACTIVE_SESSION_KEY, JSON.stringify({ owner_id: ownerId, ...next }));
      } else {
        localStorage.removeItem(ACTIVE_SESSION_KEY);
        // The session ended elsewhere (another device, automatic absence or
        // day completion) or GPS Track is off. Never leave the native service running.
        void stopNativeTracking();
      }
      setActiveSession((current) => current?.session_id === next?.session_id ? current : next);
    } catch (error) {
      try {
        const saved = JSON.parse(localStorage.getItem(ACTIVE_SESSION_KEY) || "null");
        if (saved?.owner_id === ownerId && saved?.session_id) {
          setActiveSession((current) => current?.session_id === saved.session_id ? current : {
            session_id: saved.session_id,
            attendance_date: String(saved.attendance_date || ""),
          });
        }
      } catch {
        setGpsTracking((current) => ({
          ...current,
          status: "unavailable",
          message: "Unable to restore the saved WFH tracking session.",
        }));
      }
      setGpsTracking((current) => ({
        ...current,
        status: current.status === "stopped" ? "unavailable" : current.status,
        message: error?.message || "Unable to check the active WFH session.",
      }));
    }
  }, [eligibleRole, ownerId, token]);

  // options.eventId: reuse the native reading's uuid, so the server stores a
  // reading once whichever path (native uploader or app) delivers it first.
  // options.historical: a reading taken earlier and still queued on the
  // phone; it is not subject to the live-reading interval.
  const receivePosition = useCallback(async (position, trackingSession, options = {}) => {
    const coords = position?.coords || position;
    const latitude = Number(coords?.latitude);
    const longitude = Number(coords?.longitude);
    const accuracy = Number(coords?.accuracy);
    const capturedAt = Number(position?.timestamp || coords?.time || Date.now());
    if (!Number.isFinite(latitude) || !Number.isFinite(longitude) ||
        latitude < -90 || latitude > 90 || longitude < -180 || longitude > 180 ||
        !Number.isFinite(accuracy) || accuracy <= 0 || !Number.isFinite(capturedAt)) {
      return;
    }
    if (!options.historical) {
      const minimumInterval = Capacitor.isNativePlatform() ? NATIVE_REPORT_INTERVAL_MS : WEB_REPORT_INTERVAL_MS;
      if (Date.now() - lastCaptureRef.current < minimumInterval) return;
      lastCaptureRef.current = Date.now();
    }
    const eventId = options.eventId || createGpsEventId(trackingSession.session_id, capturedAt, latitude, longitude);
    const isOnline = Capacitor.isNativePlatform() || navigator.onLine;
    try {
      await saveGpsSample({
        id: eventId,
        owner_id: ownerId,
        session_id: trackingSession.session_id,
        attendance_date: trackingSession.attendance_date,
        latitude,
        longitude,
        accuracy_m: accuracy,
        captured_at: capturedAt,
        location_age_ms: Math.max(0, Date.now() - capturedAt),
        speed: Number.isFinite(coords?.speed) && coords.speed >= 0 ? coords.speed : null,
        altitude: Number.isFinite(coords?.altitude) ? coords.altitude : null,
        offline_sync: !isOnline,
        status: "pending",
        attempts: 0,
        captured_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || null,
        device_source: Capacitor.isNativePlatform()
          ? `${Capacitor.getPlatform()}_app`
          : "web_browser",
      });
      setGpsTracking((current) => ({
        ...current,
        status: isOnline ? "connecting" : "offline",
        process_state: isOnline ? "synchronizing" : "queued_offline",
        online: isOnline,
        permission: "granted",
        message: isOnline ? "GPS reading captured; synchronizing securely." : "Internet is unavailable. GPS reading is saved locally for synchronization.",
      }));
      await updateQueueSummary();
      if (isOnline && !options.deferSync) await syncPending(trackingSession);
    } catch (error) {
      setGpsTracking((current) => ({
        ...current,
        status: "unavailable",
        message: error?.message || "Unable to persist the GPS reading securely.",
      }));
    }
  }, [ownerId, syncPending, updateQueueSummary]);

  useEffect(() => {
    refreshActiveSession();
    const interval = window.setInterval(refreshActiveSession, 60000);
    const onSessionUpdate = (event) => {
      const { action, attendance } = event.detail || {};
      if (action === "check_out") {
        localStorage.removeItem(ACTIVE_SESSION_KEY);
        sessionRef.current = null;
        deviceAuthorizedRef.current = false;
        setActiveSession(null);
        void stopNativeTracking();
        return;
      }
      if (action === "check_in") {
        const sessions = attendance?.wfh_sessions || [];
        const active = [...sessions].reverse().find((item) => item?.session_id && !item?.check_out_at);
        if (active && gpsTrackEnabledRef.current) {
          const next = {
            session_id: String(active.session_id),
            attendance_date: String(attendance?.attendance_date || ""),
          };
          lastCaptureRef.current = 0;
          localStorage.setItem(ACTIVE_SESSION_KEY, JSON.stringify({ owner_id: ownerId, ...next }));
          sessionRef.current = next;
          deviceAuthorizedRef.current = false;
          setActiveSession(next);
          return;
        }
      }
      void refreshActiveSession();
    };
    const onOnline = () => {
      setGpsTracking((current) => ({ ...current, online: true }));
      if (sessionRef.current) syncPending(sessionRef.current);
    };
    const onOffline = () => setGpsTracking((current) => ({
      ...current,
      online: false,
      status: current.status === "stopped" ? "stopped" : "offline",
      message: current.status === "stopped"
        ? current.message
        : "Internet is unavailable. GPS readings will be stored locally and synchronized when online.",
    }));
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    window.addEventListener("hrms-wfh-session-updated", onSessionUpdate);
    return () => {
      window.clearInterval(interval);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      window.removeEventListener("hrms-wfh-session-updated", onSessionUpdate);
    };
  }, [refreshActiveSession, syncPending]);

  useEffect(() => {
    sessionRef.current = activeSession;
    if (!activeSession || !token || !ownerId || !liveTrackingSupported()) {
      if (!token) void stopNativeTracking();
      deviceAuthorizedRef.current = false;
      setGpsTracking((current) => ({
        ...current,
        status: "stopped",
        message: "GPS tracking starts after a successful WFH Check-In.",
      }));
      return undefined;
    }

    let disposed = false;
    // Time of the last native reading (heartbeat fallback, see onHeartbeat).
    let lastNativeLocationAt = 0;
    let nativeListenerId;
    let nativeMotionListenerId;
    let nativeHeartbeatListenerId;
    let nativeConnectivityListenerId;
    let nativeHttpListenerId;
    let nativeProviderListenerId;
    let nativeAuthorizationListenerId;
    let webWatchId;
    let heartbeat;
    let nativeQuarantineInProgress = false;

    const quarantineInvalidNativeBatch = async (responseText) => {
      if (nativeQuarantineInProgress || typeof responseText !== "string") return;
      let invalidIndexes = [];
      let validationMessage = "Backend rejected a native GPS sample.";
      try {
        const body = JSON.parse(responseText);
        const errors = body?.detail?.errors || [];
        invalidIndexes = [...new Set(errors
          .map((item) => String(item.field || "").match(/^locations\.(\d+)(?:\.|$)/)?.[1])
          .filter((value) => value != null)
          .map(Number))];
        if (errors.length) {
          validationMessage = errors.map((item) => `${item.field || "GPS sample"}: ${item.message || "invalid"}`).join("; ");
        }
      } catch {
        return;
      }
      // Only quarantine records whose exact batch index is identified by the
      // backend. Unknown 422 responses remain in the native durable queue.
      if (!invalidIndexes.length) return;
      nativeQuarantineInProgress = true;
      try {
        const queued = await BackgroundGeolocation.getLocations();
        for (const index of invalidIndexes) {
          const record = queued?.[index];
          if (!record?.uuid) continue;
          const coords = record.coords || {};
          const capturedAt = record.timestamp ? Date.parse(record.timestamp) : NaN;
          const rawBattery = record.battery?.level ?? record.battery;
          const batteryValue = Number(rawBattery);
          // Save the non-secret GPS facts locally before removing the invalid
          // native record, so a permanently malformed sample is not silently lost.
          await saveGpsSample({
            id: `native-quarantine-${record.uuid}`,
            owner_id: ownerId,
            session_id: record.extras?.session_id || null,
            latitude: coords.latitude != null && Number.isFinite(Number(coords.latitude)) ? Number(coords.latitude) : null,
            longitude: coords.longitude != null && Number.isFinite(Number(coords.longitude)) ? Number(coords.longitude) : null,
            accuracy_m: coords.accuracy != null && Number.isFinite(Number(coords.accuracy)) ? Number(coords.accuracy) : null,
            captured_at: Number.isFinite(capturedAt) ? capturedAt : null,
            battery: rawBattery != null && Number.isFinite(batteryValue) ? batteryValue : null,
            is_moving: Boolean(record.is_moving),
            is_mock: Boolean(record.is_mock),
            device_source: "android_native_quarantined",
            status: "failed",
            attempts: 0,
            last_error: validationMessage,
            quarantined_at: Date.now(),
          });
          await BackgroundGeolocation.destroyLocation(record.uuid);
        }
        await updateQueueSummary();
      } catch (quarantineError) {
        if (import.meta.env.DEV) {
          console.warn("[WFH GPS] Invalid native samples remain queued because local quarantine failed.");
        }
      } finally {
        nativeQuarantineInProgress = false;
      }
    };
    const reportedProviderState = { permissionDenied: null, locationOff: null };
    const reportDeviceEvent = async (deviceEvent) => {
      if (disposed || !deviceAuthorizedRef.current) return;
      try {
        const identity = await getTrackingDeviceIdentity();
        await postJson("/wfh/tracking/device-event", token, {
          session_id: activeSession.session_id,
          device_id: identity.device_id,
          device_token: identity.device_token,
          event: deviceEvent,
          occurred_at: new Date().toISOString(),
        });
      } catch {
        // Informational only: if this report is lost, the existing
        // "GPS unavailable" alert still covers the gap.
      }
    };
    let appStateListener;
    let blockedByDeviceSettings = false;
    let lastStatusRefresh = 0;
    const refreshServerStatus = async (force = false) => {
      if (!isAndroidNative() || disposed) return;
      if (!force && Date.now() - lastStatusRefresh < NATIVE_STATUS_REFRESH_MS) return;
      lastStatusRefresh = Date.now();
      try {
        const tracking = await fetchTrackingStatus(token, activeSession.session_id);
        if (!tracking || disposed) return;
        setGpsTracking((current) => ({
          ...current,
          status: tracking.tracking_status || current.status,
          distance_m: tracking.distance_m ?? current.distance_m,
          radius_m: tracking.radius_m ?? current.radius_m,
          last_update_at: tracking.last_update_at || current.last_update_at,
          process_state: "running",
          message: trackingStatusMessage(tracking.tracking_status),
        }));
      } catch { /* status refresh is informational only */ }
    };
    const applyBackgroundPermission = (authorizationStatus) => {
      if (disposed) return;
      const backgroundPermission = backgroundPermissionFromStatus(authorizationStatus);
      setGpsTracking((current) => ({
        ...current,
        background_permission: backgroundPermission,
        message: backgroundPermission === "always" ? withoutWhenInUseWarning(current.message) : current.message,
      }));
    };
    // Returns true (and stops the native service) when the server has already
    // stopped tracking for this session. Network errors return false so a
    // temporary outage never stops tracking.
    const stopIfServerStopped = async (trackingSession) => {
      if (!isAndroidNative() || !trackingSession?.session_id) return false;
      const tracking = await fetchTrackingStatus(token, trackingSession.session_id).catch(() => null);
      if (tracking?.tracking_status !== "stopped" || disposed) return false;
      deviceAuthorizedRef.current = false;
      await stopNativeTracking();
      setGpsTracking((current) => ({
        ...current,
        status: "stopped",
        process_state: "stopped",
        active_session_status: "unknown",
        message: tracking.device_revoked || tracking.stop_reason === "admin_device_revoked"
          ? "HR Admin revoked GPS tracking on this device. Contact HR if this is unexpected."
          : "GPS tracking has stopped for this WFH session.",
      }));
      return true;
    };
    // On Android the native service persists and uploads every fix itself,
    // including while the WebView is suspended. While HR One is open the same
    // reading is also sent through the app's own connection, under the native
    // uuid: the server keeps one copy per uuid, so whichever path arrives
    // first wins. Without this second path a silent native uploader left the
    // session "GPS Unavailable" although the phone had a fix.
    let lastAppDeliveryAt = 0;
    const noteNativeLocation = (location) => {
      if (disposed) return;
      lastNativeLocationAt = Date.now();
      setGpsTracking((current) => ({
        ...current,
        permission: "granted",
        process_state: current.process_state === "queued_offline" ? "queued_offline" : "running",
      }));
      const reading = location ? nativeRecordToReading(location) : null;
      if (!reading || !deviceAuthorizedRef.current) return;
      lastAppDeliveryAt = Date.now();
      void receivePosition(reading.position, activeSession, { eventId: reading.uuid });
    };
    // Sends readings still waiting in the native queue for this session
    // through the app's connection, then removes the ones the server
    // accepted from the native queue. Readings of another employee or
    // session are left alone (the check-in step clears those).
    let draining = false;
    const drainNativeQueue = async () => {
      if (!isAndroidNative() || disposed || draining || !deviceAuthorizedRef.current) return;
      draining = true;
      try {
        const records = await BackgroundGeolocation.getLocations().catch(() => []);
        const drained = new Set();
        for (const record of (records || []).slice(0, 500)) {
          const reading = nativeRecordToReading(record);
          if (!reading) continue;
          if (String(reading.extras.session_id || "") !== String(activeSession.session_id) ||
              String(reading.extras.employee_id || "") !== String(ownerId)) continue;
          drained.add(reading.uuid);
          await receivePosition(reading.position, activeSession, { eventId: reading.uuid, historical: true, deferSync: true });
        }
        if (!drained.size || disposed) return;
        await syncPending(activeSession);
        const samples = await readGpsSamples(ownerId, activeSession.session_id);
        for (const sample of samples) {
          if (sample.status === "synced" && drained.has(sample.id)) {
            await BackgroundGeolocation.destroyLocation(sample.id).catch(() => {});
          }
        }
      } catch (drainError) {
        if (import.meta.env.DEV) console.warn("[WFH GPS] Native queue drain deferred", drainError);
      } finally {
        draining = false;
      }
    };
    // While HR One is open, make sure a reading reaches the server at least
    // once a minute even if the native service delivers nothing.
    const takeForegroundReading = async () => {
      if (!isAndroidNative() || disposed || !deviceAuthorizedRef.current) return;
      if (Date.now() - lastAppDeliveryAt < 60000) return;
      try {
        const location = await BackgroundGeolocation.getCurrentPosition({
          samples: 1, persist: true, timeout: 30, desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High,
        });
        noteNativeLocation(location);
      } catch {
        // The native provider failed: fall back to the WebView geolocation.
        const position = await Geolocation.getCurrentPosition({ enableHighAccuracy: true, timeout: 20000, maximumAge: 0 }).catch(() => null);
        if (position && !disposed) {
          lastAppDeliveryAt = Date.now();
          void receivePosition(position, activeSession);
        }
      }
      void drainNativeQueue();
    };
    const onPosition = (position, error) => {
      if (disposed) return;
      if (error) {
        setGpsTracking((current) => ({
          ...current,
          status: (error?.code === 1 || error?.code === "NOT_AUTHORIZED") ? "permission_denied" : "unavailable",
          permission: (error?.code === 1 || error?.code === "NOT_AUTHORIZED") ? "denied" : current.permission,
          message: formatGpsError(error),
        }));
        return;
      }
      if (position) void receivePosition(position, activeSession);
    };

    const start = async () => {
      let backgroundNotificationWarning = "";
      deviceAuthorizedRef.current = false;
      blockedByDeviceSettings = false;
      setGpsTracking((current) => ({ ...current, status: "connecting", permission: "checking", message: "HRMS needs Location permission to track this active WFH session. Your device or browser may ask you to allow location access." }));
      // Tracking is registered only after permission and Location Services
      // are confirmed, so no device lock is claimed for a phone that cannot
      // actually report GPS.
      if (Capacitor.isNativePlatform()) {
        try {
          let permission = await Geolocation.checkPermissions();
          if (permission.location !== "granted" && permission.location !== "deniedForever") {
            permission = await Geolocation.requestPermissions();
          }
          if (permission.location !== "granted") {
            blockedByDeviceSettings = true;
            setGpsTracking((current) => ({
              ...current,
              status: "permission_denied",
              permission: "denied",
              process_state: "blocked",
              message: permission.location === "deniedForever"
                ? "Location permission is blocked. Open Android Settings > Apps > HR One > Permissions > Location, choose Allow all the time and turn on Use precise location."
                : "Location permission was not granted. Allow precise location for HR One, then return to the app to start GPS tracking.",
            }));
            return;
          }
          if (isAndroidNative()) {
            const readiness = await WfhBackgroundSettings.getReadiness().catch(() => null);
            if (readiness && !readiness.locationEnabled) {
              blockedByDeviceSettings = true;
              setGpsTracking((current) => ({
                ...current,
                status: "location_disabled",
                permission: "granted",
                process_state: "blocked",
                message: "Your phone's Location is turned off. Turn on Location (GPS); tracking starts automatically when you return to HR One.",
              }));
              if (window.confirm("Your phone's Location (GPS) is turned off, so WFH GPS tracking cannot start. Open Location settings now?")) {
                await WfhBackgroundSettings.openLocationSettings().catch(() => null);
              }
              return;
            }
          }
        } catch (permissionError) {
          blockedByDeviceSettings = true;
          setGpsTracking((current) => ({
            ...current,
            status: "permission_denied",
            permission: "unknown",
            process_state: "blocked",
            message: formatGpsError(permissionError),
          }));
          return;
        }
      }
      try {
        const deviceIdentity = await getTrackingDeviceIdentity();
        const registration = await postJson("/wfh/tracking/start", token, { session_id: activeSession.session_id, ...deviceIdentity });
        deviceAuthorizedRef.current = true;
        if (isAndroidNative()) {
          // Lets the server wake this phone if HR One is closed mid-shift.
          void registerWakePushToken(postJson, token, activeSession.session_id, deviceIdentity.device_id);
        }
        setGpsTracking((current) => ({
          ...current,
          device_name: registration.device_name || deviceIdentity.device_name,
          device_type: registration.device_type || deviceIdentity.device_type,
          active_session_status: "active",
          process_state: "starting",
          message: "GPS Tracking is running on this device.",
        }));
      } catch (error) {
        deviceAuthorizedRef.current = false;
        setGpsTracking((current) => ({
          ...current,
          status: "device_blocked",
          active_session_status: "owned_by_another_device",
          process_state: "blocked",
          device_name: error.message?.match(/another device:\s*(.*?)\. Please use/i)?.[1] || "",
          message: error.message || "This device is not authorized for GPS tracking.",
        }));
        return;
      }
      try {
        if (Capacitor.isNativePlatform()) {
          let permission = await Geolocation.checkPermissions();
          if (permission.location !== "granted" && permission.location !== "deniedForever") {
            // A previous denial is not necessarily permanent. Re-request the
            // foreground location permission rather than silently abandoning
            // tracking; the background watcher then handles its own Android
            // background-location permission flow.
            permission = await Geolocation.requestPermissions();
          }
          if (permission.location !== "granted") {
            setGpsTracking((current) => ({
              ...current,
              status: "permission_denied",
              permission: "denied",
              message: permission.location === "deniedForever"
                ? "Location permission is permanently denied. Open Android Settings, allow precise location for HRMS, and enable background location for screen-off tracking."
                : "Location permission was not granted. Allow precise location for HRMS and enable background location for screen-off tracking.",
            }));
            return;
          }
          if (Capacitor.getPlatform() === "android") {
            // Ask Android, with the employee's explicit approval, to exempt
            // HRMS from Doze battery optimization while a WFH session is active.
            // OEM-specific Auto Launch controls (e.g. OPPO ColorOS) still need
            // the employee to enable the vendor setting manually.
            try {
              const batteryResult = await WfhBackgroundSettings.requestBatteryOptimizationExemption();
              if (batteryResult?.supported && !batteryResult?.alreadyExempt) {
                backgroundNotificationWarning = "Approve the Android battery-optimization request. On OPPO phones, also enable Auto Launch and allow background activity for HRMS in Settings > Apps > HRMS > Battery usage / Auto launch.";
              }
            } catch (batteryError) {
              backgroundNotificationWarning = "For reliable screen-off GPS, allow HRMS to run without battery restrictions. On OPPO phones, enable Auto Launch and background activity in Settings > Apps > HRMS.";
            }
            // Phone-maker settings (Auto launch, background activity ...) are
            // handled by the readiness checklist before check-in (WfhPhoneReadiness).
            const notificationPermission = await LocalNotifications.requestPermissions();
            if (notificationPermission.display !== "granted") {
              backgroundNotificationWarning = [backgroundNotificationWarning, "Allow notifications so Android can show the required background-tracking notice."].filter(Boolean).join(" ");
              setGpsTracking((current) => ({
                ...current,
                message: `Location is active while HRMS is open. ${backgroundNotificationWarning}`,
              }));
            }
          }
          if (Capacitor.getPlatform() === "android") {
            const locationSubscription = BackgroundGeolocation.onLocation(
              (location) => {
                // The SDK emits temporary accuracy samples with sample=true.
                // They are not persisted server records and must not be copied
                // into the application outbox as duplicate/stale GPS points.
                if (location?.sample) return;
                noteNativeLocation(location);
              },
              (error) => onPosition(null, error),
            );
            nativeListenerId = locationSubscription;
            nativeMotionListenerId = BackgroundGeolocation.onMotionChange((event) => {
              setGpsTracking((current) => ({
                ...current,
                is_moving: Boolean(event.isMoving),
                process_state: event.isMoving ? "moving_high_accuracy" : "stationary_heartbeat",
              }));
            });
            nativeHeartbeatListenerId = BackgroundGeolocation.onHeartbeat(() => {
              // Tracking already asks for a reading every minute: take an
              // extra fix only when none has arrived for 90 seconds.
              void forceContinuousTracking();
              if (Date.now() - lastNativeLocationAt < 90000) return;
              void BackgroundGeolocation.getCurrentPosition({ samples: 1, persist: true, timeout: 30, desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High }).catch(() => {});
            });
            nativeConnectivityListenerId = BackgroundGeolocation.onConnectivityChange((event) => {
              if (event?.connected) {
                void BackgroundGeolocation.sync().catch(() => {});
                if (sessionRef.current) void syncPending(sessionRef.current);
              }
            });
            nativeHttpListenerId = BackgroundGeolocation.onHttp((event) => {
              const statusCode = Number(event?.status || 0);
              if (event?.success) {
                setGpsTracking((current) => ({
                  ...current,
                  online: true,
                  last_update_at: new Date().toISOString(),
                  process_state: "running",
                }));
                // The server no longer has an active session for this device:
                // re-check the attendance state, which stops the native
                // service when no WFH session is open.
                if (trackingInactiveInResponse(event?.responseText)) {
                  // Covers sign-out or HR revocation too, where the attendance
                  // session stays open and refreshActiveSession alone would
                  // leave the service running.
                  void refreshActiveSession();
                  void stopIfServerStopped(activeSession);
                } else void refreshServerStatus();
                return;
              }
              let serverValidationMessage = "";
              if (statusCode === 422 && typeof event?.responseText === "string") {
                void quarantineInvalidNativeBatch(event.responseText);
                try {
                  const body = JSON.parse(event.responseText);
                  const fields = body?.detail?.errors?.map((item) => item.field).filter(Boolean) || [];
                  serverValidationMessage = fields.length
                    ? `Invalid GPS fields: ${fields.join(", ")}.`
                    : (body?.detail?.message || "");
                } catch { /* Keep the generic safe validation message. */ }
              }
              const message = statusCode === 401
                ? "Native GPS upload authentication expired. Reopen HRMS to refresh your secure session."
                : statusCode === 403
                  ? "Native GPS upload was rejected because this device or WFH session is not authorized. Reopen WFH Attendance to re-authorize."
                  : statusCode === 422
                    ? `The server rejected a native GPS payload. ${serverValidationMessage} The native queue is retained for diagnosis.`
                    : statusCode >= 500 || statusCode === 0
                      ? "The GPS server is temporarily unavailable. Native GPS samples remain queued for retry."
                      : `Native GPS upload failed (HTTP ${statusCode}).`;
              const messageWithCode = statusCode > 0 && !message.includes(`HTTP ${statusCode}`)
                ? `${message} (HTTP ${statusCode})`
                : message;
              setGpsTracking((current) => ({
                ...current,
                last_http_status: statusCode || null,
                status: statusCode === 401 ? "authentication_expired" :
                  statusCode === 403 ? "device_blocked" :
                  statusCode === 422 ? "invalid_payload" :
                  statusCode >= 500 || statusCode === 0 ? "offline" : "unavailable",
                process_state: "queued_offline",
                message: messageWithCode,
              }));
              // A refused or failed native upload: deliver this session's
              // queued readings through the app's own connection instead.
              if (statusCode !== 422) void drainNativeQueue();
              if (import.meta.env.DEV) {
                console.warn("[WFH GPS] Native HTTP upload rejected", {
                  status: statusCode,
                  success: Boolean(event?.success),
                });
              }
            });
            nativeAuthorizationListenerId = BackgroundGeolocation.onAuthorization((event) => {
              if (event?.success) {
                setGpsTracking((current) => ({
                  ...current,
                  status: "connecting",
                  process_state: "running",
                  message: "Native GPS authorization refreshed securely.",
                }));
              } else if (import.meta.env.DEV) {
                console.warn("[WFH GPS] Native authorization refresh failed.");
              }
            });
            nativeProviderListenerId = BackgroundGeolocation.onProviderChange((event) => {
              // Tell HRMS when Location or the location permission changes during
              // the session; HR sees it in the incident register. Only changes
              // are reported, never the same state twice in a row.
              const permissionDenied = event?.status === BackgroundGeolocation.AuthorizationStatus.Denied;
              const deviceEvents = [];
              if (permissionDenied !== reportedProviderState.permissionDenied) {
                if (permissionDenied || reportedProviderState.permissionDenied !== null) {
                  deviceEvents.push(permissionDenied ? "permission_revoked" : "permission_granted");
                }
                reportedProviderState.permissionDenied = permissionDenied;
              }
              const locationOff = event?.enabled === false;
              if (!permissionDenied && locationOff !== reportedProviderState.locationOff) {
                if (locationOff || reportedProviderState.locationOff !== null) {
                  deviceEvents.push(locationOff ? "location_disabled" : "location_enabled");
                }
                reportedProviderState.locationOff = locationOff;
              }
              deviceEvents.forEach((deviceEvent) => { void reportDeviceEvent(deviceEvent); });
              applyBackgroundPermission(event?.status);
              if (permissionDenied) {
                setGpsTracking((current) => ({
                  ...current,
                  status: "permission_denied",
                  permission: "denied",
                  message: "Location permission for HR One was turned off. Open Android Settings > Apps > HR One > Permissions > Location and choose Allow all the time to resume WFH GPS tracking.",
                }));
              } else if (event?.enabled === false) {
                setGpsTracking((current) => ({
                  ...current,
                  status: "location_disabled",
                  message: "Your phone's Location is turned off. Turn it back on to resume WFH GPS tracking.",
                }));
              } else if (event?.enabled === true) {
                // Location came back: take a fresh fix immediately instead of
                // waiting for the next scheduled update.
                setGpsTracking((current) => ({
                  ...current,
                  status: "connecting",
                  permission: "granted",
                  message: "Location is back on. Resuming WFH GPS tracking.",
                }));
                void BackgroundGeolocation.getCurrentPosition({ samples: 1, persist: true, timeout: 30, desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High }).catch(() => {});
              }
            });
            await configureNativeBackgroundGeolocation(token, ownerId, activeSession, deviceIdentity);
            // Readings left from another account or an earlier session must
            // not sit ahead of this session's readings in the upload queue.
            await clearNativeQueueIfOwnerChanged(ownerId, activeSession.session_id);
            const state = await BackgroundGeolocation.getState();
            if (!state.enabled) await BackgroundGeolocation.start();
            await forceContinuousTracking();
            // start() asks for "Allow all the time". If the employee chose
            // "While using the app", Android stops location updates once the
            // screen is off, so say so instead of showing tracking as healthy.
            const providerState = await BackgroundGeolocation.getProviderState().catch(() => null);
            const backgroundPermission = backgroundPermissionFromStatus(providerState?.status);
            setGpsTracking((current) => ({ ...current, background_permission: backgroundPermission }));
            if (backgroundPermission === "when_in_use") {
              backgroundNotificationWarning = [backgroundNotificationWarning, WHEN_IN_USE_MESSAGE].filter(Boolean).join(" ");
            }
            // persist:true queues the fix natively; autoSync uploads it.
            await BackgroundGeolocation.getCurrentPosition({
              samples: 1,
              persist: true,
              timeout: 30,
              desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High,
            }).then((location) => noteNativeLocation(location)).catch((error) => onPosition(null, error));
            void drainNativeQueue();
            void refreshServerStatus(true);
          } else {
            nativeListenerId = await BackgroundGeolocation.addWatcher({
              backgroundTitle: "HRMS WFH tracking",
              backgroundMessage: "WFH location monitoring is active.",
              requestPermissions: true,
              stale: false,
              distanceFilter: 0,
            }, onPosition);
          }
        } else if ("geolocation" in navigator) {
          webWatchId = navigator.geolocation.watchPosition(
            (position) => onPosition(position, null),
            (error) => onPosition(null, error),
            { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 },
          );
        } else {
          onPosition(null, new Error("This browser does not support GPS tracking."));
          return;
        }
        if (isAndroidNative()) heartbeat = window.setInterval(() => { void takeForegroundReading(); }, NATIVE_REPORT_INTERVAL_MS);
        else heartbeat = window.setInterval(() => {
          if (Capacitor.isNativePlatform()) {
            // Foreground refresh supplements the native background watcher.
            // A one-off WebView/provider timeout must not overwrite a valid
            // background-watcher status with "GPS unavailable".
            Geolocation.getCurrentPosition({ enableHighAccuracy: true, timeout: 20000, maximumAge: 0 })
              .then((position) => onPosition(position, null))
              .catch(() => {});
          } else {
            navigator.geolocation.getCurrentPosition(
              (position) => onPosition(position, null),
              (error) => onPosition(null, error),
              { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 },
            );
          }
        }, Capacitor.isNativePlatform() ? NATIVE_REPORT_INTERVAL_MS : WEB_REPORT_INTERVAL_MS);
        setGpsTracking((current) => ({
          ...current,
          status: (Capacitor.isNativePlatform() || navigator.onLine) ? "connecting" : "offline",
          permission: "granted",
          online: Capacitor.isNativePlatform() || navigator.onLine,
          message: backgroundNotificationWarning
            ? `Location is active while HRMS is open. ${backgroundNotificationWarning}`
            : (Capacitor.isNativePlatform() || navigator.onLine)
              ? "GPS tracking is active."
              : "GPS tracking is active offline; readings will synchronize later.",
        }));
        await syncPending(activeSession);
      } catch (error) {
        setGpsTracking((current) => ({
          ...current,
          status: "unavailable",
          permission: "unknown",
          message: formatGpsError(error),
        }));
      }
    };
    start();

    if (Capacitor.isNativePlatform()) {
      const refreshOnResume = () => {
        void (async () => {
          const current = sessionRef.current;
          if (current && !deviceAuthorizedRef.current && blockedByDeviceSettings && !disposed) {
            // The employee returned from Settings: retry once permission or
            // Location Services may have been enabled.
            await start();
            return;
          }
          if (current && deviceAuthorizedRef.current) {
            // The service may have been stopped on purpose while the app was
            // closed (session ended elsewhere, HR revoked the device). Ask the
            // server before restarting it for the remembered session.
            if (await stopIfServerStopped(current)) return;
            // The permission may have changed in Settings while HR One was in
            // the background; refresh it rather than wait for an event.
            if (isAndroidNative()) {
              const providerState = await BackgroundGeolocation.getProviderState().catch(() => null);
              if (providerState) applyBackgroundPermission(providerState.status);
            }
            const currentDeviceIdentity = await getTrackingDeviceIdentity();
            await configureNativeBackgroundGeolocation(token, ownerId, current, currentDeviceIdentity);
            if (isAndroidNative()) {
              // Restart the service if Android stopped it while backgrounded.
              const state = await BackgroundGeolocation.getState().catch(() => null);
              if (state && !state.enabled) await BackgroundGeolocation.start().catch(() => {});
              await forceContinuousTracking();
              await BackgroundGeolocation.getCurrentPosition({ samples: 1, persist: true, timeout: 30, desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High })
                .then((location) => noteNativeLocation(location))
                .catch(() => {});
              // Readings recorded while the screen was off and not yet
              // uploaded by the native service go through the app now.
              await drainNativeQueue();
            } else {
              await BackgroundGeolocation.getCurrentPosition({ samples: 1, persist: true, timeout: 30, desiredAccuracy: BackgroundGeolocation.DesiredAccuracy.High })
                .then((location) => receivePosition({ coords: { latitude: location.coords.latitude, longitude: location.coords.longitude, accuracy: location.coords.accuracy, speed: location.coords.speed, altitude: location.coords.altitude }, timestamp: new Date(location.timestamp).getTime() }, current))
                .catch(() => {});
            }
            await BackgroundGeolocation.sync().catch(() => {});
            await syncPending(current);
            void refreshServerStatus(true);
          }
        })();
      };
      App.addListener("appStateChange", ({ isActive }) => {
        if (isActive) {
          void refreshActiveSession();
          refreshOnResume();
        }
      }).then((listener) => {
        if (disposed) listener.remove();
        else appStateListener = listener;
      }).catch((error) => {
        if (import.meta.env.DEV) console.warn("[WFH] App-state listener could not be registered", error);
      });
      // appStateChange already fires on resume; a separate "resume" listener
      // ran the restart twice (two device registrations, duplicate prompts).
    }

    return () => {
      disposed = true;
      if (nativeListenerId?.remove) nativeListenerId.remove();
      else if (nativeListenerId) void BackgroundGeolocation.removeWatcher({ id: nativeListenerId });
      nativeMotionListenerId?.remove?.();
      nativeHeartbeatListenerId?.remove?.();
      nativeConnectivityListenerId?.remove?.();
      nativeHttpListenerId?.remove?.();
      nativeProviderListenerId?.remove?.();
      nativeAuthorizationListenerId?.remove?.();
      appStateListener?.remove();
      if (webWatchId !== undefined && navigator.geolocation) navigator.geolocation.clearWatch(webWatchId);
      if (heartbeat) window.clearInterval(heartbeat);
    };
  }, [activeSession, ownerId, receivePosition, refreshActiveSession, syncPending, token]);

  useEffect(() => {
    window.__hroneFlushWfhGps = async () => {
      const current = sessionRef.current;
      if (current && deviceAuthorizedRef.current) await syncPending(current);
      if (Capacitor.isNativePlatform() && Capacitor.getPlatform() === "android") {
        try { await BackgroundGeolocation.sync(); } catch { /* native queue remains persisted for retry */ }
      }
    };
    return () => { delete window.__hroneFlushWfhGps; };
  }, [syncPending]);

  const value = useMemo(() => ({ gpsTracking, activeSession, openGpsSettings }), [activeSession, gpsTracking]);
  return <WfhGpsContext.Provider value={value}>{children}</WfhGpsContext.Provider>;
}

export function useWfhGpsTracking() {
  const context = useContext(WfhGpsContext);
  if (!context) throw new Error("useWfhGpsTracking must be used within WfhGpsProvider.");
  return context;
}

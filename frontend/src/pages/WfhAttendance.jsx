import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Capacitor } from "@capacitor/core";
import { WfhBackgroundSettings } from "../services/wfhBackgroundSettings.js";
import { liveTrackingSupported } from "../services/backgroundGeolocation.js";
import WfhPhoneReadiness from "../components/WfhPhoneReadiness.jsx";

import { Geolocation } from "@capacitor/geolocation";
import { LocalNotifications } from "@capacitor/local-notifications";
import { QRCodeSVG } from "qrcode.react";
import { HRONE_API_BASE } from "../config/api.js";
import { useWfhGpsTracking } from "../contexts/WfhGpsContext.jsx";
import WfhTimeline from "../components/WfhTimeline.jsx";
import WfhSessionDetailsModal from "../components/WfhSessionDetailsModal.jsx";
import MyWfhIncidents from "../components/MyWfhIncidents.jsx";
import WfhGuidanceViewer from "../components/WfhGuidanceViewer.jsx";
import WfhLeafletMap from "../components/WfhLeafletMap.jsx";
import { WfhPermissionSection, WfhRegistrationSection, SectionCard, StatusPill } from "../components/WfhSections.jsx";
import { getOrganizationTimezone } from "../services/organizationTime.js";
import { distanceBetweenWfhPoints, getOutsideApprovedAreaSegments, isValidWfhPoint } from "../services/wfhMap.js";
import useLiveRefresh from "../services/useLiveRefresh.js";
import { guidedCapture, loadFaceGuide } from "../services/faceGuide.js";

// Use the shared API base (same source as notifications, attendance, leave and
// payroll). The page previously derived its own base from the browser's
// protocol/host, which produced https://<LAN-IP>:8000 against a plain-HTTP
// backend and caused "Failed to fetch" / "Invalid HTTP request received".
const API_BASE_URL = HRONE_API_BASE;
const CONNECTION_ERROR_MESSAGE = "Unable to connect to the attendance server.";
const WFH_SECURE_CONTEXT_MESSAGE = "WFH face and GPS verification requires a secure browser connection. Open HRMS using its HTTPS address (not an HTTP LAN IP such as http://192.168.x.x:5173), then allow Camera and Location permissions.";
const NOT_AUTHORIZED_MESSAGE = "Your account is not authorized.";
const WFH_DISABLED_MESSAGE = "WFH attendance is not enabled.";
const configuredPublicFrontendUrl = (import.meta.env.VITE_PUBLIC_FRONTEND_URL || "").trim();
const configuredFrontendIsLocal = /^(https?:\/\/)?(localhost|127\.0\.0\.1)(:\d+)?$/i.test(
  configuredPublicFrontendUrl.replace(/\/+$/, ""),
);
const PUBLIC_FRONTEND_URL = (
  !configuredPublicFrontendUrl || configuredFrontendIsLocal
    ? window.location.origin
    : configuredPublicFrontendUrl
).replace(/\/+$/, "");
// Mobile GPS and desktop Wi-Fi location providers can take time to settle.
// This acquisition window does not relax any server-side accuracy, freshness,
// or approved-location radius validation.
const LOCATION_TIMEOUT_MS = 25000;
const LOCATION_QUICK_FIX_TIMEOUT_MS = 4500;
const LOCATION_MAX_AGE_MS = 10000;
// Re-read GPS before the final submit if the earlier reading is older than this
// (the server accepts readings up to 120 s old by default).
const LOCATION_REUSE_LIMIT_MS = 45000;
// A warmed-up GPS reading (taken while the employee reads the instructions
// or the last error) is used for a new attempt only while it is this fresh,
// so the challenge and the final submit stay within LOCATION_REUSE_LIMIT_MS.
const WARM_LOCATION_REUSE_MS = 30000;
// After a failed attempt, keep a fresh reading ready for a quick retry.
const RETRY_WARMUP_REFRESH_MS = 20000;
const RETRY_WARMUP_DURATION_MS = 3 * 60 * 1000;
// How long the capture waits for the on-device face guide to finish loading
// (it starts loading on the first tap) before using the timed capture.
const FACE_GUIDE_WAIT_MS = 5000;
// Start loading the face guide early; a failure only means the timed capture.
const warmUpFaceGuide = () => { loadFaceGuide().catch(() => {}); };

// Face verification attempt tracking: every request of one attempt carries
// the same id so HR Admin can see how many tries an employee needed and
// which step failed. No images are sent for this.
const newAttemptId = () => {
  const bytes = new Uint8Array(12);
  (window.crypto || {}).getRandomValues?.(bytes);
  const random = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `a-${Date.now().toString(36)}-${random || Math.random().toString(36).slice(2)}`;
};
// Face templates are kept per kind of device (backend app/wfh_face_devices.py).
const DEVICE_CLASS_LABELS = { phone: "phone", laptop: "laptop" };
const deviceClassFor = (platform) => (platform === "web-desktop" ? "laptop" : platform ? "phone" : null);
const clientPlatform = () => {
  if (Capacitor.isNativePlatform()) return Capacitor.getPlatform() === "ios" ? "ios-app" : "android-app";
  return /Android|iPhone|iPad|iPod|Mobi/i.test(navigator.userAgent || "") ? "web-mobile" : "web-desktop";
};
// Upper bound for the final check-in/out upload and face verification. Normal
// requests finish in 1-3 s; this only stops an indefinite spinner on a
// stalled connection.
const ATTENDANCE_SUBMIT_TIMEOUT_MS = 45000;
const VERIFICATION_STEPS = ["Location", "Face & liveness", "Verify & save"];
const DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS = 100;
// Location registration: readings averaged by the server (plus the final
// fresh reading sent with the request), taken a few seconds apart.
const REGISTRATION_READINGS = 4;
const REGISTRATION_READING_GAP_MS = 3000;

// One label/colour per GPS tracking state for the employee's status panel.
const GPS_STATUS_DISPLAY = {
  within_radius: { label: "Inside Approved Location", badge: "text-bg-success", icon: "bi-geo-alt-fill" },
  outside: { label: "Outside Approved Location", badge: "text-bg-danger", icon: "bi-exclamation-triangle-fill" },
  gps_unavailable: { label: "GPS Unavailable", badge: "text-bg-warning", icon: "bi-broadcast" },
  unavailable: { label: "GPS Unavailable", badge: "text-bg-warning", icon: "bi-broadcast" },
  gps_inaccurate: { label: "GPS Unavailable (low accuracy)", badge: "text-bg-warning", icon: "bi-broadcast" },
  permission_denied: { label: "Location Permission Needed", badge: "text-bg-warning", icon: "bi-shield-exclamation" },
  location_disabled: { label: "Phone Location Turned Off", badge: "text-bg-warning", icon: "bi-geo-alt" },
  offline: { label: "Offline · Saving Locally", badge: "text-bg-info", icon: "bi-wifi-off" },
  device_blocked: { label: "Tracking On Another Device", badge: "text-bg-warning", icon: "bi-phone" },
  authentication_expired: { label: "Sign-in Expired", badge: "text-bg-warning", icon: "bi-lock" },
  invalid_payload: { label: "GPS Reading Rejected", badge: "text-bg-warning", icon: "bi-x-octagon" },
  connecting: { label: "Pending", badge: "text-bg-secondary", icon: "bi-hourglass-split" },
  waiting_for_gps: { label: "Pending", badge: "text-bg-secondary", icon: "bi-hourglass-split" },
  available: { label: "Pending", badge: "text-bg-secondary", icon: "bi-hourglass-split" },
  stopped: { label: "Tracking Stopped", badge: "text-bg-light border", icon: "bi-stop-circle" },
};
const gpsStatusDisplay = (status) => GPS_STATUS_DISPLAY[status] || GPS_STATUS_DISPLAY.stopped;
const TRACKING_SESSION_LABELS = { active: "Active on this device", owned_by_another_device: "Active on another device", unknown: "Not started" };
const formatOrgDateTime = (value, timeZone) => {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Not yet received";
  return new Intl.DateTimeFormat("en-IN", { timeZone, day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true }).format(date);
};

const getCompanyDateISO = (timeZone = getOrganizationTimezone()) => new Intl.DateTimeFormat("en-CA", {
  timeZone, year: "numeric", month: "2-digit", day: "2-digit",
}).format(new Date());

const getOrgMinutes = (timeZone = getOrganizationTimezone()) => {
  const parts = new Intl.DateTimeFormat("en-GB", { timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(new Date());
  const hour = Number(parts.find((part) => part.type === "hour")?.value);
  const minute = Number(parts.find((part) => part.type === "minute")?.value);
  return Number.isFinite(hour) && Number.isFinite(minute) ? hour * 60 + minute : null;
};

const clockToMinutes = (value) => {
  if (!value) return null;
  const [hour, minute] = String(value).split(":").map(Number);
  return Number.isFinite(hour) && Number.isFinite(minute) ? hour * 60 + minute : null;
};

const formatTime = (time) => {
  if (!time) return "Not Marked";
  const [hourText, minute] = time.split(":");
  const hour = Number(hourText);
  return `${hour % 12 || 12}:${minute} ${hour >= 12 ? "PM" : "AM"}`;
};

const formatIstDateTime = (value) => {
  if (!value) return "Not available";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Not available";
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true,
  }).formatToParts(date);
  const get = (type) => parts.find((part) => part.type === type)?.value || "";
  return `${get("day")} ${get("month")} ${get("year")}, ${get("hour")}:${get("minute")}:${get("second")} ${get("dayPeriod").toUpperCase()} IST`;
};

const punchMapStatusColor = (employee) => employee.map_color;
const punchMapStatusLabel = (employee) => employee.map_label;

// The employee's own day on OpenStreetMap (same map as WFH Live Tracking):
// approved area, the day's route with direction arrows (red outside the
// approved area), time of each reading on hover / tap, latest position, and
// the verified check-in / check-out punches.
function WfhPunchLocationMap({ summary, trackingStatus, date }) {
  const [selectedFeature, setSelectedFeature] = useState(null);
  const data = useMemo(() => {
    const approvedSession = (summary?.sessions || []).find((item) => item.approved_home_latitude != null && item.approved_home_longitude != null);
    const approvedSource = summary?.check_in?.approved_latitude != null && summary?.check_in?.approved_longitude != null
      ? { latitude: Number(summary.check_in.approved_latitude), longitude: Number(summary.check_in.approved_longitude) }
      : approvedSession
        ? { latitude: Number(approvedSession.approved_home_latitude), longitude: Number(approvedSession.approved_home_longitude) }
        : null;
    const approved = isValidWfhPoint(approvedSource) ? approvedSource : null;
    const radiusMeters = Math.max(0, Number(summary?.check_in?.allowed_radius_m) || Number(summary?.sessions?.find((item) => item.approved_radius_meters)?.approved_radius_meters) || 0);
    const gpsPoints = (Array.isArray(summary?.items) ? summary.items : []).filter(isValidWfhPoint).map((point) => ({
      ...point, latitude: Number(point.latitude), longitude: Number(point.longitude), session_id: String(point.session_id || ""),
    }));
    const live = gpsPoints.length ? gpsPoints[gpsPoints.length - 1] : null;
    const checkIn = isValidWfhPoint(summary?.check_in) ? summary.check_in : null;
    const checkOut = isValidWfhPoint(summary?.check_out) ? summary.check_out : null;
    const pointsBySession = new Map();
    gpsPoints.forEach((point) => {
      const key = point.session_id || "legacy-session";
      if (!pointsBySession.has(key)) pointsBySession.set(key, []);
      pointsBySession.get(key).push(point);
    });
    const outsideSegments = approved && radiusMeters > 0
      ? [...pointsBySession.values()].flatMap((points) => getOutsideApprovedAreaSegments(points, approved, radiusMeters))
      : [];
    const isOutside = Boolean(approved && radiusMeters > 0 && live && distanceBetweenWfhPoints(live, approved) > radiusMeters);
    const color = trackingStatus === "outside" || isOutside ? "#dc3545"
      : trackingStatus === "gps_inaccurate" || trackingStatus === "unavailable" ? "#d18a00"
        : trackingStatus === "stopped" ? "#64748b" : "#16834a";
    const locationStatus = approved && radiusMeters ? (isOutside ? "Outside approved area" : "Inside approved area") : "Approved-area status unavailable";
    const position = live || checkIn || checkOut;
    const employees = (approved || position) ? [{
      user_id: "me",
      employee_name: "You",
      latitude: position ? Number(position.latitude) : null,
      longitude: position ? Number(position.longitude) : null,
      approved_latitude: approved?.latitude ?? null,
      approved_longitude: approved?.longitude ?? null,
      radius_m: radiusMeters,
      movement_paths: [...pointsBySession.values()],
      // Without a GPS reading only the approved area and the punches are shown.
      map_is_pending: !live,
      map_color: color,
      map_label: `Latest verified location · ${locationStatus}`,
    }] : [];
    const punches = [
      checkIn && { key: "in", latitude: checkIn.latitude, longitude: checkIn.longitude, text: "IN", color: "#198754",
        tooltip: `Verified Check-In${checkIn.time ? ` · ${formatIstDateTime(checkIn.time)}` : ""}` },
      checkOut && { key: "out", latitude: checkOut.latitude, longitude: checkOut.longitude, text: "OUT", color: "#6c757d",
        tooltip: `Verified Check-Out${checkOut.time ? ` · ${formatIstDateTime(checkOut.time)}` : ""}` },
    ].filter(Boolean);
    return { approved, radiusMeters, live, checkIn, checkOut, outsideSegments, isOutside, locationStatus, employees, punches };
  }, [summary, trackingStatus]);

  const { approved, live, outsideSegments, isOutside, locationStatus, employees, punches } = data;
  if (!employees.length) return <div className="border rounded-3 p-4 text-center text-muted small">No verified GPS coordinates or registered WFH location are available for this attendance date. No location has been estimated.</div>;

  const latestPointStatus = String(live?.status || trackingStatus || "").toLowerCase();
  const gpsAvailability = !live
    ? "Unavailable — no verified GPS reading has been received from this employee's device"
    : ({
      unavailable: "Unavailable",
      gps_unavailable: "Unavailable",
      gps_inaccurate: "Accuracy insufficient",
      waiting_for_gps: "Waiting for first GPS update",
      stopped: "Tracking stopped; last verified location shown",
      outside: "GPS available — outside the approved WFH area",
      within_radius: "GPS available — inside the approved WFH area",
    }[latestPointStatus] || "GPS available — verified reading received");
  const selectEmployee = () => setSelectedFeature({
    type: "employee",
    title: "Your latest verified location",
    locationStatus,
    lastGpsUpdate: live?.captured_at ? formatIstDateTime(live.captured_at) : "Not available",
    gpsAvailability,
    deviceSource: live?.device_source === "android_app" || String(live?.device_source || "").startsWith("android_native") ? "GPS received from HRMS Android app" : live?.device_source === "ios_app" ? "GPS received from HRMS iOS app" : live?.device_source === "web_browser" ? "GPS received from mobile/desktop browser" : "GPS source not reported",
  });
  const selected = selectedFeature;
  const outsideMeters = outsideSegments.reduce((total, segment) => total + segment.distanceMeters, 0);
  return <div className="wfh-punch-map-wrap">
    <div className="wfh-punch-map" role="group" aria-label="WFH registered location, approved area and your GPS route on OpenStreetMap">
      <WfhLeafletMap
        employees={employees}
        selectedEmployeeId={selected?.type === "employee" ? "me" : null}
        onSelectEmployee={selectEmployee}
        statusColor={punchMapStatusColor}
        statusLabel={punchMapStatusLabel}
        fitKey={`my-day-${date || ""}`}
        extraMarkers={punches}
      />
    </div>
    <div className="wfh-punch-map-legend d-flex flex-wrap gap-3 p-2 small bg-white border rounded-bottom">
      {approved && <span><i style={{ display: "inline-block", width: 9, height: 9, borderRadius: "50%", background: "#16834a", marginRight: 6 }}/>Registered location / approved area</span>}
      {live && <span><i style={{ display: "inline-block", width: 9, height: 9, borderRadius: "50%", background: isOutside ? "#dc3545" : "#16834a", marginRight: 6 }}/>Your latest location (select for details)</span>}
      {live && <span><i style={{ display: "inline-block", width: 18, height: 3, background: "#2563eb", marginRight: 6, verticalAlign: "middle", borderRadius: 0 }}/>Route with direction arrows · hover or tap a dot for its time</span>}
      {outsideSegments.length > 0 && <span><i style={{ display: "inline-block", width: 18, height: 3, background: "#dc3545", marginRight: 6, verticalAlign: "middle", borderRadius: 0 }}/>Outside the approved area</span>}
      {punches.length > 0 && <span><i style={{ display: "inline-block", width: 9, height: 9, borderRadius: "50%", background: "#198754", marginRight: 6 }}/>IN / OUT: verified check-in and check-out</span>}
    </div>
    {selected && <div className="alert alert-light border mt-2 mb-0 py-2" role="status">
      <div className="d-flex justify-content-between align-items-start gap-2">
        <div className="min-w-0 flex-grow-1">
          <strong>{selected.title}</strong>
          <div className="row g-2 small mt-1">
            <div className="col-12 col-sm-6"><span className="text-muted d-block">Location status</span><strong>{selected.locationStatus}</strong></div>
            <div className="col-12 col-sm-6"><span className="text-muted d-block">Last GPS update</span><strong>{selected.lastGpsUpdate}</strong></div>
            <div className="col-12 col-sm-6"><span className="text-muted d-block">GPS availability</span><strong>{selected.gpsAvailability}</strong></div>
            <div className="col-12"><span className="text-muted d-block">GPS device source</span><strong>{selected.deviceSource}</strong></div>
          </div>
        </div>
        <button type="button" className="btn-close flex-shrink-0" aria-label="Close map details" onClick={() => setSelectedFeature(null)}/>
      </div>
    </div>}
    <div className="row g-2 small mt-2">
      <div className="col-12 col-sm-6"><span className="text-muted d-block">First verified Check-In</span><strong>{summary?.check_in?.time ? formatIstDateTime(summary.check_in.time) : "Not recorded"}</strong></div>
      <div className="col-12 col-sm-6"><span className="text-muted d-block">Latest verified GPS</span><strong>{live?.captured_at ? formatIstDateTime(live.captured_at) : "Not recorded"}</strong></div>
      <div className="col-12 col-sm-6"><span className="text-muted d-block">Final verified Check-Out</span><strong>{summary?.check_out?.time ? formatIstDateTime(summary.check_out.time) : "Not recorded"}</strong></div>
      <div className="col-12 col-sm-6"><span className="text-muted d-block">Outside-area movement</span><strong>{outsideSegments.length ? `${outsideSegments.length} segment${outsideSegments.length === 1 ? "" : "s"} · ${outsideMeters >= 1000 ? `${(outsideMeters / 1000).toFixed(2)} km` : `${Math.round(outsideMeters)} m`} in total (red on the map)` : "No outside-area movement recorded"}</strong></div>
    </div>
  </div>;
}

const WFH_FIELD_LABELS = {
  latitude: "Latitude",
  longitude: "Longitude",
  accuracy_m: "GPS accuracy",
  location_timestamp: "Location time",
  purpose: "Action",
  challenge_id: "Face verification session",
  frames: "Face capture",
};

const formatApiError = (detail) => {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (!item || typeof item !== "object") return "";
        const field = Array.isArray(item.loc)
          ? item.loc.filter((part) => part !== "body").join(".")
          : "";
        const location = WFH_FIELD_LABELS[field] || field;
        const message = typeof item.msg === "string" ? item.msg : "";
        return [location, message].filter(Boolean).join(": ");
      })
      .filter(Boolean)
      .join(" ");
  }
  if (detail && typeof detail === "object") {
    if (typeof detail.message === "string") return detail.message;
    if (typeof detail.msg === "string") return detail.msg;
  }
  return "";
};


const clockMinutes = (value) => {
  if (!value) return null;
  const parts = String(value).split(":").map(Number);
  return Number.isFinite(parts[0]) && Number.isFinite(parts[1]) ? parts[0] * 60 + parts[1] : null;
};

function buildWfhDayFromSettings(settings, date) {
  if (!settings || settings.attendance_date !== date) return null;
  const attendance = settings.attendance || null;
  const segments = [];
  const points = [];
  const checkIn = attendance?.check_in_time;
  const checkOut = attendance?.check_out_time;
  const breaks = attendance?.wfh_breaks || settings.wfh_breaks || [];
  const now = new Date();
  const nowMinutes = now.getHours() * 60 + now.getMinutes();
  const start = clockMinutes(checkIn);
  const end = clockMinutes(checkOut) ?? (checkIn ? nowMinutes : null);
  const addSegment = (kind, from, to, extra = {}) => {
    if (from == null || to == null || to < from) return;
    segments.push({
      id: `${kind}-${segments.length + 1}`,
      kind,
      start_minutes: from,
      end_minutes: to,
      start_time: `${String(Math.floor(from / 60) % 24).padStart(2, "0")}:${String(from % 60).padStart(2, "0")}`,
      end_time: `${String(Math.floor(to / 60) % 24).padStart(2, "0")}:${String(to % 60).padStart(2, "0")}`,
      duration_minutes: to - from,
      ongoing: !checkOut && kind === "present",
      ...extra,
    });
  };
  if (start != null) {
    points.push({ kind: "check_in", minutes: start, time: checkIn, note: "WFH check-in", source: "WFH Attendance" });
    let cursor = start;
    breaks.forEach((item, index) => {
      const breakStart = clockMinutes(item.start_time);
      const breakEnd = clockMinutes(item.end_time);
      if (breakStart != null && breakStart >= cursor) {
        addSegment("present", cursor, breakStart);
        if (breakEnd != null) addSegment("break", breakStart, breakEnd, { break_number: index + 1 });
        cursor = breakEnd ?? breakStart;
      }
    });
    if (end != null && cursor <= end) addSegment("present", cursor, end);
  }
  if (checkOut && end != null) points.push({ kind: "check_out", minutes: end, time: checkOut, note: "WFH check-out", source: "WFH Attendance" });
  const workMinutes = segments.filter(x => x.kind === "present").reduce((n, x) => n + x.duration_minutes, 0);
  const breakMinutes = segments.filter(x => x.kind === "break").reduce((n, x) => n + x.duration_minutes, 0);
  const permission = settings.approved_start_permission;
  const timeline = {
    date,
    axis_start_minutes: 480,
    axis_end_minutes: 1200,
    now_minutes: nowMinutes,
    segments,
    points,
    summary: {
      total_duration_text: `${Math.floor((workMinutes + breakMinutes) / 60)}h ${(workMinutes + breakMinutes) % 60}m`,
      net_working_text: `${Math.floor(workMinutes / 60)}h ${workMinutes % 60}m`,
      break_count: breaks.length,
      break_total_text: `${Math.floor(breakMinutes / 60)}h ${breakMinutes % 60}m`,
    },
    window: {
      applicable_start: settings.wfh_day?.wfh_permission?.applicable_start || permission?.end_time || settings.effective_check_in_from || settings.wfh_permitted_start_time,
      applicable_end: settings.wfh_day?.wfh_permission?.applicable_end || settings.wfh_permitted_end_time,
    },
  };
  return { date, timeline, wfh_permission: null };
}

function WfhAttendance({ session, fallbackPurpose = null }) {
  const token = session?.token;
  const [settings, setSettings] = useState(null);
  const [locationCheck, setLocationCheck] = useState(null);
  // Re-render every 30 s so check-in/check-out availability follows the clock.
  const [, setClockTick] = useState(0);
  const [companyDate, setCompanyDate] = useState(() => getCompanyDateISO());
  // Android only: false until every phone setting in the readiness checklist
  // is ticked (WfhPhoneReadiness). Always true in a browser.
  const [phoneReady, setPhoneReady] = useState(true);
  // The mobile app has no live tracking, so its background settings must
  // never hold up check-in there.
  const gpsTrackingRequired = liveTrackingSupported() && settings?.gps_track_enabled === true && settings?.wfh_gps_tracking_globally_enabled === true;
  const [loading, setLoading] = useState(true);
  const [working, setWorking] = useState(false);
  const [workingMessage, setWorkingMessage] = useState("");
  const [locationResult, setLocationResult] = useState(null);
  const [cameraReady, setCameraReady] = useState(false);
  const [facePrompt, setFacePrompt] = useState("");
  const [faceCaptureProgress, setFaceCaptureProgress] = useState(0);
  const [facePromptSeconds, setFacePromptSeconds] = useState(5);
  // Live instruction from the on-device face guide: { stage, tone, message }.
  const [faceGuide, setFaceGuide] = useState(null);
  const [showFaceInstructions, setShowFaceInstructions] = useState(false);
  const [verificationStep, setVerificationStep] = useState(0);
  const [pendingFaceTask, setPendingFaceTask] = useState(null);
  const [error, setError] = useState("");
  // Failure to load WFH status (network / authorization). Kept separate from
  // `error` so a failed request is never rendered as "WFH not enabled".
  const [statusError, setStatusError] = useState(null);
  const [notice, setNotice] = useState("");
  const [preferenceDate, setPreferenceDate] = useState("");
  const [preferenceSaving, setPreferenceSaving] = useState(false);
  const [fallbackRequestPurpose, setFallbackRequestPurpose] = useState(null);
  const [showFallbackOptions, setShowFallbackOptions] = useState(false);
  const [fallbackEmailSent, setFallbackEmailSent] = useState(false);
  const [qrVerificationUrl, setQrVerificationUrl] = useState("");
  const [qrExpiresInMinutes, setQrExpiresInMinutes] = useState(5);
  const { gpsTracking, openGpsSettings } = useWfhGpsTracking();
  // One clear fix-it prompt when device settings stop tracking (Android app only).
  const gpsSettingsFix = !(Capacitor.isNativePlatform() && Capacitor.getPlatform() === "android") ? null
    : gpsTracking.status === "location_disabled"
      ? { text: "Your phone's Location is off. GPS tracking starts once it is on.", button: "Turn on Location", target: "location" }
      : gpsTracking.status === "permission_denied"
        ? { text: "HR One needs location permission (Allow all the time) to track this WFH session.", button: "Open app settings", target: "app" }
        : gpsTracking.background_permission === "when_in_use" && gpsTracking.status !== "stopped"
          ? { text: "Location is set to \"While using the app\". Choose \"Allow all the time\" so tracking continues with the screen off.", button: "Open app settings", target: "app" }
          : null;
  const [gpsMapSummary, setGpsMapSummary] = useState(null);
  const [showGpsSessionDetails, setShowGpsSessionDetails] = useState(false);
  const [showGuidance, setShowGuidance] = useState(false);
  const closeGuidance = useCallback(() => setShowGuidance(false), []);
  const [latePermissionForm, setLatePermissionForm] = useState(null);
  const [latePermissionSubmitting, setLatePermissionSubmitting] = useState(false);
  const [latePermissionFormError, setLatePermissionFormError] = useState("");
  const videoRef = useRef(null);
  const streamRef = useRef(null);
  const workingRef = useRef(false);
  const finishDayRef = useRef(false);
  // server clock minus device clock (ms); aligns location timestamps with the server.
  const serverClockOffsetRef = useRef(0);
  const locationCancelRef = useRef(null);
  // Warm-up GPS reading: { promise, reading, failed }.
  const locationPreflightRef = useRef(null);
  const retryWarmupTimerRef = useRef(null);
  const failedAttemptsRef = useRef({});
  const [retryAction, setRetryAction] = useState(null);
  const [failedAttemptCount, setFailedAttemptCount] = useState(0);
  // Manual check-in/out after 3 failed face verifications today (server rule).
  const [manualEligibility, setManualEligibility] = useState(null);
  const [manualForm, setManualForm] = useState(null); // { action, reason, finishDay }
  const [manualSubmitting, setManualSubmitting] = useState(false);
  const [manualError, setManualError] = useState("");
  // A straight-ahead frame from the last failed check-in/out capture, sent
  // with a manual request so the approver can see who it was:
  // { frame, action, at }. Only used for the same action within an hour (the
  // same window as the recorded time), and cleared after a successful punch.
  const lastCaptureFrameRef = useRef(null);
  const manualPhotoFor = (action) => {
    const capture = lastCaptureFrameRef.current;
    return capture && capture.action === action && Date.now() - capture.at <= 60 * 60 * 1000 ? capture.frame : null;
  };
  const mountedRef = useRef(true);
  const loadInFlightRef = useRef(null);

  const headers = useCallback(() => {
    if (!token) {
      throw new Error("Login session not found. Please login again.");
    }
    return {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    };
  }, [token]);

  const apiRequest = useCallback(
    async (path, options = {}) => {
      let response;
      const requestStartedAt = Date.now();
      const { timeoutMs, ...fetchOptions } = options;
      const controller = timeoutMs ? new AbortController() : null;
      const timer = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
      try {
        response = await fetch(`${API_BASE_URL}/api/attendance${path}`, {
          cache: "no-store",
          ...fetchOptions,
          ...(controller ? { signal: controller.signal } : {}),
          headers: { ...headers(), ...fetchOptions.headers },
        });
      } catch (networkError) {
        if (controller?.signal.aborted) {
          const timeoutError = new Error(
            "The attendance server did not respond in time. Check your connection; HRMS will show your attendance status once it reconnects. Retry only if it is still not recorded.",
          );
          timeoutError.isTimeout = true;
          throw timeoutError;
        }
        // fetch() rejects with a TypeError only when no HTTP response was received.
        if (networkError?.name === "AbortError") throw networkError;
        const connectionError = new Error(CONNECTION_ERROR_MESSAGE);
        connectionError.isNetworkError = true;
        throw connectionError;
      } finally {
        if (timer) window.clearTimeout(timer);
      }
      const responseText = await response.text().catch(() => "");
      let data = {};
      if (responseText) {
        try {
          data = JSON.parse(responseText);
        } catch {
          data = {};
        }
      }
      if (response.ok && Number.isFinite(data?.server_time_ms)) {
        // Assume the server stamped the response mid-flight.
        const deviceMidpoint = (requestStartedAt + Date.now()) / 2;
        serverClockOffsetRef.current = data.server_time_ms - deviceMidpoint;
      }
      if (!response.ok) {
        const requestError = new Error(
          response.status === 401
            ? "Your session has expired. Please login again."
            : formatApiError(data?.detail) ||
              (response.status === 422
                ? "The location details could not be validated. Allow location access, wait for a fresh GPS reading and try again."
                : "Unable to complete WFH attendance."),
        );
        requestError.status = response.status;
        throw requestError;
      }
      return data;
    },
    [headers],
  );

  useEffect(() => {
    if (!token || !companyDate) return undefined;
    let active = true;
    const refreshGpsSummary = () => apiRequest(`/wfh/tracking/summary?attendance_date=${encodeURIComponent(companyDate)}`)
      .then((summary) => { if (active) setGpsMapSummary(summary); })
      .catch(() => { if (active) setGpsMapSummary((current) => current); });
    void refreshGpsSummary();
    // A desktop browser may be viewing the employee's record while the
    // employee's Android app is sending GPS points from another device.
    const interval = window.setInterval(() => {
      if (document.visibilityState !== "hidden") void refreshGpsSummary();
    }, 15000);
    const onVisible = () => { if (document.visibilityState === "visible") void refreshGpsSummary(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => { active = false; window.clearInterval(interval); document.removeEventListener("visibilitychange", onVisible); };
  }, [token, companyDate, apiRequest, settings?.attendance?.wfh_sessions?.length, settings?.attendance?.check_out_time]);

  const loadSettings = useCallback(() => {
    // Share one in-flight request so Refresh Status, the polling timer and
    // React StrictMode's double effect never fire duplicate /wfh/me calls.
    if (loadInFlightRef.current) return loadInFlightRef.current;
    const request = (async () => {
      try {
        const latest = await apiRequest("/wfh/me");
        if (!mountedRef.current) return;
        setSettings(latest);
        if (latest?.organization_timezone) {
          setCompanyDate(getCompanyDateISO(latest.organization_timezone));
        }
        setStatusError(null);
      } catch (loadError) {
        if (!mountedRef.current) return;
        if (loadError.isNetworkError) {
          setStatusError({ type: "network", message: CONNECTION_ERROR_MESSAGE });
        } else if (loadError.status === 403) {
          setSettings(null);
          setStatusError({ type: "unauthorized", message: NOT_AUTHORIZED_MESSAGE });
        } else {
          setStatusError({
            type: "error",
            message: loadError.message || "Unable to load WFH attendance.",
          });
        }
      } finally {
        loadInFlightRef.current = null;
        if (mountedRef.current) setLoading(false);
      }
    })();
    loadInFlightRef.current = request;
    return request;
  }, [apiRequest]);

  const submitPreferenceDate = async () => {
    if (!preferenceDate || preferenceSaving) return;
    setPreferenceSaving(true);
    setError("");
    setNotice("");
    try {
      await apiRequest("/wfh/preference-date", {
        method: "POST",
        body: JSON.stringify({ preference_date: preferenceDate }),
      });
      setNotice(`Your WFH preference date ${preferenceDate} has been saved.`);
      await loadSettings();
    } catch (requestError) {
      setError(requestError.message || "Unable to save your WFH preference date.");
    } finally {
      setPreferenceSaving(false);
    }
  };

  useEffect(() => {
    loadSettings();
  }, [loadSettings]);

  // Late check-in decisions, HR changes and this employee's own punches on
  // another device appear without a manual refresh. Never during an active
  // verification or while the instructions are open.
  useLiveRefresh(() => {
    if (workingRef.current || showFaceInstructions) return undefined;
    return loadSettings();
  }, { enabled: Boolean(token) });

  // Attendance notices and records are date-specific. If this page remains
  // open across the organization midnight, discard yesterday's messages and reload today's
  // server status instead of showing stale late-login / contact-HR guidance.
  useEffect(() => {
    const timer = window.setInterval(() => {
      const nextDate = getCompanyDateISO(settings?.organization_timezone || getOrganizationTimezone());
      if (nextDate === companyDate) return;
      setCompanyDate(nextDate);
      setError("");
      setNotice("");
      setLocationResult(null);
      setFallbackRequestPurpose(null);
      setShowFallbackOptions(false);
      setFallbackEmailSent(false);
      setQrVerificationUrl("");
      loadSettings();
    }, 30000);
    return () => window.clearInterval(timer);
  }, [companyDate, loadSettings, settings?.organization_timezone]);

  // Revalidate while a late check-in request awaits a decision or an approved
  // extension is running, so approval/expiry is reflected without a manual refresh.
  const latePermissionStatus = settings?.late_check_in_permission?.attendance_date === companyDate
    ? settings?.late_check_in_permission?.status
    : null;
  const awaitingLateCheckIn =
    settings?.attendance_date === companyDate &&
    !settings?.attendance_already_marked &&
    (latePermissionStatus === "pending" || latePermissionStatus === "approved");
  useEffect(() => {
    if (!awaitingLateCheckIn) return undefined;
    const timer = window.setInterval(() => {
      if (!workingRef.current) loadSettings();
    }, 30000);
    return () => window.clearInterval(timer);
  }, [awaitingLateCheckIn, loadSettings]);

  useEffect(() => {
    const timer = window.setInterval(() => setClockTick((value) => value + 1), 30000);
    return () => window.clearInterval(timer);
  }, []);

  // While a shift is in progress, refresh the server timeline every minute so
  // the running work/break segment and the check-out availability stay current.
  const shiftInProgress = Boolean(
    settings?.attendance?.check_in_time && !settings?.attendance?.check_out_time && settings?.attendance_date === companyDate,
  );
  useEffect(() => {
    if (!shiftInProgress) return undefined;
    const timer = window.setInterval(() => {
      if (!workingRef.current) loadSettings();
    }, 60000);
    return () => window.clearInterval(timer);
  }, [shiftInProgress, loadSettings]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      locationCancelRef.current?.();
      streamRef.current?.getTracks().forEach((track) => track.stop());
    };
  }, []);

  // Location fields for the API. location_age_ms is measured with the device's
  // monotonic timer at the moment of sending, so it is independent of the
  // device and server clocks (which can differ by minutes).
  const locationFields = (location) => ({
    latitude: location.latitude,
    longitude: location.longitude,
    accuracy_m: location.accuracy,
    altitude: Number.isFinite(location.altitude) ? location.altitude : null,
    speed: Number.isFinite(location.speed) ? location.speed : null,
    browser_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || null,
    location_timestamp: location.timestamp,
    ...(Number.isFinite(location.receivedPerf)
      ? { location_age_ms: Math.max(0, Math.round(performance.now() - location.receivedPerf)) }
      : {}),
  });

  // A reading can legitimately go stale (slow network, phone woke from sleep).
  // When the server reports that, take one new live reading and resend; the
  // server still applies every freshness, accuracy and radius check.
  const isOutdatedLocationError = (error) =>
    error?.status === 422 && /outdated/i.test(error?.message || "");

  const sendWithFreshLocation = async (send, location, maxAccuracy) => {
    try {
      return { result: await send(location), location };
    } catch (error) {
      if (!isOutdatedLocationError(error)) throw error;
      setWorkingMessage("Taking a fresh location reading...");
      const refreshed = await detectLocation(setWorkingMessage, maxAccuracy);
      return { result: await send(refreshed), location: refreshed };
    }
  };

  // Start a quick one-shot location request and a live watcher together.
  // The one-shot request can return a recent OS/GPS fix immediately; the
  // watcher supplies a fresh fix when the cached reading is too imprecise.
  // Server-side freshness, accuracy and approved-radius validation remain
  // authoritative and are not relaxed by this client-side optimization.
  const detectLocation = (onAccuracyUpdate, maxAccuracy) =>
    new Promise((resolve, reject) => {
      // Capacitor Android uses the native Geolocation plugin and its app origin;
      // browser secure-context checks apply only to web deployments.
      if (!Capacitor.isNativePlatform() && !window.isSecureContext) {
        reject(new Error(
          "Location access requires HTTPS. Open HRMS using its secure HTTPS address, then allow precise location.",
        ));
        return;
      }
      if (!Capacitor.isNativePlatform() && !navigator.geolocation) {
        reject(new Error("This browser does not support location detection."));
        return;
      }

      let watchId;
      let timeoutId;
      let bestPosition = null;
      let bestAccuracy = Number.POSITIVE_INFINITY;
      let positionUnavailable = false;
      let settled = false;
      const accuracyLimit = Number.isFinite(maxAccuracy) && maxAccuracy > 0
        ? maxAccuracy
        : DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS;

      const cleanupWatch = () => {
        if (watchId === undefined) return;
        if (Capacitor.isNativePlatform()) void Geolocation.clearWatch({ id: watchId });
        else navigator.geolocation?.clearWatch(watchId);
        watchId = undefined;
      };
      const finish = (callback, value) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timeoutId);
        cleanupWatch();
        if (locationCancelRef.current === cancel) locationCancelRef.current = null;
        callback(value);
      };
      const makeReading = (position) => ({
        latitude: position.coords.latitude,
        longitude: position.coords.longitude,
        accuracy: position.coords.accuracy,
        altitude: position.coords.altitude,
        speed: position.coords.speed,
        // Timestamp when HRMS received the fix, synchronized to server time.
        timestamp: Date.now() + serverClockOffsetRef.current,
        receivedPerf: performance.now(),
      });
      const cancel = () => finish(reject, new Error("Location verification was cancelled."));
      locationCancelRef.current = cancel;

      timeoutId = window.setTimeout(() => {
        if (!bestPosition) {
          finish(reject, new Error(
            positionUnavailable
              ? "Your device could not determine its current location. Turn on Location Services, allow precise location for HRMS, and retry."
              : "Location verification timed out. Enable precise device location and retry in an area with a clear GPS signal.",
          ));
          return;
        }
        finish(reject, new Error(
          `Your device reported location accuracy of ±${Math.round(bestAccuracy)} m; HRMS requires ±${Math.round(accuracyLimit)} m or better. Enable precise location and retry in an open area.`,
        ));
      }, LOCATION_TIMEOUT_MS);

      const handlePosition = (position) => {
        if (settled || !position?.coords) return;
        const { coords } = position;
        if (
          !Number.isFinite(coords.latitude) || coords.latitude < -90 || coords.latitude > 90 ||
          !Number.isFinite(coords.longitude) || coords.longitude < -180 || coords.longitude > 180 ||
          !Number.isFinite(coords.accuracy) || coords.accuracy <= 0
        ) return;

        if (coords.accuracy < bestAccuracy) {
          bestPosition = position;
          bestAccuracy = coords.accuracy;
        }
        onAccuracyUpdate?.(
          bestAccuracy <= accuracyLimit
            ? `Location verified to ±${Math.round(bestAccuracy)} m.`
            : `Finding a more precise GPS fix: ±${Math.round(bestAccuracy)} m received; ±${Math.round(accuracyLimit)} m required.`,
        );

        // Do not wait an additional stabilization window once a valid fix is
        // available. The backend still independently verifies the submitted fix.
        if (bestAccuracy <= accuracyLimit) finish(resolve, makeReading(bestPosition));
      };
      const handleLocationError = (locationError) => {
        if (settled || !locationError) return;
        if (locationError.code === 1 || locationError.message === "NOT_AUTHORIZED") {
          finish(reject, new Error(
            "Location permission was denied. Allow precise location for HRMS in your device and browser settings, then retry.",
          ));
        } else if (locationError.code === 2) {
          positionUnavailable = true;
          onAccuracyUpdate?.("Waiting for your device to obtain a GPS fix...");
        } else if (locationError.code === 3) {
          onAccuracyUpdate?.("GPS is taking longer than expected; waiting for a live fix...");
        }
      };

      void (async () => {
        try {
          if (Capacitor.isNativePlatform()) {
            let permission = await Geolocation.checkPermissions();
            // A prompt state is not a grant. Explicitly request foreground
            // permission from the user gesture before starting native GPS.
            if (permission.location === "prompt" || permission.location === "prompt-with-rationale") {
              permission = await Geolocation.requestPermissions({ permissions: ["location"] });
            }
            if (permission.location !== "granted") {
              handleLocationError({ code: 1, message: permission.location === "deniedForever"
                ? "Location permission is blocked. Open Android Settings and allow precise location for HRMS."
                : "Location permission was not granted. Allow precise location for HRMS and retry." });
              return;
            }

            // Start a fast one-shot fix and a watcher together. The one-shot
            // resolves promptly when Android already has a recent GPS fix.
            Geolocation.getCurrentPosition({
              enableHighAccuracy: true,
              timeout: LOCATION_QUICK_FIX_TIMEOUT_MS,
              maximumAge: LOCATION_MAX_AGE_MS,
            }).then(handlePosition).catch(handleLocationError);

            const id = await Geolocation.watchPosition({
              enableHighAccuracy: true,
              timeout: LOCATION_TIMEOUT_MS,
              maximumAge: LOCATION_MAX_AGE_MS,
            }, (position, locationError) => {
              if (locationError) handleLocationError(locationError);
              else if (position) handlePosition(position);
            });
            if (settled) void Geolocation.clearWatch({ id });
            else watchId = id;
          } else {
            navigator.geolocation.getCurrentPosition(
              handlePosition,
              handleLocationError,
              { enableHighAccuracy: true, timeout: LOCATION_QUICK_FIX_TIMEOUT_MS, maximumAge: LOCATION_MAX_AGE_MS },
            );
            watchId = navigator.geolocation.watchPosition(
              handlePosition,
              handleLocationError,
              { enableHighAccuracy: true, timeout: LOCATION_TIMEOUT_MS, maximumAge: LOCATION_MAX_AGE_MS },
            );
            if (settled) cleanupWatch();
          }
        } catch (locationStartError) {
          if (import.meta.env.DEV) console.error("[WFH] Unable to start employee location tracking", locationStartError);
          const detail = String(locationStartError?.message || locationStartError || "");
          const denied = /denied|permission|not_authorized|unauthoriz/i.test(detail);
          const unavailable = /location.*disabled|gps.*disabled|provider.*disabled|location services/i.test(detail);
          finish(reject, new Error(denied
            ? "Location permission was denied. Allow precise location for HRMS in Android or browser settings, then retry."
            : unavailable
              ? "Device Location Services are turned off. Enable GPS/Location Services and retry."
              : `Unable to start GPS detection: ${detail || "the device location provider did not start"}. Check Location Services and retry.`));
        }
      })();
    });

  const registerCurrentLocation = async () => {
    if (workingRef.current) return;
    workingRef.current = true;
    setWorking(true); setError(""); setNotice("");
    try {
      setWorkingMessage("Getting a fresh GPS location for registration...");
      const registerAccuracyLimit = settings?.max_location_accuracy_meters || DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS;
      // Several readings a few seconds apart: the server registers their
      // weighted average, which is far steadier than a single GPS fix.
      const samples = [];
      for (let index = 1; index <= REGISTRATION_READINGS; index += 1) {
        const reading = await detectLocation(
          (message) => setWorkingMessage(`Reading ${index} of ${REGISTRATION_READINGS}: ${message}`),
          registerAccuracyLimit,
        );
        samples.push({ latitude: reading.latitude, longitude: reading.longitude, accuracy_m: reading.accuracy });
        if (index < REGISTRATION_READINGS) {
          setWorkingMessage(`Reading ${index} of ${REGISTRATION_READINGS} taken. Keep the phone still...`);
          await new Promise((resolve) => setTimeout(resolve, REGISTRATION_READING_GAP_MS));
        }
      }
      const location = await detectLocation((message) => setWorkingMessage(message), registerAccuracyLimit);
      setWorkingMessage("Saving your registered WFH location...");
      const { result } = await sendWithFreshLocation(
        (reading) => apiRequest("/wfh/location/register", {
          method: "POST",
          body: JSON.stringify({ ...locationFields(reading), samples }),
        }),
        location,
        registerAccuracyLimit,
      );
      setSettings((current) => current ? {
        ...current,
        home_location_configured: true,
        location_registration_required: false,
        home_location_accuracy_meters: result.accuracy_meters,
        home_location_updated_at: result.registered_at,
      } : current);
      setNotice(`Your WFH location is registered successfully (average of ${result.sample_count || 1} GPS readings, accuracy ±${Math.round(result.accuracy_meters)} m). HR Admin can now view the registration status.`);
    } catch (e) {
      setFallbackRequestPurpose("register");
      setShowFallbackOptions(false);
      setError(e.message || "Unable to register your current location.");
    } finally {
      workingRef.current = false;
      if (mountedRef.current) { setWorking(false); setWorkingMessage(""); }
    }
  };

  // Read-only "Verify location": same server-side accuracy/freshness/geofence
  // checks as check-in, without recording attendance.
  const verifyCurrentLocation = async () => {
    if (workingRef.current) return;
    workingRef.current = true;
    setWorking(true); setError(""); setNotice(""); setLocationCheck(null);
    try {
      setWorkingMessage("Getting a fresh GPS location to verify...");
      const limit = settings?.max_location_accuracy_meters || DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS;
      const location = await detectLocation((message) => setWorkingMessage(message), limit);
      setWorkingMessage("Verifying your location against your approved WFH place...");
      const { result } = await sendWithFreshLocation(
        (reading) => apiRequest("/wfh/location/verify", {
          method: "POST",
          body: JSON.stringify({ ...locationFields(reading), purpose: "check_in" }),
        }),
        location,
        limit,
      );
      if (mountedRef.current) {
        setLocationCheck(result);
        setNotice(`Your current GPS reading was verified successfully within an approved WFH area (${Math.round(result.distance_meters)} m away).`);
      }
    } catch (e) {
      if (mountedRef.current) setError(e.message || "Unable to verify your location.");
    } finally {
      workingRef.current = false;
      if (mountedRef.current) { setWorking(false); setWorkingMessage(""); }
    }
  };

  const stopCamera = () => {
    streamRef.current?.getTracks().forEach((track) => track.stop());
    streamRef.current = null;
    if (videoRef.current) videoRef.current.srcObject = null;
    if (mountedRef.current) {
      setCameraReady(false);
      setFacePrompt("");
      setFaceCaptureProgress(0);
    }
  };

  // Opens the front camera and waits until it delivers a usable picture.
  // Kept separate from the capture so it can warm up while the server issues
  // the liveness challenge.
  const startCamera = async () => {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error(
        "This browser does not support camera access. Use a current browser over HTTPS.",
      );
    }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: {
          facingMode: "user",
          width: { ideal: 640 },
          height: { ideal: 480 },
        },
      });
    } catch (cameraError) {
      const cameraErrorName = cameraError?.name || "UnknownError";
      if (cameraErrorName === "NotAllowedError" || cameraErrorName === "PermissionDeniedError") {
        throw new Error(
          "Camera access was denied or blocked. Allow camera permission for your browser and the HRMS website in your device and browser settings, then refresh this page and retry. Also check that the device privacy setting has not disabled camera access.",
        );
      }
      if (cameraErrorName === "NotFoundError" || cameraErrorName === "DevicesNotFoundError") {
        throw new Error("No available camera was detected. Enable or connect a camera, then retry face verification.");
      }
      if (cameraErrorName === "NotReadableError" || cameraErrorName === "TrackStartError") {
        throw new Error("The camera is unavailable or being used by another application. Close other camera/video apps, then retry.");
      }
      if (cameraErrorName === "OverconstrainedError" || cameraErrorName === "ConstraintNotSatisfiedError") {
        throw new Error("The available camera cannot use the requested video settings. Close other camera apps and retry; if the problem continues, use another supported camera/device.");
      }
      if (cameraErrorName === "SecurityError") {
        throw new Error("The browser blocked camera access for security reasons. Open HRMS using its secure HTTPS address and allow camera access for this site.");
      }
      if (cameraErrorName === "AbortError" || cameraErrorName === "InvalidStateError") {
        throw new Error("The camera could not start. Keep the HRMS page active, close other camera apps and retry.");
      }
      throw new Error(`Unable to access the camera (${cameraErrorName}). Check browser and device camera permissions, close other camera apps, and retry.`);
    }
    if (!mountedRef.current) {
      stream.getTracks().forEach((track) => track.stop());
      throw new Error("Face verification was cancelled.");
    }
    streamRef.current = stream;
    setCameraReady(true);
    const video = videoRef.current;
    try {
      if (!video) throw new Error("Unable to start the camera. Please try again.");
      video.srcObject = stream;
      await video.play();
      for (let attempt = 0; video.videoWidth === 0 && attempt < 30; attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 100));
      }
      if (!video.videoWidth || !video.videoHeight) {
        throw new Error("Unable to read the camera. Please try again.");
      }
      // Many phone cameras send black or very dark frames while exposure
      // settles. Frames like that contain no detectable face and used to make
      // liveness fail, so wait (briefly) for a picture with real brightness.
      const probe = document.createElement("canvas");
      probe.width = 32;
      probe.height = 24;
      const probeContext = probe.getContext("2d", { willReadFrequently: true });
      for (let attempt = 0; probeContext && attempt < 15; attempt += 1) {
        probeContext.drawImage(video, 0, 0, probe.width, probe.height);
        const { data } = probeContext.getImageData(0, 0, probe.width, probe.height);
        let luminance = 0;
        for (let index = 0; index < data.length; index += 4) {
          luminance += 0.299 * data[index] + 0.587 * data[index + 1] + 0.114 * data[index + 2];
        }
        if (luminance / (data.length / 4) > 28) break;
        await new Promise((resolve) => window.setTimeout(resolve, 100));
      }
      return video;
    } catch (cameraStartError) {
      stopCamera();
      throw cameraStartError;
    }
  };

  // Captures the liveness sample from an already-started camera.
  // Attendance: two frames looking straight (the server's head-position
  // baseline), then eight frames over ~3.3 s while the employee turns and
  // returns. Registration keeps its longer two-turn capture because it builds
  // the stored template.
  // Guided capture when the on-device face guide is available, otherwise the
  // timed capture below. Either way the server runs the same checks.
  const captureFrames = async (video, actions, attempt) => {
    let landmarker = null;
    try {
      landmarker = await Promise.race([
        loadFaceGuide(),
        new Promise((_, reject) => window.setTimeout(() => reject(new Error("Face guide is still loading.")), FACE_GUIDE_WAIT_MS)),
      ]);
    } catch (loadError) {
      if (import.meta.env.DEV) console.warn("[WFH] Face guide unavailable; using the timed capture.", loadError);
    }
    if (landmarker && mountedRef.current) {
      try {
        const frames = await guidedCapture(landmarker, video, actions, {
          onGuide: (next) => { if (mountedRef.current) setFaceGuide(next); },
        });
        if (attempt) attempt.captureMode = "guided";
        stopCamera();
        return frames;
      } catch (guideError) {
        if (guideError?.code === "camera_stopped") {
          stopCamera();
          throw guideError;
        }
        if (import.meta.env.DEV) console.warn("[WFH] Face guide failed; using the timed capture.", guideError);
      } finally {
        if (mountedRef.current) setFaceGuide(null);
      }
    }
    if (attempt) attempt.captureMode = "timed";
    return captureFramesTimed(video, actions);
  };

  const captureFramesTimed = async (video, actions) => {
    try {
      const supportedActions = new Set(["turn_left", "turn_right"]);
      const isBlinkChallenge = Array.isArray(actions) && actions.length === 1 && actions[0] === "blink";
      const validChallenge = isBlinkChallenge || (Array.isArray(actions) &&
        (actions.length === 1 || actions.length === 2) &&
        actions.every((action) => supportedActions.has(action)) &&
        (actions.length !== 2 || new Set(actions).size === 2));
      if (!validChallenge) {
        throw new Error("The face challenge response was invalid. Refresh the page and retry. If the problem continues, contact HR Admin.");
      }
      const canvas = document.createElement("canvas");
      const context = canvas.getContext("2d");
      if (!context) throw new Error("Unable to capture a camera frame. Please try again.");
      const frames = [];
      const grab = () => {
        if (!video.videoWidth || !video.videoHeight) {
          throw new Error("The camera stopped during face verification. Keep HRMS open and retry.");
        }
        const scale = Math.min(1, 640 / video.videoWidth, 480 / video.videoHeight);
        canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
        canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        frames.push(canvas.toDataURL("image/jpeg", 0.68));
        setFaceCaptureProgress(frames.length);
      };
      const wait = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));
      setFaceCaptureProgress(0);

      const isRegistration = actions.length === 2;
      const baselineFrames = isRegistration ? 0 : 2;
      // A blink lasts about a tenth of a second: take frames quickly (14 in
      // about 1.6 s, the server's 16-frame maximum with the baseline).
      const framesPerAction = isRegistration ? 5 : isBlinkChallenge ? 14 : 8;
      const actionWindowMs = isRegistration ? 5000 : isBlinkChallenge ? 1600 : 3300;
      const totalFrames = baselineFrames + actions.length * framesPerAction;

      if (baselineFrames) {
        setFacePrompt("Look straight at the camera…");
        setFacePromptSeconds(Math.ceil(actionWindowMs / 1000));
        for (let index = 0; index < baselineFrames; index += 1) {
          if (index) await wait(250);
          grab();
        }
      }
      const captureIntervalMs = actionWindowMs / framesPerAction;
      for (let actionIndex = 0; actionIndex < actions.length; actionIndex += 1) {
        const direction = actions[actionIndex] === "turn_left" ? "left" : "right";
        const stepLabel = actions.length > 1 ? `Step ${actionIndex + 1} of ${actions.length} — ` : "";
        setFacePrompt(isBlinkChallenge
          ? "Keep looking at the camera and blink slowly two times now."
          : `${stepLabel}Turn your head to your ${direction}, then face the camera again.`);
        for (let frameIndex = 0; frameIndex < framesPerAction; frameIndex += 1) {
          setFacePromptSeconds(Math.max(1, Math.ceil((actionWindowMs - frameIndex * captureIntervalMs) / 1000)));
          await wait(captureIntervalMs);
          grab();
        }
      }
      if (frames.length < 8 || frames.length > 16 || frames.length !== totalFrames) {
        throw new Error("Camera capture did not complete correctly. Please keep your face visible and retry.");
      }
      return frames;
    } finally {
      stopCamera();
      if (mountedRef.current) setFacePromptSeconds(5);
    }
  };

  const requestFaceChallenge = (purpose, location, attempt) => apiRequest("/wfh/face/challenge", {
    method: "POST",
    body: JSON.stringify({
      purpose,
      ...(location ? locationFields(location) : {}),
      ...(attempt ? attempt.fields() : {}),
    }),
  });

  // One verification attempt: the id and device type sent with each request,
  // and the step in progress, so a failure that never reaches the server
  // (GPS, camera, connection) can still be reported.
  const startAttempt = () => {
    const id = newAttemptId();
    const startedAt = performance.now();
    const platform = clientPlatform();
    return {
      stage: "gps",
      captureMode: null,
      fields() {
        return {
          attempt_id: id,
          client_elapsed_ms: Math.round(performance.now() - startedAt),
          client_platform: platform,
          ...(this.captureMode ? { capture_mode: this.captureMode } : {}),
        };
      },
    };
  };

  const reportAttemptFailure = (attempt, purpose, failure) => {
    // A server response means the server already recorded this failure.
    if (!attempt || Number.isFinite(failure?.status)) return;
    const stage = failure?.isTimeout ? "timeout" : failure?.isNetworkError ? "network" : attempt.stage || "client_error";
    apiRequest("/wfh/face-attempts/client-event", {
      method: "POST",
      timeoutMs: 10000,
      body: JSON.stringify({
        ...attempt.fields(),
        purpose,
        stage,
        reason: String(failure?.message || "").slice(0, 300) || null,
      }),
    }).catch(() => {});
  };

  // kind "primary": the first face registration. kind "device": a second
  // template for this kind of device (phone / laptop), approved by HR Admin.
  const registerFace = async (kind = "primary") => {
    const forDevice = kind === "device";
    if (!showFaceInstructions) {
      warmUpFaceGuide();
      setPendingFaceTask({ type: "register", device: forDevice });
      setShowFaceInstructions(true);
      return;
    }
    setShowFaceInstructions(false);
    if (workingRef.current) return;
    workingRef.current = true;
    setWorking(true);
    setError("");
    setNotice("");
    const attempt = startAttempt();
    try {
      setWorkingMessage("Preparing secure face registration...");
      attempt.stage = "camera";
      const cameraPromise = startCamera();
      cameraPromise.catch(() => {});
      let challenge;
      try {
        challenge = await requestFaceChallenge(forDevice ? "register_device" : "register", null, attempt);
      } catch (challengeError) {
        await cameraPromise.then(stopCamera, () => {});
        throw challengeError;
      }
      setWorkingMessage("Follow the instructions shown below and move naturally.");
      const video = await cameraPromise;
      attempt.stage = "capture";
      const frames = await captureFrames(video, challenge.actions, attempt);
      attempt.stage = "client_error";
      setWorkingMessage("Creating your secure face template...");
      await apiRequest(forDevice ? "/wfh/face-devices/register" : "/wfh/face/register", {
        method: "POST",
        body: JSON.stringify({ challenge_id: challenge.challenge_id, frames, ...attempt.fields() }),
      });
      setNotice(forDevice
        ? `Your face was registered for this ${DEVICE_CLASS_LABELS[deviceClassFor(clientPlatform())] || "device"}. HR Admin will compare it with your first registration and approve it; until then face verification here uses your first registration.`
        : "Face registration completed securely.");
      setFallbackRequestPurpose(null);
      setShowFallbackOptions(false);
      if (!fallbackPurpose) await loadSettings();
    } catch (requestError) {
      reportAttemptFailure(attempt, forDevice ? "register_device" : "register", requestError);
      setFallbackRequestPurpose("register");
      setShowFallbackOptions(false);
      setError(requestError.message || "Face registration failed. Please try again.");
    } finally {
      workingRef.current = false;
      if (mountedRef.current) {
        setWorking(false);
        setWorkingMessage("");
      }
    }
  };

  const openLatePermissionForm = async () => {
    setLatePermissionFormError("");
    try {
      const draft = await apiRequest("/wfh/late-check-in/preview", { method: "POST", body: JSON.stringify({}) });
      setLatePermissionForm({ ...draft, permission_end_time: draft.permission_end_time });
    } catch (requestError) {
      setError(requestError.message || "Unable to open the late check-in permission form.");
    }
  };

  const submitLatePermissionForm = async () => {
    if (!latePermissionForm?.draft_id || latePermissionSubmitting) return;
    setLatePermissionSubmitting(true);
    setLatePermissionFormError("");
    try {
      await apiRequest("/wfh/late-check-in/request", {
        method: "POST",
        // The backend derives the exact one-hour permission end from the
        // server timestamp captured when the employee clicked Check-In.
        body: JSON.stringify({ draft_id: latePermissionForm.draft_id }),
      });
      setLatePermissionForm(null);
      setNotice("Your WFH late check-in permission request has been sent for approval. Check-in will be available after final approval.");
      await loadSettings();
    } catch (requestError) {
      setLatePermissionFormError(requestError.message || "Unable to submit the permission request.");
    } finally {
      setLatePermissionSubmitting(false);
    }
  };

  // Start reading GPS ahead of an attempt. The reading is kept on the
  // wrapper so a later attempt can tell how old it is.
  const warmUpLocation = () => {
    const warm = { reading: null, failed: false };
    warm.promise = detectLocation(
      setWorkingMessage,
      settings?.max_location_accuracy_meters || DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS,
    );
    warm.promise.then((reading) => { warm.reading = reading; }, () => { warm.failed = true; });
    return warm;
  };

  const stopRetryWarmup = () => {
    if (retryWarmupTimerRef.current) window.clearInterval(retryWarmupTimerRef.current);
    retryWarmupTimerRef.current = null;
  };

  // After a failure that can be retried, keep a fresh GPS reading ready so
  // "Try again" goes straight to the camera instead of waiting for GPS.
  const startRetryWarmup = () => {
    stopRetryWarmup();
    if (!window.isSecureContext && !Capacitor.isNativePlatform()) return;
    locationPreflightRef.current = warmUpLocation();
    const stopAt = performance.now() + RETRY_WARMUP_DURATION_MS;
    retryWarmupTimerRef.current = window.setInterval(() => {
      if (!mountedRef.current || performance.now() > stopAt) {
        stopRetryWarmup();
        // Later taps start over with the instructions and a new GPS reading.
        if (mountedRef.current) setRetryAction(null);
        return;
      }
      if (workingRef.current) return;
      const warm = locationPreflightRef.current;
      const stale = !warm || warm.failed ||
        (warm.reading && performance.now() - warm.reading.receivedPerf > RETRY_WARMUP_REFRESH_MS);
      if (stale) locationPreflightRef.current = warmUpLocation();
    }, RETRY_WARMUP_REFRESH_MS / 2);
  };

  useEffect(() => () => stopRetryWarmup(), []);

  // A server refusal (not allowed now, already checked in, session expired
  // for good) cannot be fixed by trying again straight away.
  const isRetryableFailure = (failure) => {
    const code = failure?.status;
    if (!Number.isFinite(code)) return true;
    if (code === 422 || code === 408 || code >= 500) return true;
    return code === 409 && /expired/i.test(failure?.message || "");
  };

  const checkManualEligibility = async (action) => {
    try {
      const result = await apiRequest(`/wfh/manual/eligibility?purpose=${encodeURIComponent(action)}`);
      if (mountedRef.current) setManualEligibility(result);
    } catch {
      // Optional: without it the employee still has retry and the other ways.
    }
  };

  const openManualForm = (action) => {
    setError("");
    setManualError("");
    setManualForm({ action, reason: "", finishDay: action === "check_out" ? Boolean(finishDayRef.current) : false });
  };

  const submitManualAttendance = async () => {
    if (!manualForm || workingRef.current) return;
    const { action } = manualForm;
    const reason = manualForm.reason.trim();
    if (reason.length < 5) {
      setManualError("Please describe what went wrong (at least 5 characters).");
      return;
    }
    workingRef.current = true;
    setManualSubmitting(true);
    setManualError("");
    stopRetryWarmup();
    const accuracyLimit = settings?.max_location_accuracy_meters || DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS;
    try {
      // Only the face step is replaced: a live location inside an approved
      // WFH area is still required.
      const warm = locationPreflightRef.current;
      locationPreflightRef.current = null;
      const warmUsable = warm && !warm.failed &&
        (!warm.reading || performance.now() - warm.reading.receivedPerf <= WARM_LOCATION_REUSE_MS);
      if (warm && !warmUsable) locationCancelRef.current?.();
      const reading = await (warmUsable ? warm.promise : detectLocation(() => {}, accuracyLimit));
      const { result } = await sendWithFreshLocation(
        (location) => apiRequest(`/wfh/manual/${action.replace("_", "-")}`, {
          method: "POST",
          timeoutMs: ATTENDANCE_SUBMIT_TIMEOUT_MS,
          body: JSON.stringify({
            ...locationFields(location),
            reason,
            photo: manualPhotoFor(action),
            ...(action === "check_out" ? { finish_day: Boolean(manualForm.finishDay) } : {}),
          }),
        }),
        reading,
        accuracyLimit,
      );
      if (!mountedRef.current) return;
      const record = result.attendance;
      setSettings((current) => ({ ...current, attendance: record, attendance_already_marked: true }));
      window.dispatchEvent(new CustomEvent("hrms-wfh-session-updated", { detail: { action, attendance: record } }));
      failedAttemptsRef.current[action] = 0;
      setFailedAttemptCount(0);
      setRetryAction(null);
      setManualEligibility(null);
      setManualForm(null);
      setError("");
      const label = action === "check_in" ? "Check-In" : "Check-Out";
      setNotice(
        `Manual WFH ${label} recorded at ${result.request?.event_time || "the time of your first attempt"}. ` +
        `It is waiting for approval by your ${result.request?.approval_level || "manager"}. ` +
        "If it is rejected, this working session will be removed and the day may be marked Absent.",
      );
      loadSettings();
    } catch (requestError) {
      if (mountedRef.current) setManualError(requestError.message || "Unable to record the manual attendance.");
    } finally {
      workingRef.current = false;
      if (mountedRef.current) setManualSubmitting(false);
    }
  };

  const markAttendance = async (action, options = {}) => {
    const retry = options.retry === true;
    if (
      action === "check_in" &&
      (latePermission?.is_late ||
        (latePermission?.normal_deadline &&
          getOrgMinutes(settings?.organization_timezone || getOrganizationTimezone()) > clockToMinutes(latePermission.normal_deadline))) &&
      !latePermission.status &&
      !isResumingAfterBreak
    ) {
      await openLatePermissionForm();
      return;
    }
    // Readiness is checked on the first tap only; repeating these native calls
    // after "Continue" only delayed the verification.
    if (!showFaceInstructions && !retry && action === "check_in" && Capacitor.isNativePlatform() && Capacitor.getPlatform() === "android") {
      try {
        let readiness = await WfhBackgroundSettings.getReadiness();
        if (!readiness.fineLocation) {
          // Ask with the system prompt first; Settings is only needed when
          // Android no longer shows the prompt (denied permanently).
          await Geolocation.requestPermissions({ permissions: ["location"] }).catch(() => null);
          readiness = await WfhBackgroundSettings.getReadiness();
        }
        if (!readiness.locationEnabled) {
          const openLocation = window.confirm("Your phone's Location (GPS) is turned off. WFH check-in needs Location to verify where you are.\n\nOpen Location settings now? Turn Location on, then return to HR One and tap Check In again.");
          if (openLocation) await WfhBackgroundSettings.openLocationSettings().catch(() => null);
          setError("Turn on your phone's Location (GPS), then tap Check In again.");
          return;
        }
        if (!readiness.notifications) {
          await LocalNotifications.requestPermissions().catch(() => null);
          readiness = await WfhBackgroundSettings.getReadiness();
        }
        if (gpsTrackingRequired && !readiness.batteryExempt) {
          await WfhBackgroundSettings.requestBatteryOptimizationExemption().catch(() => null);
          readiness = await WfhBackgroundSettings.getReadiness();
        }
        const missingForTracking = gpsTrackingRequired &&
          (!readiness.backgroundLocation || !readiness.batteryExempt || !readiness.notifications);
        if (!readiness.fineLocation || missingForTracking) {
          const steps = [
            !readiness.fineLocation ? "Permissions > Location: allow location and turn on Use precise location." : "",
            gpsTrackingRequired && !readiness.backgroundLocation ? "Permissions > Location: choose Allow all the time (needed while the screen is off)." : "",
            gpsTrackingRequired && !readiness.batteryExempt ? "Battery: choose Unrestricted / Don't optimize." : "",
            gpsTrackingRequired && !readiness.notifications ? "Notifications: allow, so the WFH tracking notice can stay visible." : "",
          ].filter(Boolean).map((step, index) => `${index + 1}. ${step}`).join("\n");
          const openSettings = window.confirm(`WFH check-in needs background GPS tracking, which is not ready on this phone. In HR One app settings:\n\n${steps}\n\nOpen HR One app settings now?`);
          if (openSettings) await WfhBackgroundSettings.openAppSettings();
          setError("Enable the listed HR One settings, then return to the app and tap Check In again.");
          return;
        }
      } catch (readinessError) {
        setError(readinessError?.message || "Unable to verify Android background location permissions. Open HR One app settings and enable Allow all the time and Unrestricted battery usage before checking in.");
        return;
      }
    }
    if (!showFaceInstructions && !retry) {
      // Warm up the GPS provider on the first Check In/Out tap while the
      // employee reads the face-verification instructions. This removes the
      // location startup delay from the later Continue action.
      if (!locationPreflightRef.current && window.isSecureContext) {
        locationPreflightRef.current = warmUpLocation();
      }
      warmUpFaceGuide();
      setPendingFaceTask({ type: "attendance", action });
      setShowFaceInstructions(true);
      return;
    }
    setShowFaceInstructions(false);
    if (workingRef.current) return;
    if (!window.isSecureContext) {
      setFallbackRequestPurpose(action);
      setShowFallbackOptions(false);
      setError(WFH_SECURE_CONTEXT_MESSAGE);
      return;
    }
    workingRef.current = true;
    warmUpFaceGuide();
    stopRetryWarmup();
    setRetryAction(null);
    setWorking(true);
    setError("");
    setNotice("");
    setFallbackRequestPurpose(null);
    setShowFallbackOptions(false);
    setFallbackEmailSent(false);
    setLocationResult(null);
    const flowStartedAt = performance.now();
    const attempt = startAttempt();
    let cameraPromise = null;
    try {
      // Step 1 — location. GPS usually started on the first tap (preflight)
      // and runs alongside the settings refresh, which also re-syncs the
      // server clock used for location timestamps.
      setVerificationStep(1);
      setWorkingMessage("Verifying your current location...");
      // Use the warmed-up reading if it is still fresh (or still arriving);
      // otherwise take a new one. A stale reading would only be rejected by
      // the server as outdated.
      const warm = locationPreflightRef.current;
      locationPreflightRef.current = null;
      const warmUsable = warm && !warm.failed &&
        (!warm.reading || performance.now() - warm.reading.receivedPerf <= WARM_LOCATION_REUSE_MS);
      if (warm && !warmUsable) locationCancelRef.current?.();
      const locationPromise = warmUsable ? warm.promise : detectLocation(
        setWorkingMessage,
        settings?.max_location_accuracy_meters || DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS,
      );
      const [currentSettings, initialLocation] = await Promise.all([
        apiRequest(`/wfh/me?purpose=${encodeURIComponent(action)}`),
        locationPromise,
      ]);
      if (!mountedRef.current) return;
      setSettings(currentSettings);
      attempt.stage = "client_error";
      // Warm the camera up while the server validates the location and issues
      // the liveness challenge. Location permission has been answered by now,
      // so the two permission prompts never compete on Android.
      cameraPromise = startCamera();
      cameraPromise.catch(() => {});
      setWorkingMessage("Checking your location against approved WFH places...");
      // The challenge endpoint applies exactly the same location validation
      // as /wfh/location/verify and returns the distance, so no separate
      // verification round trip is needed.
      const { result: challenge, location } = await sendWithFreshLocation(
        (reading) => requestFaceChallenge(action, reading, attempt),
        initialLocation,
        currentSettings.max_location_accuracy_meters,
      );
      if (!mountedRef.current) return;
      if (Number.isFinite(challenge.distance_meters)) {
        setLocationResult({
          distance_meters: challenge.distance_meters,
          allowed_radius: challenge.allowed_radius,
        });
      }

      // Step 2 — face and liveness.
      setVerificationStep(2);
      setWorkingMessage("Face verification — follow the instruction below.");
      // Check-out: send queued GPS readings while the face is being captured.
      const gpsFlush = action === "check_out" && typeof window.__hroneFlushWfhGps === "function"
        ? Promise.resolve().then(() => window.__hroneFlushWfhGps()).catch(() => {})
        : null;
      attempt.stage = "camera";
      const video = await cameraPromise;
      attempt.stage = "capture";
      const frames = await captureFrames(video, challenge.actions, attempt);
      cameraPromise = null;
      lastCaptureFrameRef.current = { frame: frames[1] || frames[0] || null, action, at: Date.now() };
      attempt.stage = "client_error";
      if (!mountedRef.current) return;

      // Step 3 — server verification and saving.
      setVerificationStep(3);
      let finalLocation = location;
      if (performance.now() - location.receivedPerf > LOCATION_REUSE_LIMIT_MS) {
        setWorkingMessage("Refreshing your location for final verification...");
        attempt.stage = "gps";
        finalLocation = await detectLocation(setWorkingMessage, currentSettings.max_location_accuracy_meters);
        attempt.stage = "client_error";
        if (!mountedRef.current) return;
      }
      if (gpsFlush) {
        setWorkingMessage("Synchronizing the final WFH GPS readings...");
        await gpsFlush;
      }
      setWorkingMessage("Verifying your face and saving attendance...");
      const { result: record } = await sendWithFreshLocation(
        (reading) => apiRequest(`/wfh/${action.replace("_", "-")}`, {
          method: "POST",
          timeoutMs: ATTENDANCE_SUBMIT_TIMEOUT_MS,
          body: JSON.stringify({
            ...locationFields(reading),
            challenge_id: challenge.challenge_id,
            frames,
            ...attempt.fields(),
            ...(action === "check_out" ? { finish_day: Boolean(finishDayRef.current) } : {}),
          }),
        }),
        finalLocation,
        currentSettings.max_location_accuracy_meters,
      );
      if (!mountedRef.current) return;
      const distance =
        action === "check_in"
          ? record.check_in_distance
          : record.check_out_distance;
      setLocationResult((current) => ({
        ...current,
        distance_meters: distance,
      }));
      setSettings((current) => ({
        ...current,
        attendance: record,
        attendance_already_marked: true,
      }));
      window.dispatchEvent(new CustomEvent("hrms-wfh-session-updated", {
        detail: { action, attendance: record },
      }));
      failedAttemptsRef.current[action] = 0;
      setFailedAttemptCount(0);
      setManualEligibility(null);
      lastCaptureFrameRef.current = null;
      const seconds = ((performance.now() - flowStartedAt) / 1000).toFixed(1);
      if (import.meta.env.DEV) console.info(`[WFH] ${action} completed in ${seconds}s`);
      setNotice(
        `${action === "check_in" ? "WFH Check-In" : "WFH Check-Out"} recorded successfully after GPS and face verification (${seconds} s).`,
      );
    } catch (requestError) {
      reportAttemptFailure(attempt, action, requestError);
      locationCancelRef.current?.();
      locationPreflightRef.current = null;
      if (cameraPromise) await cameraPromise.then(stopCamera, () => {});
      if (mountedRef.current) {
        setFallbackRequestPurpose(action);
        setShowFallbackOptions(false);
        if (isRetryableFailure(requestError)) {
          const failures = (failedAttemptsRef.current[action] || 0) + 1;
          failedAttemptsRef.current[action] = failures;
          setFailedAttemptCount(failures);
          setRetryAction(action);
          startRetryWarmup();
          checkManualEligibility(action);
        } else {
          setRetryAction(null);
          setFailedAttemptCount(0);
        }
        setError(requestError.message || "Unable to mark WFH attendance.");
        // A late attempt may have raised a manager approval request, and a
        // timed-out submit may still have been saved; show the server state.
        if (action === "check_in" || requestError.isTimeout) loadSettings();
      }
    } finally {
      workingRef.current = false;
      if (mountedRef.current) {
        setWorking(false);
        setWorkingMessage("");
        setVerificationStep(0);
      }
    }
  };

  const requestQrFallback = async () => {
    if (!fallbackRequestPurpose || fallbackPurpose) return;
    setWorking(true);
    setError("");
    setNotice("");
    setQrVerificationUrl("");
    try {
      const result = await apiRequest("/wfh/qr-fallback/request", {
        method: "POST",
        body: JSON.stringify({ purpose: fallbackRequestPurpose }),
      });
      const url = new URL(`${PUBLIC_FRONTEND_URL}/wfh-email-verification`);
      url.searchParams.set("token", result.token);
      setQrExpiresInMinutes(result.expires_in_minutes || 5);
      setQrVerificationUrl(url.toString());
      setNotice("A temporary QR code is ready. Scan it with the phone you will use for WFH verification.");
    } catch (requestError) {
      setError(requestError.message || "Unable to create the WFH QR verification code.");
    } finally {
      setWorking(false);
    }
  };

  const requestEmailFallback = async () => {
    if (!fallbackRequestPurpose || fallbackPurpose) return;
    setWorking(true);
    setError("");
    setNotice("");
    try {
      const result = await apiRequest("/wfh/email-fallback/request", {
        method: "POST",
        body: JSON.stringify({ purpose: fallbackRequestPurpose }),
      });
      setFallbackEmailSent(true);
      setNotice(`A secure verification link was sent to ${result.masked_email}. Open it on the device you will use for face and live-location verification. The link expires in ${result.expires_in_minutes} minutes.`);
    } catch (requestError) {
      setError(requestError.message || "Unable to send the WFH verification email.");
    } finally {
      setWorking(false);
    }
  };

  if (loading) {
    return (
      <div className="container-fluid py-4">
        <div className="text-center text-muted">Loading WFH attendance...</div>
      </div>
    );
  }

  const isCurrentAttendanceDay = settings?.attendance_date === companyDate;
  const attendance = isCurrentAttendanceDay ? settings?.attendance : null;
  const todayAttendanceAlreadyMarked = isCurrentAttendanceDay && Boolean(settings?.attendance_already_marked);
  const hasFullDayLeave = (settings?.approved_leaves_today || []).some((item) => item.day_part === "full_day");
  const breaks = attendance?.wfh_breaks || (isCurrentAttendanceDay ? settings?.wfh_breaks : []) || [];
  const activeBreak = breaks.find((item) => !item.ended_at);
  const totalBreakMinutes = breaks.reduce(
    (total, item) => total + (Number(item.duration_minutes) || 0),
    0,
  );
  const wfhSessions = attendance?.wfh_sessions || [];
  const activeWfhSession = wfhSessions.length ? wfhSessions[wfhSessions.length - 1] : null;
  const sessionIsActive = activeWfhSession ? !activeWfhSession.check_out_at : Boolean(attendance?.check_in_time && !attendance?.check_out_time);
  const workdayCompleted = Boolean(attendance?.wfh_day_completed);
  // A completed session with an unfinished WFH day is a break, not a
  // completed attendance day. Resume actions must not be blocked by rules
  // that apply only to the employee's first Check-In of the day.
  const isResumingAfterBreak = Boolean(
    attendance?.attendance_source === "WFH_FACE_GPS" &&
    !workdayCompleted &&
    !sessionIsActive &&
    (activeWfhSession?.check_out_at || attendance?.check_out_time || attendance?.wfh_attendance_state === "Break"),
  );
  const latePermission = isCurrentAttendanceDay && settings?.late_check_in_permission?.attendance_date === companyDate
    ? settings.late_check_in_permission
    : null;
  // Outside the normal window, Check In stays available only to raise the first
  // approval request or while an approved extension is still valid.
  const lateCheckInBlocked = Boolean(
    latePermission?.is_late &&
      (latePermission.is_expired ||
        (latePermission.status && latePermission.status !== "approved")),
  );
  const canCheckIn =
    settings?.is_wfh_enabled &&
    settings?.face_registered &&
    (!todayAttendanceAlreadyMarked || isResumingAfterBreak) &&
    !workdayCompleted &&
    !hasFullDayLeave &&
    (isResumingAfterBreak || !lateCheckInBlocked);
  const canCheckOut =
    settings?.is_wfh_enabled &&
    settings?.face_registered &&
    attendance?.check_in_time &&
    sessionIsActive &&
    !workdayCompleted;

  const day = isCurrentAttendanceDay
    ? (() => {
        const fallbackDay = buildWfhDayFromSettings(settings, companyDate);
        const serverDay = settings?.wfh_day || null;
        // The API supplies the calendar status; the client builds the live
        // attendance timeline from the same-day attendance record.
        return serverDay
          ? { ...serverDay, timeline: serverDay.timeline || fallbackDay?.timeline || null }
          : fallbackDay;
      })()
    : null;
  const dayPermission = day?.wfh_permission || null;
  const orgNow = getOrgMinutes(settings?.organization_timezone || getOrganizationTimezone());
  const checkInOpens = clockToMinutes(dayPermission?.check_in_opens);
  const checkOutOpens = clockToMinutes(dayPermission?.check_out_opens);
  const blockedByDay = dayPermission ? dayPermission.check_in_allowed_today === false : false;
  const checkInNotOpen = Boolean(
    !blockedByDay && !todayAttendanceAlreadyMarked && checkInOpens !== null && orgNow !== null && orgNow < checkInOpens,
  );
  const checkOutNotOpen = Boolean(checkOutOpens !== null && orgNow !== null && orgNow < checkOutOpens);
  const locationReady = Boolean(settings?.home_location_configured || (settings?.approved_locations || []).length);
  const registrationComplete = Boolean(settings?.face_registered && locationReady);
  // Once the employee has a verified WFH attendance record, resuming after
  // a break is not a first Check-In. Keep the button available and let the
  // existing backend authorization, fresh GPS and face checks validate it.
  const checkInReady = Boolean(
    canCheckIn && locationReady && window.isSecureContext && phoneReady &&
    (isResumingAfterBreak || (!blockedByDay && !checkInNotOpen)),
  );
  const checkOutReady = Boolean(canCheckOut && locationReady && window.isSecureContext);
  const showVerifyPanel = Boolean(showFaceInstructions || working);
  const showFallbackPanel = Boolean(
    fallbackRequestPurpose && !fallbackPurpose && !(fallbackRequestPurpose === "check_in" && lateCheckInBlocked),
  );
  const attendanceTone = attendance?.check_out_time ? "is-ok" : attendance?.check_in_time ? "is-ok" : "is-muted";
  const attendanceLabel = attendance?.check_out_time
    ? `Completed · out at ${formatTime(attendance.check_out_time)}`
    : attendance?.check_in_time
      ? activeBreak ? `On break since ${activeBreak.start_time ? formatTime(activeBreak.start_time) : "—"}` : `Checked in at ${formatTime(attendance.check_in_time)}`
      : "Not checked in";
  // Registration: 2 turns x 5 frames. Attendance: 2 baseline + 8 turn frames.
  const faceStepCount = 10;

  const renderDisabled = () => {
    if (!settings?.is_wfh_enabled || settings?.wfh_company_enabled === false) {
      return (
        <div className="wfh-card"><div className="wfh-card-body">
          <h2 className="h5 mb-1">{WFH_DISABLED_MESSAGE}</h2>
          <p className="wfh-muted mb-0">Use the existing HR attendance process. Contact HR Admin if you need WFH attendance access.</p>
        </div></div>
      );
    }
    return null;
  };

  return (
    <div className="container-fluid py-2 wfh-attendance-page">
      <div className="wfh-page">
        <div className="wfh-hero">
          <div>
            <h1>Work From Home (WFH) Attendance</h1>
            <p>Check in and out from your approved WFH location with live face and location verification.</p>
          </div>
          <div className="wfh-hero-actions">
            <button type="button" className="btn btn-outline-secondary" onClick={() => setShowGuidance(true)}>
              <i className="bi bi-journal-text me-1" aria-hidden="true" />Guidance
            </button>
            <button
              type="button"
              className="btn btn-outline-primary"
              onClick={() => {
                if (loadInFlightRef.current) return;
                setLoading(true);
                setError("");
                setNotice("");
                setStatusError(null);
                loadSettings();
              }}
              disabled={working || loading}
            >
              <i className="bi bi-arrow-clockwise me-1" aria-hidden="true" />Refresh
            </button>
          </div>
        </div>

        {settings?.gps_track_enabled === true && settings?.wfh_gps_tracking_globally_enabled === true && (
        <section className="card border-0 shadow-sm mb-3 wfh-gps-summary-card" aria-label="WFH GPS tracking and verified punch locations">
          <div className="card-body">
            <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-2">
              <div><h2 className="h6 mb-1">GPS Tracking &amp; Punch Locations</h2><div className="small text-muted">Registered location, approved boundary and the latest verified employee location are shown on a clean location canvas. Only movement outside the approved area is drawn.</div></div>
              <span className={`badge rounded-pill wfh-gps-status-badge ${gpsStatusDisplay(gpsTracking.status).badge}`} role="status">
                <i className={`bi ${gpsStatusDisplay(gpsTracking.status).icon} me-1`} aria-hidden="true" />{gpsStatusDisplay(gpsTracking.status).label}
              </span>
            </div>
            <div className="d-flex justify-content-end mb-2">
              <button type="button" className="btn btn-sm btn-outline-primary"
                onClick={() => setShowGpsSessionDetails(true)}
                disabled={!((gpsMapSummary?.sessions || settings?.attendance?.wfh_sessions || []).length)}>
                <i className="bi bi-clock-history me-1" aria-hidden="true" />View daily session details
              </button>
            </div>
            <p className="small mb-2" role="status">{gpsTracking.message}</p>
            {gpsTracking.active_session_status === "active" && <p className="small text-success mb-3">GPS Tracking is running on this device.</p>}
            {gpsTracking.active_session_status === "owned_by_another_device" && <p className="small text-warning mb-3">GPS Tracking is active on another device: {gpsTracking.device_name || "Authorized device"}. Please use your authorized tracking device.</p>}
            {gpsSettingsFix && (
              <div className="alert alert-warning d-flex flex-wrap align-items-center justify-content-between gap-2 py-2 small" role="alert">
                <span><i className="bi bi-geo-alt me-1" aria-hidden="true" />{gpsSettingsFix.text}</span>
                <button type="button" className="btn btn-sm btn-warning" onClick={() => openGpsSettings(gpsSettingsFix.target)}>{gpsSettingsFix.button}</button>
              </div>
            )}
            <div className="row g-2 mb-3" aria-live="polite">
              <div className="col-12 col-md-6 col-xl-3">
                <div className="border rounded p-2 h-100"><div className="small text-muted">GPS Tracking Status</div><strong>{gpsStatusDisplay(gpsTracking.status).label}</strong>{gpsTracking.distance_m != null && ["within_radius", "outside"].includes(gpsTracking.status) && <div className="small text-muted">{Math.round(Number(gpsTracking.distance_m))} m from approved location{gpsTracking.radius_m != null ? ` · radius ${Math.round(Number(gpsTracking.radius_m))} m` : ""}</div>}</div>
              </div>
              <div className="col-12 col-md-6 col-xl-3">
                <div className="border rounded p-2 h-100"><div className="small text-muted">Active Tracking Device Name</div><strong>{gpsTracking.device_name || "Not registered"}</strong>{gpsTracking.device_type && <div className="small text-muted">Device type: {gpsTracking.device_type}</div>}</div>
              </div>
              <div className="col-12 col-md-6 col-xl-3">
                <div className="border rounded p-2 h-100"><div className="small text-muted">Active Tracking Session</div><strong>{TRACKING_SESSION_LABELS[gpsTracking.active_session_status] || TRACKING_SESSION_LABELS.unknown}</strong></div>
              </div>
              <div className="col-12 col-md-6 col-xl-3">
                <div className="border rounded p-2 h-100"><div className="small text-muted">Last Location Update</div><strong>{gpsTracking.last_update_at ? formatOrgDateTime(gpsTracking.last_update_at, settings?.organization_timezone || getOrganizationTimezone()) : "Not yet received"}</strong><div className="small text-muted">{gpsTracking.online === false ? "Offline · readings are saved on this phone" : "Synchronized with HRMS"}</div></div>
              </div>
            </div>
            {(gpsTracking.pending > 0 || gpsTracking.failed > 0) && (
              <p className="small text-muted mb-3" aria-live="polite">
            GPS sync: {gpsTracking.pending} pending, {gpsTracking.synced} synchronized, {gpsTracking.failed} failed.
              </p>
            )}
            <WfhPunchLocationMap summary={gpsMapSummary} trackingStatus={gpsTracking.status} date={companyDate} />
          </div>
        </section>
        )}
        {/* Shown whenever the employee has incidents, even if GPS tracking was later switched off. */}
        <MyWfhIncidents token={token} showWhenEmpty={settings?.gps_track_enabled === true && settings?.wfh_gps_tracking_globally_enabled === true} />
        {showGuidance && (
          <WfhGuidanceViewer onClose={closeGuidance} />
        )}
        {showGpsSessionDetails && settings?.gps_track_enabled === true && settings?.wfh_gps_tracking_globally_enabled === true && (
          <WfhSessionDetailsModal
            employeeName={settings?.employee_name || settings?.user?.name || "My WFH Attendance"}
            attendanceDate={companyDate}
            organizationTimezone={settings?.organization_timezone || getOrganizationTimezone()}
            employeeId={settings?.user_id || settings?.user?.id || settings?.user?._id || (() => { try { const stored = JSON.parse(sessionStorage.getItem("hrms_session") || "null"); return stored?.user?.id || stored?.user?._id; } catch { return null; } })()}
            sessions={gpsMapSummary?.sessions || settings?.attendance?.wfh_sessions || []}
            onClose={() => setShowGpsSessionDetails(false)}
          />
        )}

        {(error || notice) && (
          <div className="wfh-feedback-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) { setError(""); setNotice(""); } }}>
            <section className={`wfh-feedback-dialog ${error ? "is-error" : "is-success"}`} role={error ? "alertdialog" : "dialog"} aria-modal="true" aria-labelledby="wfh-feedback-title" aria-describedby="wfh-feedback-message">
              <div className="wfh-feedback-head">
                <div className="wfh-feedback-icon" aria-hidden="true"><i className={`bi ${error ? "bi-exclamation-triangle-fill" : "bi-check-circle-fill"}`} /></div>
                <div className="flex-grow-1 min-w-0">
                  <h3 className="h5 mb-2" id="wfh-feedback-title">{error ? "WFH Attendance — Unable to Continue" : "WFH Attendance — Successfully Completed"}</h3>
                  <p className="mb-0" id="wfh-feedback-message">{error || notice}</p>
                  {error && retryAction && manualEligibility?.eligible && manualEligibility.purpose === retryAction && (
                    <p className="small mt-2 mb-0">
                      After {manualEligibility.failed_attempts} unsuccessful tries you can {retryAction === "check_in" ? "check in" : "check out"} manually.
                      Your manager will review it. ({manualEligibility.used_this_month} of {manualEligibility.monthly_limit} manual requests used this month.)
                    </p>
                  )}
                  {error && retryAction && failedAttemptCount >= 2 && !manualEligibility?.eligible && (
                    <p className="small text-muted mt-2 mb-0">
                      This is unsuccessful try {failedAttemptCount}. If it keeps failing on this device, close this message and use
                      {" "}&ldquo;Try another way&rdquo; to continue on your phone, or contact HR Admin.
                    </p>
                  )}
                </div>
                <button type="button" className="btn-close flex-shrink-0" aria-label="Close message" onClick={() => { setError(""); setNotice(""); }} />
              </div>
              <div className="d-flex flex-wrap justify-content-end gap-2 mt-4">
                {error && retryAction && !working && manualEligibility?.eligible && manualEligibility.purpose === retryAction && (
                  <button type="button" className="btn btn-outline-primary px-3" onClick={() => openManualForm(retryAction)}>
                    {retryAction === "check_in" ? "Check in manually" : "Check out manually"}
                  </button>
                )}
                {error && retryAction && !working && (
                  <button type="button" className="btn btn-primary px-4" onClick={() => { const action = retryAction; setError(""); markAttendance(action, { retry: true }); }}>
                    Try again
                  </button>
                )}
                <button type="button" className={`btn ${error && retryAction ? "btn-outline-secondary" : "btn-primary"} px-4`} onClick={() => { setError(""); setNotice(""); }}>OK</button>
              </div>
            </section>
          </div>
        )}
        {manualForm && (
          <div className="wfh-feedback-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !manualSubmitting) setManualForm(null); }}>
            <section className="wfh-feedback-dialog" role="dialog" aria-modal="true" aria-labelledby="wfh-manual-title">
              <h3 className="h5 mb-2" id="wfh-manual-title">{manualForm.action === "check_in" ? "Check in manually" : "Check out manually"}</h3>
              <p className="small mb-2">
                Face verification did not work after several tries, so you can {manualForm.action === "check_in" ? "check in" : "check out"} manually.
                It is saved now, at the time of your first try, and your manager reviews it.
                {manualForm.action === "check_in" ? " You can work, take breaks and check out as normal while it is reviewed." : ""}
              </p>
              <ul className="small mb-3">
                <li>Your live location must still be inside your approved WFH area.</li>
                <li>{manualPhotoFor(manualForm.action) ? "The photo from your last try is sent to your approver." : "No photo from your last try is available; your approver will see that."}</li>
                <li>If your manager rejects it, this working session is removed and the day may be marked Absent.</li>
                {manualEligibility && <li>Manual requests used this month: {manualEligibility.used_this_month} of {manualEligibility.monthly_limit}.</li>}
              </ul>
              <label className="form-label" htmlFor="wfh-manual-reason">What went wrong?</label>
              <textarea id="wfh-manual-reason" className="form-control" rows="3" maxLength={500} value={manualForm.reason}
                placeholder="For example: the face check kept failing in my room's light"
                onChange={(event) => setManualForm((current) => ({ ...current, reason: event.target.value }))} disabled={manualSubmitting} />
              {manualForm.action === "check_out" && (
                <div className="form-check mt-2">
                  <input className="form-check-input" type="checkbox" id="wfh-manual-finish" checked={manualForm.finishDay}
                    onChange={(event) => setManualForm((current) => ({ ...current, finishDay: event.target.checked }))} disabled={manualSubmitting} />
                  <label className="form-check-label" htmlFor="wfh-manual-finish">I am finishing my workday (leave unticked for a break)</label>
                </div>
              )}
              {manualError && <div className="alert alert-danger py-2 mt-3 mb-0" role="alert">{manualError}</div>}
              <div className="d-flex flex-wrap justify-content-end gap-2 mt-4">
                <button type="button" className="btn btn-outline-secondary" onClick={() => setManualForm(null)} disabled={manualSubmitting}>Cancel</button>
                <button type="button" className="btn btn-primary" onClick={submitManualAttendance} disabled={manualSubmitting}>
                  {manualSubmitting ? "Saving…" : manualForm.action === "check_in" ? "Check in manually" : "Check out manually"}
                </button>
              </div>
            </section>
          </div>
        )}
        {statusError && settings && <div className="wfh-alert is-bad" role="alert">{statusError.message}</div>}

        {statusError && !settings ? (
          <div className="wfh-card" role="alert"><div className="wfh-card-body">
            <h2 className="h5 mb-1">
              {statusError.type === "unauthorized" ? NOT_AUTHORIZED_MESSAGE : statusError.type === "network" ? CONNECTION_ERROR_MESSAGE : "Unable to load WFH attendance."}
            </h2>
            <p className="wfh-muted mb-0">
              {statusError.type === "unauthorized"
                ? "WFH attendance is not available for this account role. Contact HR Admin if you need access."
                : statusError.type === "network"
                  ? "Check that the HRMS backend is running and reachable, then select Refresh."
                  : statusError.message}
            </p>
          </div></div>
        ) : renderDisabled() || (
          <>
            {qrVerificationUrl && (
              <div className="wfh-card" role="region" aria-label="QR mobile verification">
                <div className="wfh-card-body d-flex flex-column flex-md-row align-items-center gap-3 gap-md-4">
                  <div className="bg-white p-2 p-sm-3 border rounded flex-shrink-0" style={{ width: "min(100%, 260px)", maxWidth: "100%" }}>
                    <QRCodeSVG value={qrVerificationUrl} size={220} level="H" includeMargin style={{ display: "block", width: "100%", height: "auto", maxWidth: "220px", margin: "0 auto" }} />
                  </div>
                  <div className="flex-grow-1 w-100" style={{ minWidth: 0 }}>
                    <h3 className="h5">Continue WFH verification on your phone</h3>
                    <p className="mb-2">Scan this code with your phone camera. The code expires in {qrExpiresInMinutes} minutes and can be used only once.</p>
                    <p className="small text-muted">The phone must be able to reach this HRMS frontend and backend. Camera and location access require a secure context (HTTPS, or localhost on the same device). A QR code does not bypass location or face verification.</p>
                    <button type="button" className="btn btn-outline-secondary" onClick={() => setQrVerificationUrl("")}>Close QR code</button>
                  </div>
                </div>
              </div>
            )}

            {showFallbackPanel && (
              <div className="wfh-alert is-warn" role="region" aria-label="Alternative WFH verification options" style={{ display: "block" }}>
                <div className="d-flex flex-column flex-lg-row align-items-lg-start justify-content-between gap-3">
                  <div>
                    <div className="fw-semibold">Need another way?</div>
                    <div className="small mt-1">Face and live-location verification are the primary method. If this device cannot access its camera or provide an accurate live location, you can continue on another supported device.</div>
                  </div>
                  <button type="button" className="btn btn-outline-primary flex-shrink-0" onClick={() => setShowFallbackOptions((visible) => !visible)} aria-expanded={showFallbackOptions} disabled={working}>
                    {showFallbackOptions ? "Hide options" : "Try another way"}
                  </button>
                </div>
                {showFallbackOptions && (
                  <div className="mt-3 pt-3 border-top">
                    <div className="d-flex flex-wrap gap-2">
                      <button type="button" className="btn btn-outline-primary" onClick={requestEmailFallback} disabled={working}>
                        {working ? "Please wait..." : fallbackEmailSent ? "Send another email link" : "Send secure email link"}
                      </button>
                      <button type="button" className="btn btn-primary" onClick={requestQrFallback} disabled={working}>
                        {working ? "Please wait..." : "Use QR code"}
                      </button>
                    </div>
                    {fallbackEmailSent && <div className="small mt-2">The email link was sent. You can also create a QR code for immediate access.</div>}
                    <div className="small text-muted mt-2">QR and email are alternatives for opening the workflow on another device; they do not bypass the required face or live-location checks.</div>
                  </div>
                )}
              </div>
            )}

            {showVerifyPanel && (
              <div className="wfh-workflow-backdrop" role="presentation">
                <section className="wfh-workflow-dialog" role="dialog" aria-modal="true" aria-label="WFH secure action">
                  <div className="wfh-workflow-heading">
                    <div>
                      <span className="wfh-workflow-eyebrow">SECURE WFH PROCESS</span>
                      <h3 className="h5 mb-0">{showFaceInstructions ? "Before you begin" : "Please wait"}</h3>
                    </div>
                    {!working && <button type="button" className="btn-close" aria-label="Close instructions" onClick={() => { locationCancelRef.current?.(); locationPreflightRef.current = null; setShowFaceInstructions(false); setPendingFaceTask(null); }} />}
                  </div>
                  <div className="wfh-verify-panel" aria-label="Live verification">
                {showFaceInstructions && (
                  <div className="p-3 border rounded-3 bg-white mb-3" role="region" aria-labelledby="wfh-face-guide-title">
                    <h3 className="h6 mb-2" id="wfh-face-guide-title">Before face {pendingFaceTask?.type === "register" ? "registration" : "verification"}</h3>
                    <p className="small text-muted mb-2">Read the guidance before continuing. When you continue, your device or browser will ask separately for Location and Camera permission. Allow Location to verify the approved WFH area and Camera for the live face check. Registration has two head-turn prompts of 5 seconds each. Attendance verification looks at you briefly, then asks for one head turn of about 3 seconds; the whole check usually completes in under 10 seconds.</p>
                    <ol className="small ps-3 mb-3">
                      <li>When your device asks, allow camera access and sit facing the camera in even, front-facing light. HRMS turns the camera on only for face verification and stops it when capture finishes.</li>
                      <li>Allow precise Location access when prompted so HRMS can verify your live attendance location. GPS tracking uses Location only; it does not keep the camera running.</li>
                      <li>Keep your complete face visible, remove anything covering your eyes, and look toward the camera.</li>
                      {pendingFaceTask?.type === "register" ? (
                        <>
                          <li><strong>Example 1 — Blink:</strong> Blink naturally once, then look forward.</li>
                          <li><strong>Example 2 — Turn left:</strong> Slowly turn your head to your left, then return to centre.</li>
                          <li><strong>Example 3 — Turn right:</strong> Slowly turn your head to your right, then return to centre.</li>
                        </>
                      ) : (
                        <li><strong>Live action:</strong> {pendingFaceTask?.type !== "register" && settings?.liveness_check === "blink"
                          ? "Look straight at the camera and blink once, slowly, when asked, while HRMS compares your face with your registered template."
                          : "Follow the on-screen instruction to turn your head left or right while HRMS compares your face with your registered template."}</li>
                      )}
                      <li>Complete each action naturally. HRMS validates liveness and face identity; raw camera frames are not shown or stored as plain images.</li>
                    </ol>
                    <div className="d-flex flex-wrap gap-2">
                      <button type="button" className="btn btn-primary" onClick={() => pendingFaceTask?.type === "register" ? registerFace(pendingFaceTask.device ? "device" : "primary") : markAttendance(pendingFaceTask.action)}>I have read the instructions — Continue</button>
                      <button type="button" className="btn btn-outline-secondary" onClick={() => { locationCancelRef.current?.(); locationPreflightRef.current = null; setShowFaceInstructions(false); setPendingFaceTask(null); }}>Cancel</button>
                    </div>
                  </div>
                )}

                {working && verificationStep > 0 && (
                  <ol className="wfh-verify-steps" aria-label="Verification progress">
                    {VERIFICATION_STEPS.map((label, index) => {
                      const state = index + 1 < verificationStep ? "is-done" : index + 1 === verificationStep ? "is-active" : "";
                      return (
                        <li key={label} className={state} aria-current={state === "is-active" ? "step" : undefined}>
                          <span className="wfh-verify-step-dot" aria-hidden="true">
                            {state === "is-done" ? <i className="bi bi-check-lg" /> : index + 1}
                          </span>
                          <span>{label}</span>
                        </li>
                      );
                    })}
                  </ol>
                )}
                {working && (
                  <div className="alert alert-info py-3 mb-3" role="status" aria-live="polite">
                    <div className="fw-semibold">{workingMessage}</div>
                    {facePrompt && (
                      <div className="mt-2">
                        <div className="fw-semibold">{facePrompt}</div>
                        <div className="small mt-1">Keep your face visible, look toward the camera, and complete each movement at a comfortable pace. You do not need to rush.</div>
                        {cameraReady && (
                          <div className="mt-2">
                            <div className="d-flex justify-content-between small mb-1">
                              <span>Prompt time remaining</span>
                              <span>{facePromptSeconds}s · {faceCaptureProgress}/{faceStepCount} frames</span>
                            </div>
                            <div className="progress" role="progressbar" aria-label="Face capture progress" aria-valuemin="0" aria-valuemax={faceStepCount} aria-valuenow={faceCaptureProgress}>
                              <div className="progress-bar" style={{ width: `${(faceCaptureProgress / faceStepCount) * 100}%` }} />
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}
                {locationResult && (
                  <div className="small mb-2">
                    <div className="text-success fw-semibold"><i className="bi bi-geo-alt-fill me-2" aria-hidden="true" />GPS verified within an approved WFH area · {locationResult.distance_meters} meters away</div>
                    <div className="text-muted">Within allowed {locationResult.allowed_radius} metre radius</div>
                  </div>
                )}
                <div className={`wfh-camera-frame${faceGuide ? " is-guided" : ""}`} style={{ display: cameraReady ? "block" : "none" }}>
                  <video ref={videoRef} className="wfh-camera-video" autoPlay muted playsInline aria-label="Live face registration and attendance camera" />
                  {faceGuide && (
                    <>
                      <div className={`wfh-face-guide-oval is-${faceGuide.tone}`} aria-hidden="true" />
                      <div className={`wfh-face-guide-message is-${faceGuide.tone}`} role="status" aria-live="assertive">
                        {faceGuide.message}
                      </div>
                    </>
                  )}
                </div>
              </div>
              </section>
              </div>
            )}

            {settings?.working_category === "Hybrid" && settings?.wfh_allocation_mode === "employee_preference" && (
              <SectionCard number="1A" icon="bi-calendar-heart" title="Choose WFH Preference Date" subtitle="Select a date within your approved WFH period">
                <div className="row g-2 align-items-end">
                  <div className="col-12 col-md-6">
                    <label className="form-label" htmlFor="wfh-preference-date">Preferred WFH date</label>
                    <input
                      id="wfh-preference-date"
                      className="form-control"
                      type="date"
                      min={settings.wfh_permitted_from || undefined}
                      max={settings.wfh_permitted_to || undefined}
                      value={preferenceDate}
                      onChange={(event) => setPreferenceDate(event.target.value)}
                    />
                  </div>
                  <div className="col-12 col-md-auto">
                    <button type="button" className="btn btn-primary" onClick={submitPreferenceDate} disabled={!preferenceDate || preferenceSaving}>
                      {preferenceSaving ? "Saving..." : "Submit Preference"}
                    </button>
                  </div>
                </div>
                {(settings.wfh_preference_dates || []).length > 0 && (
                  <p className="small text-muted mt-2 mb-0">Selected dates: {(settings.wfh_preference_dates || []).join(", ")}</p>
                )}
                <p className="small text-muted mt-2 mb-0">Only selected preference dates can be used for WFH check-in. Your regular office attendance process remains available on other days.</p>
              </SectionCard>
            )}
            <WfhPermissionSection settings={settings} day={day} companyDate={companyDate} />

            <WfhRegistrationSection
              settings={settings}
              working={working}
              fallbackPurpose={fallbackPurpose}
              onRegisterFace={registerFace}
              onRegisterLocation={registerCurrentLocation}
              onVerifyLocation={verifyCurrentLocation}
              locationCheck={locationCheck}
              locationRegisterFailed={Boolean(error) && fallbackRequestPurpose === "register"}
            />

            <SectionCard
              number="3"
              icon="bi-clock-history"
              title="WFH Attendance"
              subtitle="Check in, check out and review your day"
              aside={<StatusPill tone={attendanceTone}>{attendanceLabel}</StatusPill>}
            >
              {settings?.wfh_day?.wfh_permission?.time_adjustment?.status === "approved" && (
                <div className="wfh-alert is-ok" role="status"><i className="bi bi-check-circle-fill" aria-hidden="true" />Schedule Adjusted – Approved by Reporting Manager and Line Manager. Approved hours: <strong>{formatTime(settings.wfh_day.wfh_permission.time_adjustment.approved_check_in)} – {formatTime(settings.wfh_day.wfh_permission.time_adjustment.approved_check_out)}</strong>.</div>
              )}
              {!registrationComplete && (
                <div className="wfh-alert is-info" role="status"><i className="bi bi-info-circle" aria-hidden="true" />Complete face and location registration above to enable WFH check-in.</div>
              )}
              {hasFullDayLeave && !todayAttendanceAlreadyMarked && (
                <div className="wfh-alert is-warn" role="status"><i className="bi bi-calendar-x" aria-hidden="true" /><span><strong>WFH attendance is unavailable today.</strong> You have approved full-day leave for {companyDate}.</span></div>
              )}
              {!hasFullDayLeave && blockedByDay && !todayAttendanceAlreadyMarked && (
                <div className="wfh-alert is-warn" role="status"><i className="bi bi-calendar-x" aria-hidden="true" />{dayPermission.blocked_reason}</div>
              )}
              {checkInNotOpen && !attendance?.check_in_time && (
                <div className="wfh-alert is-info" role="status"><i className="bi bi-hourglass-split" aria-hidden="true" />WFH check-in opens at <strong>{formatTime(dayPermission.check_in_opens)}</strong>.</div>
              )}
              {latePermission?.is_late && !todayAttendanceAlreadyMarked && (
                latePermission.status === "approved" && !latePermission.is_expired ? (
                  <div className="wfh-alert is-ok" role="status"><i className="bi bi-check-circle-fill" aria-hidden="true" /><span>Late check-in permission approved by the final assigned approver{(() => { const approved = (latePermission.approval_history || []).filter((entry) => ["approved", "forwarded"].includes(String(entry.action || "").toLowerCase())); const names = approved.map((entry) => { const step = (latePermission.approval_chain || []).find((item) => String(item.approver_id || "") === String(entry.approver_id || "")); const name = entry.approver_name || step?.approver_name || "Approver"; const employeeId = entry.approver_employee_id || step?.approver_employee_id; return `${name}${employeeId ? ` (${employeeId})` : ""}`; }); return names.length ? `: ${names.join(" and ")}` : ""; })()}. You can check in until <strong>{formatTime(latePermission.extended_deadline)}</strong>.</span></div>
                ) : latePermission.status === "approved" ? (
                  <div className="wfh-alert is-bad" role="status">Your approved late check-in permission expired at <strong>{formatTime(latePermission.extended_deadline)}</strong>. Check-in is no longer available today.</div>
                ) : latePermission.status === "pending" && latePermission.routing_problem ? (
                  <div className="wfh-alert is-bad" role="status"><i className="bi bi-exclamation-triangle-fill" aria-hidden="true" /><span>Your late check-in request has no valid approver: {latePermission.routing_problem} Please contact HR Admin. Check-in is disabled until it is approved.</span></div>
                ) : latePermission.status === "pending" ? (
                  <div className="wfh-alert is-warn" role="status"><i className="bi bi-hourglass-split" aria-hidden="true" /><span>Late check-in request submitted. Awaiting {latePermission.approver_name || (({ reporting_manager: "Reporting Manager", hod: "HOD", hr_admin: "HR Admin" })[latePermission.approval_stage] || "Line Manager")} approval{latePermission.approver_employee_id ? ` (${latePermission.approver_employee_id})` : ""}. The final decision is assigned to {({ hod: "HOD", hr_admin: "HR Admin" })[(latePermission.approval_chain || []).slice(-1)[0]?.stage] || "Line Manager"} after Reporting Manager review. Check-in is disabled until final approval{latePermission.is_expired ? "; the late check-in period has now ended." : <>, and will then be available until <strong>{formatTime(latePermission.extended_deadline)}</strong>.</>}</span></div>
                ) : latePermission.status === "rejected" ? (
                  <div className="wfh-alert is-bad" role="status"><i className="bi bi-x-circle-fill" aria-hidden="true" /><span>Your late check-in permission request was rejected{latePermission.decided_by_name ? ` by ${latePermission.decided_by_name}${latePermission.decided_by_employee_id ? ` (${latePermission.decided_by_employee_id})` : ""}` : " by an approver"}. Check-in is not available outside the normal window (closed at {formatTime(latePermission.normal_deadline)}).{latePermission.decision_remarks && <span className="d-block small mt-1">Remarks: {latePermission.decision_remarks}</span>}</span></div>
                ) : latePermission.is_expired ? (
                  <div className="wfh-alert is-bad" role="status">The WFH check-in window closed at {formatTime(latePermission.normal_deadline)} and the late check-in permission period ended at {formatTime(latePermission.extended_deadline)}. Please contact HR Admin.</div>
                ) : (
                  <div className="wfh-alert is-warn" role="status">The normal WFH check-in window closed at <strong>{formatTime(latePermission.normal_deadline)}</strong>. Late check-in requires Reporting Manager approval followed by Line Manager final approval, or HOD final approval when no active Line Manager is assigned. Select Check In to open the permission form.</div>
                )
              )}
              {!window.isSecureContext && (
                <div className="wfh-alert is-bad" role="alert">
                  <i className="bi bi-shield-lock me-2" aria-hidden="true" />
                  <strong>Secure connection required.</strong> {WFH_SECURE_CONTEXT_MESSAGE}
                </div>
              )}
              {attendance?.wfh_manual_pending && (
                <div className="wfh-alert is-warn" role="status"><i className="bi bi-hourglass-split" aria-hidden="true" />A manual check-in or check-out from today is waiting for your manager&apos;s approval. You can keep working as normal.</div>
              )}
              {attendance?.wfh_manual_rejected && (
                <div className="wfh-alert is-bad" role="status"><i className="bi bi-x-circle" aria-hidden="true" />Your manual check-in for today was rejected, so today is marked Absent. Contact your manager or HR Admin if this is wrong.</div>
              )}
              {attendance?.attendance_source === "WFH_FACE_GPS" && !sessionIsActive && !workdayCompleted && attendance?.check_out_time && (
                <div className="wfh-alert is-info" role="status"><i className="bi bi-cup-hot" aria-hidden="true" />Break in progress. Select Check In when you are ready to resume work.</div>
              )}

              {(() => {
                const details = settings?.face_registration_details || {};
                const currentClass = deviceClassFor(clientPlatform());
                if (!settings?.face_registered || !currentClass || details.device_class === currentClass) return null;
                const entry = (details.devices || []).find((item) => item.device_class === currentClass);
                const label = DEVICE_CLASS_LABELS[currentClass];
                if (entry?.status === "active") return null;
                // Offered where it helps: on the other kind of device, or (for
                // older registrations) where the face check failed recently.
                if (!entry && !(details.suggested_device_classes || []).includes(currentClass)) return null;
                if (entry?.status === "pending") {
                  return <div className="wfh-alert is-info" role="status"><i className="bi bi-hourglass-split" aria-hidden="true" />Your face registration for this {label} is waiting for HR Admin approval. Until then, face verification here uses your first registration.</div>;
                }
                return (
                  <div className="wfh-alert is-info" role="region" aria-label={`Register your face for this ${label}`} style={{ display: "block" }}>
                    <div className="fw-semibold">Face check often fails on this {label}?</div>
                    <div className="small mt-1">
                      {details.device_class
                        ? `You registered your face on a ${DEVICE_CLASS_LABELS[details.device_class]}. A ${label} camera sees your face differently. `
                        : "Phone and laptop cameras see your face differently. "}
                      Register it once more on this {label}; HR Admin approves it, then face verification here matches either registration.
                      {entry?.status === "rejected" && entry.decision_remarks ? ` Your last registration here was rejected: ${entry.decision_remarks}` : ""}
                    </div>
                    <button type="button" className="btn btn-sm btn-outline-primary mt-2" onClick={() => registerFace("device")} disabled={working}>
                      Register my face for this {label}
                    </button>
                  </div>
                );
              })()}
              {canCheckIn && (
                <WfhPhoneReadiness trackingRequired={gpsTrackingRequired} onReadyChange={setPhoneReady} />
              )}
              <div className="wfh-big-actions">
                {manualEligibility?.eligible && retryAction === manualEligibility.purpose && !working && (
                  <button type="button" className="btn btn-outline-primary" onClick={() => openManualForm(manualEligibility.purpose)}>
                    <i className="bi bi-pencil-square me-2" aria-hidden="true" />{manualEligibility.purpose === "check_in" ? "Check in manually" : "Check out manually"}
                  </button>
                )}
                {canCheckIn && (!fallbackPurpose || fallbackPurpose === "check_in") && (
                  <button type="button" className="btn btn-primary" onClick={() => markAttendance("check_in", { retry: retryAction === "check_in" })} disabled={working || !checkInReady}>
                    <i className="bi bi-box-arrow-in-right me-2" aria-hidden="true" />{retryAction === "check_in" ? "Retry Check In" : "Check In"}
                  </button>
                )}
                {canCheckOut && (!fallbackPurpose || fallbackPurpose === "check_out") && (
                  <button type="button" className="btn btn-primary" onClick={() => { if (retryAction === "check_out") { markAttendance("check_out", { retry: true }); return; } finishDayRef.current = window.confirm("Are you finishing your WFH workday? Select OK to complete the day. Select Cancel to take a break and check in again later."); markAttendance("check_out"); }} disabled={working || !checkOutReady}>
                    <i className="bi bi-box-arrow-right me-2" aria-hidden="true" />{retryAction === "check_out" ? "Retry Check Out" : "Check Out"}
                  </button>
                )}
                {settings.face_registered && todayAttendanceAlreadyMarked && !attendance && (
                  <div className="wfh-alert is-warn" style={{ flex: "1 1 100%" }}>Attendance is already marked for today. Contact HR Admin if you believe this is incorrect.</div>
                )}
                {workdayCompleted && (
                  <div className="wfh-alert is-ok" style={{ flex: "1 1 100%" }}><i className="bi bi-check-circle-fill" aria-hidden="true" />Today&apos;s WFH workday is complete.</div>
                )}
              </div>

              {wfhSessions.length > 0 && (
                <div className="mt-3">
                  <h3 className="wfh-sub-title">Working session history</h3>
                  <div className="table-responsive" style={{ maxHeight: 240, overflowY: "auto", overscrollBehavior: "contain" }}>
                    <table className="table table-sm align-middle mb-0">
                      <thead><tr><th>Session</th><th>Check-In</th><th>Check-Out</th><th>Status</th></tr></thead>
                      <tbody>{wfhSessions.map((item, index) => (
                        <tr key={item.session_id || index}>
                          <td>{index + 1}</td>
                          <td>{item.check_in_time ? formatTime(item.check_in_time) : "—"}</td>
                          <td>{item.check_out_time ? formatTime(item.check_out_time) : "—"}</td>
                          <td><span className={`badge ${item.check_out_at ? "text-bg-secondary" : "text-bg-success"}`}>{item.check_out_at ? "Completed" : "In Progress"}</span></td>
                        </tr>
                      ))}</tbody>
                    </table>
                  </div>
                  <div className="small text-muted mt-2">First Check-In: {attendance?.check_in_time ? formatTime(attendance.check_in_time) : "—"} · Last Check-Out: {attendance?.check_out_time ? formatTime(attendance.check_out_time) : "In Progress"}</div>
                </div>
              )}
              <div>
                <h3 className="wfh-sub-title">Daily timeline</h3>
                <WfhTimeline key={day?.date || "none"} timeline={day?.timeline || null} />
              </div>
            </SectionCard>
          </>
        )}
      </div>
      {latePermissionForm && (
        <div className="modal d-block wfh-late-permission-modal" role="dialog" aria-modal="true" aria-labelledby="wfh-late-permission-title" style={{ background: "rgba(15, 23, 42, .55)", zIndex: 1080 }}>
          <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable modal-lg">
            <div className="modal-content border-0 shadow">
              <div className="modal-header">
                <div className="min-w-0">
                  <h2 className="modal-title fs-5" id="wfh-late-permission-title"><i className="bi bi-clock-history me-2 text-primary" aria-hidden="true" />WFH Late Check-In Permission</h2>
                  <div className="small text-muted">{latePermissionForm.attendance_date || "—"} · Organization timezone: {latePermissionForm.organization_timezone}</div>
                </div>
                <button type="button" className="btn-close" aria-label="Close" onClick={() => setLatePermissionForm(null)} disabled={latePermissionSubmitting} />
              </div>
              <div className="modal-body">
                {latePermissionFormError && <div className="alert alert-danger d-flex gap-2 align-items-start" role="alert"><i className="bi bi-exclamation-triangle-fill mt-1" aria-hidden="true" /><span>{latePermissionFormError}</span></div>}
                <div className="alert alert-info d-flex gap-2 align-items-start py-2" role="status">
                  <i className="bi bi-info-circle-fill mt-1" aria-hidden="true" />
                  <span>Your late check-in request will be sent to your assigned approvers. Check-in stays unavailable until the approval workflow is completed.</span>
                </div>
                <h3 className="wfh-late-permission-section">Today's schedule</h3>
                <div className="row g-3 mb-3">
                  <div className="col-12 col-sm-4"><label className="form-label">Attendance Date</label><input className="form-control" value={latePermissionForm.attendance_date || "—"} readOnly /></div>
                  <div className="col-6 col-sm-4"><label className="form-label">Scheduled Check-In</label><input className="form-control" value={formatTime(latePermissionForm.permission_start_time)} readOnly /></div>
                  <div className="col-6 col-sm-4"><label className="form-label">Scheduled Check-Out</label><input className="form-control" value={formatTime(latePermissionForm.scheduled_check_out_time)} readOnly /></div>
                </div>
                <h3 className="wfh-late-permission-section">Requested permission</h3>
                <div className="row g-3 mb-2">
                  <div className="col-6 col-md-3"><label className="form-label">Permission Start Time</label><input className="form-control" value={formatTime(latePermissionForm.permission_start_time)} readOnly /></div>
                  <div className="col-6 col-md-3"><label className="form-label">Check-In Clicked At</label><input className="form-control" value={latePermissionForm.check_in_clicked_time ? formatTime(latePermissionForm.check_in_clicked_time) : "—"} readOnly /></div>
                  <div className="col-6 col-md-3">
                    <label className="form-label" htmlFor="wfh-late-permission-end">Permission End Time</label>
                    <input id="wfh-late-permission-end" className="form-control fw-semibold text-primary" value={formatTime(latePermissionForm.permission_end_time)} readOnly aria-readonly="true" aria-describedby="wfh-late-permission-end-help" />
                  </div>
                  <div className="col-6 col-md-3">
                    <label className="form-label">Permission Duration</label>
                    <input
                      className="form-control"
                      readOnly
                      value={(() => {
                        const minutes = Number(latePermissionForm.permission_duration_minutes ?? 60);
                        return Number.isFinite(minutes) && minutes > 0
                          ? `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`
                          : "Invalid duration";
                      })()}
                    />
                  </div>
                </div>
                <small id="wfh-late-permission-end-help" className="d-block text-muted mb-3">Permission End Time is set automatically to one hour after you clicked Check-In. It cannot be edited and is subject to the approvers' decision.</small>
                <div className="row g-3">
                  <div className="col-12 col-sm-6">
                    <label className="form-label">Late Permissions This Month</label>
                    <input className="form-control" value={latePermissionForm.late_permission_month_summary?.total ?? latePermissionForm.monthly_late_check_in_count} readOnly />
                    {latePermissionForm.late_permission_month_summary && <small className="text-muted">{latePermissionForm.late_permission_month_summary.month_label}: {latePermissionForm.late_permission_month_summary.approved} approved · {latePermissionForm.late_permission_month_summary.pending} pending · {latePermissionForm.late_permission_month_summary.rejected} rejected</small>}
                  </div>
                </div>
              </div>
              <div className="modal-footer">
                <button type="button" className="btn btn-outline-secondary" onClick={() => setLatePermissionForm(null)} disabled={latePermissionSubmitting}>Cancel</button>
                <button type="button" className="btn btn-primary" onClick={submitLatePermissionForm} disabled={latePermissionSubmitting}>
                  {latePermissionSubmitting ? "Submitting…" : "Submit for Approval"}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default WfhAttendance;

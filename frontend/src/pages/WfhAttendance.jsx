import { useCallback, useEffect, useRef, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import { HRONE_API_BASE } from "../config/api.js";
import WfhTimeline from "../components/WfhTimeline.jsx";
import { WfhPermissionSection, WfhRegistrationSection, SectionCard, StatusPill } from "../components/WfhSections.jsx";
import { getOrganizationTimezone } from "../services/organizationTime.js";

// Use the shared API base (same source as notifications, attendance, leave and
// payroll). The page previously derived its own base from the browser's
// protocol/host, which produced https://<LAN-IP>:8000 against a plain-HTTP
// backend and caused "Failed to fetch" / "Invalid HTTP request received".
const API_BASE_URL = HRONE_API_BASE;
const CONNECTION_ERROR_MESSAGE = "Unable to connect to the attendance server.";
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
const LOCATION_TIMEOUT_MS = 90000;
const LOCATION_REFINEMENT_MS = 4000;
// Re-read GPS before the final submit if the earlier reading is older than this
// (the server accepts readings up to 120 s old by default).
const LOCATION_REUSE_LIMIT_MS = 45000;
const DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS = 100;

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
  const [loading, setLoading] = useState(true);
  const [working, setWorking] = useState(false);
  const [workingMessage, setWorkingMessage] = useState("");
  const [locationResult, setLocationResult] = useState(null);
  const [cameraReady, setCameraReady] = useState(false);
  const [facePrompt, setFacePrompt] = useState("");
  const [faceCaptureProgress, setFaceCaptureProgress] = useState(0);
  const [facePromptSeconds, setFacePromptSeconds] = useState(8);
  const [showFaceInstructions, setShowFaceInstructions] = useState(false);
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
  const videoRef = useRef(null);
  const streamRef = useRef(null);
  const workingRef = useRef(false);
  // server clock minus device clock (ms); aligns location timestamps with the server.
  const serverClockOffsetRef = useRef(0);
  const locationCancelRef = useRef(null);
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
      try {
        response = await fetch(`${API_BASE_URL}/api/attendance${path}`, {
          cache: "no-store",
          ...options,
          headers: { ...headers(), ...options.headers },
        });
      } catch (networkError) {
        // fetch() rejects with a TypeError only when no HTTP response was received.
        if (networkError?.name === "AbortError") throw networkError;
        const connectionError = new Error(CONNECTION_ERROR_MESSAGE);
        connectionError.isNetworkError = true;
        throw connectionError;
      }
      const data = await response.json().catch(() => ({}));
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

  const detectLocation = (onAccuracyUpdate, maxAccuracy) =>
    new Promise((resolve, reject) => {
      if (!window.isSecureContext) {
        reject(
          new Error(
            "Location and camera access require HTTPS or localhost. Open HRMS using a secure connection.",
          ),
        );
        return;
      }
      if (!navigator.geolocation) {
        reject(new Error("This browser does not support location detection."));
        return;
      }
      let watchId;
      let timeoutId;
      let refinementId;
      let bestPosition = null;
      let bestAccuracy = Number.POSITIVE_INFINITY;
      // Time (on the server's clock) at which the best reading was received.
      // The position's own timestamp can be minutes old on desktop location
      // providers, and device clocks can be wrong; both made fresh readings
      // look "outdated". maximumAge: 0 guarantees the reading itself is fresh.
      let bestReceivedAt = Date.now() + serverClockOffsetRef.current;
      let bestReceivedPerf = performance.now();
      const accuracyLimit =
        Number.isFinite(maxAccuracy) && maxAccuracy > 0
          ? maxAccuracy
          : DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS;
      let positionUnavailable = false;
      let settled = false;

      const finish = (callback, value) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timeoutId);
        window.clearTimeout(refinementId);
        if (watchId !== undefined) {
          navigator.geolocation.clearWatch(watchId);
        }
        if (locationCancelRef.current === cancel) {
          locationCancelRef.current = null;
        }
        callback(value);
      };

      const cancel = () =>
        finish(reject, new Error("Location verification was cancelled."));
      locationCancelRef.current = cancel;

      timeoutId = window.setTimeout(() => {
        if (!bestPosition) {
          finish(
            reject,
            new Error(
              positionUnavailable
                ? "Your device could not determine its current location within 90 seconds. Turn on device Location Services, allow this browser and the HRMS website to use precise location, then retry."
                : "Location detection timed out after 90 seconds. Keep this page open during the next attempt, enable operating-system and browser location access, and move near an open area. If a laptop or desktop cannot provide a precise location, use the secure QR option to continue on a GPS-capable phone.",
            ),
          );
          return;
        }

        if (bestAccuracy > accuracyLimit) {
          finish(
            reject,
            new Error(
              `Your device reported location accuracy of ±${Math.round(bestAccuracy)} m; HRMS requires ±${Math.round(accuracyLimit)} m or better. Keep this page open while HRMS checks for up to 90 seconds. On a phone, enable device Location Services and grant this browser precise location permission. On a laptop or desktop, enable operating-system location access and connect to Wi-Fi; Wi-Fi-based estimates may be less precise. If this device cannot meet the accuracy requirement, use the secure QR option to continue on a GPS-capable phone. HRMS will not accept manually entered or unverified coordinates.`,
            ),
          );
          return;
        }

        finish(resolve, {
          latitude: bestPosition.coords.latitude,
          longitude: bestPosition.coords.longitude,
          accuracy: bestPosition.coords.accuracy,
          altitude: bestPosition.coords.altitude,
          speed: bestPosition.coords.speed,
          timestamp: bestReceivedAt,
          receivedPerf: bestReceivedPerf,
        });
      }, LOCATION_TIMEOUT_MS);

      try {
        watchId = navigator.geolocation.watchPosition(
          (position) => {
            const { coords } = position;
            if (
              !Number.isFinite(coords.latitude) ||
              coords.latitude < -90 ||
              coords.latitude > 90 ||
              !Number.isFinite(coords.longitude) ||
              coords.longitude < -180 ||
              coords.longitude > 180 ||
              !Number.isFinite(coords.accuracy) ||
              coords.accuracy <= 0 ||
              !Number.isFinite(position.timestamp) ||
              position.timestamp <= 0
            ) {
              return;
            }
            if (coords.accuracy < bestAccuracy) {
              bestPosition = position;
              bestAccuracy = coords.accuracy;
              bestReceivedAt = Date.now() + serverClockOffsetRef.current;
              bestReceivedPerf = performance.now();
            }
            onAccuracyUpdate?.(
              bestAccuracy <= accuracyLimit
                ? `Location accuracy ±${Math.round(bestAccuracy)} m meets the ±${Math.round(accuracyLimit)} m requirement. Holding briefly to confirm a stable reading...`
                : `Location accuracy ±${Math.round(bestAccuracy)} m. Required: ±${Math.round(accuracyLimit)} m or better. Keep the page open; HRMS is waiting for a more precise reading (up to 90 seconds)...`,
            );

            if (
              bestAccuracy <= accuracyLimit &&
              refinementId === undefined
            ) {
              refinementId = window.setTimeout(() => {
                if (!bestPosition) return;
                finish(resolve, {
                  latitude: bestPosition.coords.latitude,
                  longitude: bestPosition.coords.longitude,
                  accuracy: bestPosition.coords.accuracy,
                  altitude: bestPosition.coords.altitude,
                  speed: bestPosition.coords.speed,
                  timestamp: bestReceivedAt,
                  receivedPerf: bestReceivedPerf,
                });
              }, LOCATION_REFINEMENT_MS);
            }
          },
          (locationError) => {
            if (locationError.code === locationError.PERMISSION_DENIED) {
              finish(
                reject,
                new Error(
                  "Location permission was denied. In your device settings, allow Location Services and grant this browser and the HRMS website permission to use precise location. Then return to this page and retry.",
                ),
              );
            } else if (locationError.code === locationError.POSITION_UNAVAILABLE) {
              positionUnavailable = true;
              onAccuracyUpdate?.(
                "Your device has not determined a location yet. Waiting for another reading...",
              );
            } else if (locationError.code === locationError.TIMEOUT) {
              onAccuracyUpdate?.(
                "Location is taking longer than expected. Waiting for a fresh reading...",
              );
            }
          },
          {
            enableHighAccuracy: true,
            timeout: LOCATION_TIMEOUT_MS,
            maximumAge: 0,
          },
        );
      } catch (locationStartError) {
        if (import.meta.env.DEV) {
          console.error(
            "[WFH] Unable to start employee location tracking",
            locationStartError,
          );
        }
        finish(
          reject,
          new Error(
            "Unable to start location detection. Check that Location Services/GPS is enabled and that your browser is allowed to access this site's precise location, then retry.",
          ),
        );
      }
    });

  const registerCurrentLocation = async () => {
    if (workingRef.current) return;
    workingRef.current = true;
    setWorking(true); setError(""); setNotice("");
    try {
      setWorkingMessage("Getting a fresh GPS location for registration...");
      const registerAccuracyLimit = settings?.max_location_accuracy_meters || DEFAULT_MAX_WFH_LOCATION_ACCURACY_METERS;
      const location = await detectLocation((message) => setWorkingMessage(message), registerAccuracyLimit);
      setWorkingMessage("Saving your registered WFH location...");
      const { result } = await sendWithFreshLocation(
        (reading) => apiRequest("/wfh/location/register", {
          method: "POST",
          body: JSON.stringify(locationFields(reading)),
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
      setNotice(`Your WFH location is registered successfully (GPS accuracy ±${Math.round(result.accuracy_meters)} m). HR Admin can now view the registration status.`);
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
        setNotice(`Your current location was verified successfully at ${result.approved_location_name || "your approved WFH location"} (${Math.round(result.distance_meters)} m away).`);
      }
    } catch (e) {
      if (mountedRef.current) setError(e.message || "Unable to verify your location.");
    } finally {
      workingRef.current = false;
      if (mountedRef.current) { setWorking(false); setWorkingMessage(""); }
    }
  };

  const captureCameraFrames = async (actions) => {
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
    streamRef.current = stream;
    setCameraReady(true);
    const video = videoRef.current;
    try {
      if (!video) {
        throw new Error("Unable to start the camera. Please try again.");
      }
      video.srcObject = stream;
      await video.play();
      for (let attempt = 0; video.videoWidth === 0 && attempt < 30; attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 100));
      }
      if (!video.videoWidth || !video.videoHeight) {
        throw new Error("Unable to read the camera. Please try again.");
      }

      const canvas = document.createElement("canvas");
      const context = canvas.getContext("2d");
      if (!context) {
        throw new Error("Unable to capture a camera frame. Please try again.");
      }
      const frames = [];
      // The backend issues three actions for registration and exactly one for
      // attendance verification. Accept both supported challenge shapes; the
      // previous fixed length of two rejected every valid challenge.
      const supportedActions = new Set(["blink", "turn_left", "turn_right"]);
      const validChallenge = Array.isArray(actions) &&
        (actions.length === 1 || actions.length === 3) &&
        actions.every((action) => supportedActions.has(action)) &&
        (actions.length !== 3 || new Set(actions).size === 3);
      if (!validChallenge) {
        throw new Error("The face challenge response was invalid. Refresh the page and retry. If the problem continues, contact HR Admin.");
      }
      setFaceCaptureProgress(0);
      // The API accepts 8–16 frames total. Registration has three liveness
      // actions, so capture five frames per action (15 total); verification
      // has one action, so capture eight frames. Keep each action's full
      // eight-second instruction window while sampling evenly within it.
      const framesPerAction = actions.length === 3 ? 5 : 8;
      const totalFrames = actions.length * framesPerAction;
      const captureIntervalMs = 8000 / framesPerAction;
      for (let actionIndex = 0; actionIndex < actions.length; actionIndex += 1) {
        const action = actions[actionIndex];
        const stepLabel = `Step ${actionIndex + 1} of ${actions.length} — `;
        const prompt = action === "blink"
          ? `${stepLabel}Blink naturally once, then keep looking at the camera.`
          : action === "turn_left"
            ? `${stepLabel}Slowly turn your head to your left, then face forward.`
            : `${stepLabel}Slowly turn your head to your right, then face forward.`;
        setFacePrompt(prompt);
        for (let frameIndex = 0; frameIndex < framesPerAction; frameIndex += 1) {
          setFacePromptSeconds(Math.max(1, Math.ceil(8 - frameIndex * captureIntervalMs / 1000)));
          await new Promise((resolve) => window.setTimeout(resolve, captureIntervalMs));
          const scale = Math.min(1, 640 / video.videoWidth, 480 / video.videoHeight);
          canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
          canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
          context.drawImage(video, 0, 0, canvas.width, canvas.height);
          frames.push(canvas.toDataURL("image/jpeg", 0.68));
          setFaceCaptureProgress(frames.length);
        }
      }
      if (frames.length < 8 || frames.length > 16 || frames.length !== totalFrames) {
        throw new Error("Camera capture did not complete correctly. Please keep your face visible and retry.");
      }
      return frames;
    } finally {
      stream.getTracks().forEach((track) => track.stop());
      streamRef.current = null;
      if (video) video.srcObject = null;
      setCameraReady(false);
      setFacePrompt("");
      setFaceCaptureProgress(0);
      setFacePromptSeconds(8);
    }
  };

  const getLiveFrames = async (purpose, location) => {
    setWorkingMessage("Preparing secure face verification...");
    const challenge = await apiRequest("/wfh/face/challenge", {
      method: "POST",
      body: JSON.stringify({
        purpose,
        ...(location
          ? locationFields(location)
          : {}),
      }),
    });
    setWorkingMessage("Face verification is ready. Follow the instructions shown below and move naturally.");
    const frames = await captureCameraFrames(challenge.actions);
    return { challenge_id: challenge.challenge_id, frames };
  };

  const registerFace = async () => {
    if (!showFaceInstructions) {
      setPendingFaceTask({ type: "register" });
      setShowFaceInstructions(true);
      return;
    }
    setShowFaceInstructions(false);
    setWorking(true);
    setError("");
    setNotice("");
    try {
      const capture = await getLiveFrames("register");
      await apiRequest("/wfh/face/register", {
        method: "POST",
        body: JSON.stringify(capture),
      });
      setNotice("Face registration completed securely.");
      setFallbackRequestPurpose(null);
      setShowFallbackOptions(false);
      if (!fallbackPurpose) await loadSettings();
    } catch (requestError) {
      setFallbackRequestPurpose("register");
      setShowFallbackOptions(false);
      setError(requestError.message || "Face registration failed. Please try again.");
    } finally {
      setWorking(false);
      setWorkingMessage("");
    }
  };

  const markAttendance = async (action) => {
    if (!showFaceInstructions) {
      setPendingFaceTask({ type: "attendance", action });
      setShowFaceInstructions(true);
      return;
    }
    setShowFaceInstructions(false);
    if (workingRef.current) return;
    workingRef.current = true;
    setWorking(true);
    setError("");
    setNotice("");
    setFallbackRequestPurpose(null);
    setShowFallbackOptions(false);
    setFallbackEmailSent(false);
    setLocationResult(null);
    try {
      setWorkingMessage("Checking today's attendance status...");
      const currentSettings = await apiRequest(
        `/wfh/me?purpose=${encodeURIComponent(action)}`,
      );
      if (!mountedRef.current) return;
      setSettings(currentSettings);

      setWorkingMessage("Checking your location...");
      const initialLocation = await detectLocation(
        setWorkingMessage,
        currentSettings.max_location_accuracy_meters,
      );
      setWorkingMessage("Verifying your location against approved WFH places...");
      const verified = await sendWithFreshLocation(
        (reading) => apiRequest("/wfh/location/verify", {
          method: "POST",
          body: JSON.stringify({
            ...locationFields(reading),
            purpose: action,
          }),
        }),
        initialLocation,
        currentSettings.max_location_accuracy_meters,
      );
      const locationVerification = verified.result;
      const location = verified.location;
      if (!mountedRef.current) return;
      setLocationResult({
        distance_meters: locationVerification.distance_meters,
        allowed_radius: locationVerification.allowed_radius,
        approved_location_name: locationVerification.approved_location_name || "Approved location",
      });

      setWorkingMessage("Starting face verification...");
      const capture = await getLiveFrames(action, location);
      if (!mountedRef.current) return;
      // Camera verification can take a while. The server only accepts a recent
      // location reading, so take a new live reading (still fully verified
      // server-side) when the earlier one is getting old.
      let finalLocation = location;
      if (performance.now() - location.receivedPerf > LOCATION_REUSE_LIMIT_MS) {
        setWorkingMessage("Refreshing your location for final verification...");
        finalLocation = await detectLocation(
          setWorkingMessage,
          currentSettings.max_location_accuracy_meters,
        );
        if (!mountedRef.current) return;
      }
      setWorkingMessage("Verifying your face...");
      const { result: record } = await sendWithFreshLocation(
        (reading) => apiRequest(`/wfh/${action.replace("_", "-")}`, {
          method: "POST",
          body: JSON.stringify({
            ...locationFields(reading),
            ...capture,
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
      setNotice(
        `${action === "check_in" ? "WFH Check-In" : "WFH Check-Out"} recorded successfully at ${locationVerification.approved_location_name || "your approved location"}.`,
      );
    } catch (requestError) {
      if (mountedRef.current) {
        setFallbackRequestPurpose(action);
        setShowFallbackOptions(false);
        setError(requestError.message || "Unable to mark WFH attendance.");
        // A late attempt may have raised a manager approval request; show its status.
        if (action === "check_in") loadSettings();
      }
    } finally {
      workingRef.current = false;
      if (mountedRef.current) {
        setWorking(false);
        setWorkingMessage("");
      }
    }
  };

  const updateWfhBreak = async (action) => {
    if (workingRef.current) return;
    workingRef.current = true;
    setWorking(true);
    setError("");
    setNotice("");
    try {
      const result = await apiRequest(`/wfh/break/${action}`, { method: "POST" });
      setSettings((current) => current ? {
        ...current,
        attendance: result.attendance,
        wfh_breaks: result.wfh_breaks || [],
      } : current);
      setNotice(action === "start"
        ? "Your WFH break has started. Remember to end the break before checking out."
        : "Your WFH break has ended. You can resume work.");
    } catch (requestError) {
      setError(requestError.message || `Unable to ${action} your WFH break.`);
    } finally {
      workingRef.current = false;
      if (mountedRef.current) setWorking(false);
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
  const canStartBreak = Boolean(attendance?.check_in_time && !attendance?.check_out_time && !activeBreak);
  const canEndBreak = Boolean(attendance?.check_in_time && !attendance?.check_out_time && activeBreak);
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
    !todayAttendanceAlreadyMarked &&
    !hasFullDayLeave &&
    !lateCheckInBlocked;
  const canCheckOut =
    settings?.is_wfh_enabled &&
    settings?.face_registered &&
    attendance?.check_in_time &&
    !attendance?.check_out_time &&
    !activeBreak;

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
  const checkInReady = Boolean(canCheckIn && locationReady && !blockedByDay && !checkInNotOpen);
  const checkOutReady = Boolean(canCheckOut && locationReady && !checkOutNotOpen);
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
  const faceStepCount = pendingFaceTask?.type === "register" ? 15 : 8;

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
            <a className="btn btn-outline-secondary" href="/WFH_Attendance_Guidance.pdf" target="_blank" rel="noopener noreferrer">
              <i className="bi bi-file-earmark-pdf me-1" aria-hidden="true" />Guidance
            </a>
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

        {(error || notice) && (
          <div className="wfh-feedback-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) { setError(""); setNotice(""); } }}>
            <section className={`wfh-feedback-dialog ${error ? "is-error" : "is-success"}`} role={error ? "alertdialog" : "dialog"} aria-modal="true" aria-labelledby="wfh-feedback-title" aria-describedby="wfh-feedback-message">
              <div className="wfh-feedback-head">
                <div className="wfh-feedback-icon" aria-hidden="true"><i className={`bi ${error ? "bi-exclamation-triangle-fill" : "bi-check-circle-fill"}`} /></div>
                <div className="flex-grow-1 min-w-0">
                  <h3 className="h5 mb-2" id="wfh-feedback-title">{error ? "WFH Attendance — Unable to Continue" : "WFH Attendance — Successfully Completed"}</h3>
                  <p className="mb-0" id="wfh-feedback-message">{error || notice}</p>
                </div>
                <button type="button" className="btn-close flex-shrink-0" aria-label="Close message" onClick={() => { setError(""); setNotice(""); }} />
              </div>
              <div className="d-flex justify-content-end mt-4">
                <button type="button" className="btn btn-primary px-4" onClick={() => { setError(""); setNotice(""); }}>OK</button>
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
                    {!working && <button type="button" className="btn-close" aria-label="Close instructions" onClick={() => { setShowFaceInstructions(false); setPendingFaceTask(null); }} />}
                  </div>
                  <div className="wfh-verify-panel" aria-label="Live verification">
                {showFaceInstructions && (
                  <div className="p-3 border rounded-3 bg-white mb-3" role="region" aria-labelledby="wfh-face-guide-title">
                    <h3 className="h6 mb-2" id="wfh-face-guide-title">Before face {pendingFaceTask?.type === "register" ? "registration" : "verification"}</h3>
                    <p className="small text-muted mb-2">Read the guidance before continuing. Registration has three prompts; attendance verification has one prompt. Each prompt has an 8-second capture window.</p>
                    <ol className="small ps-3 mb-3">
                      <li>Allow camera access and sit facing the camera in even, front-facing light.</li>
                      <li>Keep your complete face visible, remove anything covering your eyes, and look toward the camera.</li>
                      {pendingFaceTask?.type === "register" ? (
                        <>
                          <li><strong>Example 1 — Blink:</strong> Blink naturally once, then look forward.</li>
                          <li><strong>Example 2 — Turn left:</strong> Slowly turn your head to your left, then return to centre.</li>
                          <li><strong>Example 3 — Turn right:</strong> Slowly turn your head to your right, then return to centre.</li>
                        </>
                      ) : (
                        <li><strong>Example prompt:</strong> Follow the single live action shown on screen (blink or turn your head as instructed) while HRMS compares your face with your registered template.</li>
                      )}
                      <li>Complete each action naturally. HRMS validates liveness and face identity; raw camera frames are not shown or stored as plain images.</li>
                    </ol>
                    <div className="d-flex flex-wrap gap-2">
                      <button type="button" className="btn btn-primary" onClick={() => pendingFaceTask?.type === "register" ? registerFace() : markAttendance(pendingFaceTask.action)}>I have read the instructions — Continue</button>
                      <button type="button" className="btn btn-outline-secondary" onClick={() => { setShowFaceInstructions(false); setPendingFaceTask(null); }}>Cancel</button>
                    </div>
                  </div>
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
                    <div className="text-success fw-semibold"><i className="bi bi-geo-alt-fill me-2" aria-hidden="true" />{locationResult.approved_location_name || "Approved location"} · {locationResult.distance_meters} meters away</div>
                    <div className="text-muted">Within allowed {locationResult.allowed_radius} metre radius</div>
                  </div>
                )}
                <div className="wfh-camera-frame" style={{ display: cameraReady ? "block" : "none" }}>
                  <video ref={videoRef} className="wfh-camera-video" autoPlay muted playsInline aria-label="Live face registration and attendance camera" />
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
                <div className="wfh-alert is-ok" role="status"><i className="bi bi-check-circle-fill" aria-hidden="true" />Schedule Adjusted – Approved by Reporting Manager. Approved hours: <strong>{formatTime(settings.wfh_day.wfh_permission.time_adjustment.approved_check_in)} – {formatTime(settings.wfh_day.wfh_permission.time_adjustment.approved_check_out)}</strong>.</div>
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
                  <div className="wfh-alert is-ok" role="status">Late check-in approved by your reporting manager. You can check in until <strong>{formatTime(latePermission.extended_deadline)}</strong>.</div>
                ) : latePermission.status === "approved" ? (
                  <div className="wfh-alert is-bad" role="status">Your approved late check-in permission expired at <strong>{formatTime(latePermission.extended_deadline)}</strong>. Check-in is no longer available today.</div>
                ) : latePermission.status === "pending" ? (
                  <div className="wfh-alert is-warn" role="status">Late check-in request submitted to your reporting manager and awaiting approval. Check-in is disabled until it is approved{latePermission.is_expired ? "; the late check-in period has now ended." : <>, and will then be available until <strong>{formatTime(latePermission.extended_deadline)}</strong>.</>}</div>
                ) : latePermission.status === "rejected" ? (
                  <div className="wfh-alert is-bad" role="status"><span>Your reporting manager rejected late check-in permission for today. Check-in is not available outside the normal window (closed at {formatTime(latePermission.normal_deadline)}).{latePermission.decision_remarks && <span className="d-block small mt-1">Remarks: {latePermission.decision_remarks}</span>}</span></div>
                ) : latePermission.is_expired ? (
                  <div className="wfh-alert is-bad" role="status">The WFH check-in window closed at {formatTime(latePermission.normal_deadline)} and the late check-in permission period ended at {formatTime(latePermission.extended_deadline)}. Please contact HR Admin.</div>
                ) : (
                  <div className="wfh-alert is-warn" role="status">The normal WFH check-in window closed at <strong>{formatTime(latePermission.normal_deadline)}</strong>. Late check-in requires reporting-manager approval. Select Check In to send an approval request to your reporting manager.</div>
                )
              )}
              {activeBreak && <div className="wfh-alert is-info" role="status"><i className="bi bi-cup-hot" aria-hidden="true" />Break in progress. End the break before checking out.</div>}
              {attendance?.check_in_time && !attendance?.check_out_time && checkOutNotOpen && (
                <div className="wfh-alert is-info" role="status"><i className="bi bi-hourglass-split" aria-hidden="true" />WFH check-out opens at <strong>{formatTime(dayPermission.check_out_opens)}</strong> (15 minutes before your end time).</div>
              )}

              <div className="wfh-big-actions">
                {canCheckIn && (!fallbackPurpose || fallbackPurpose === "check_in") && (
                  <button type="button" className="btn btn-primary" onClick={() => markAttendance("check_in")} disabled={working || !checkInReady}>
                    <i className="bi bi-box-arrow-in-right me-2" aria-hidden="true" />{error && fallbackRequestPurpose === "check_in" ? "Retry Check In" : "Check In"}
                  </button>
                )}
                {canStartBreak && (
                  <button type="button" className="btn btn-outline-primary" onClick={() => updateWfhBreak("start")} disabled={working}>
                    <i className="bi bi-cup-hot me-2" aria-hidden="true" />Start Break
                  </button>
                )}
                {canEndBreak && (
                  <button type="button" className="btn btn-warning" onClick={() => updateWfhBreak("end")} disabled={working}>
                    <i className="bi bi-play-circle me-2" aria-hidden="true" />End Break
                  </button>
                )}
                {canCheckOut && (!fallbackPurpose || fallbackPurpose === "check_out") && (
                  <button type="button" className="btn btn-primary" onClick={() => markAttendance("check_out")} disabled={working || !checkOutReady}>
                    <i className="bi bi-box-arrow-right me-2" aria-hidden="true" />{error && fallbackRequestPurpose === "check_out" ? "Retry Check Out" : "Check Out"}
                  </button>
                )}
                {settings.face_registered && todayAttendanceAlreadyMarked && !attendance && (
                  <div className="wfh-alert is-warn" style={{ flex: "1 1 100%" }}>Attendance is already marked for today. Contact HR Admin if you believe this is incorrect.</div>
                )}
                {attendance?.check_out_time && (
                  <div className="wfh-alert is-ok" style={{ flex: "1 1 100%" }}><i className="bi bi-check-circle-fill" aria-hidden="true" />Today&apos;s WFH attendance is complete.</div>
                )}
              </div>

              <div>
                <h3 className="wfh-sub-title">Daily timeline</h3>
                <WfhTimeline key={day?.date || "none"} timeline={day?.timeline || null} />
              </div>
            </SectionCard>
          </>
        )}
      </div>
    </div>
  );
}

export default WfhAttendance;

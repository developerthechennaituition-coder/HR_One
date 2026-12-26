import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import WfhLeafletMap from "../components/WfhLeafletMap.jsx";
import WfhSessionDetailsModal from "../components/WfhSessionDetailsModal.jsx";
import WfhIncidentRegister from "../components/WfhIncidentRegister.jsx";
import WfhCompliancePanel, { ComplianceBar } from "../components/WfhCompliancePanel.jsx";
import { isValidWfhPoint } from "../services/wfhMap.js";
import "../styles-10.css";
import useLiveRefresh from "../services/useLiveRefresh.js";

const API = `${HRONE_API_BASE}/api/attendance/wfh/tracking/team`;
// GPS pings do not raise change events, so the live view polls; the poll
// pauses while the tab is hidden and refreshes as soon as it is shown again.
const REFRESH_MS = 15000;
// Same as the server's WFH_GPS_STALE_AFTER_SECONDS: with the screen off,
// phones send readings in delayed batches, so allow 5 minutes of quiet.
const SILENT_AFTER_SECONDS = 300;
function organizationDate(timeZone = "Asia/Kolkata") {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit",
  }).format(new Date());
}

function getToken(session) {
  if (session?.token) return session.token;
  try { return JSON.parse(sessionStorage.getItem("hrms_session") || "null")?.token || ""; }
  catch { return ""; }
}

function ist(value) {
  if (!value) return "Awaiting first GPS update";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Awaiting first GPS update";
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true,
  }).formatToParts(date);
  const part = (key) => parts.find((item) => item.type === key)?.value || "";
  return `${part("day")} ${part("month")} ${part("year")}, ${part("hour")}:${part("minute")}:${part("second")} ${part("dayPeriod").toUpperCase()} IST`;
}

function ago(value) {
  if (!value) return null;
  const seconds = Math.max(0, Math.round((Date.now() - new Date(value).getTime()) / 1000));
  if (Number.isNaN(seconds)) return null;
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  return `${Math.floor(seconds / 3600)} h ${Math.floor((seconds % 3600) / 60)} min ago`;
}

// Battery and last contact, so a flat or silent phone is not mistaken for a breach.
function PhoneHealth({ employee }) {
  if (!employee.is_checked_in) return null;
  const battery = employee.battery_pct == null ? null : Math.round(Number(employee.battery_pct));
  const batteryIcon = battery == null ? "bi-battery" : battery <= 15 ? "bi-battery" : battery <= 50 ? "bi-battery-half" : "bi-battery-full";
  const contactSeconds = employee.last_contact_at ? (Date.now() - new Date(employee.last_contact_at).getTime()) / 1000 : null;
  const silent = contactSeconds == null || contactSeconds > SILENT_AFTER_SECONDS;
  return (
    <div className="d-flex flex-wrap gap-3 small mt-1">
      <span className={battery != null && battery <= 15 ? "text-danger fw-semibold" : "text-muted"} title={employee.battery_at ? `Reported ${ago(employee.battery_at)}` : "Battery is reported by the Android app only"}>
        <i className={`bi ${batteryIcon} me-1`} aria-hidden="true" />{battery == null ? "Battery not reported" : `Battery ${battery}%`}
      </span>
      <span className={silent ? "text-warning fw-semibold" : "text-muted"}>
        <i className="bi bi-broadcast me-1" aria-hidden="true" />{employee.last_contact_at ? `Phone last contacted ${ago(employee.last_contact_at)}` : "No contact from phone yet"}
      </span>
      {employee.is_moving != null && <span className="text-muted"><i className={`bi ${employee.is_moving ? "bi-person-walking" : "bi-house"} me-1`} aria-hidden="true" />{employee.is_moving ? "Moving" : "Stationary"}</span>}
    </div>
  );
}

function statusInfo(status) {
  const key = String(status || "").toLowerCase();
  if (key === "within_radius") return { label: "Inside Approved Location", cls: "success", icon: "bi-geo-alt-fill" };
  if (key === "outside") return { label: "Outside Approved Location", cls: "danger", icon: "bi-exclamation-triangle-fill" };
  if (key === "gps_unavailable") return { label: "GPS Unavailable", cls: "warning", icon: "bi-geo-alt" };
  if (key === "gps_inaccurate") return { label: "GPS accuracy insufficient", cls: "warning", icon: "bi-crosshair" };
  if (key === "waiting_for_gps") return { label: "Pending", cls: "warning", icon: "bi-hourglass-split" };
  if (key === "stopped") return { label: "Tracking stopped", cls: "secondary", icon: "bi-stop-circle" };
  return { label: "Tracking status unavailable", cls: "secondary", icon: "bi-question-circle" };
}

// Why no fresh GPS reading arrives: the phone itself is silent (HR One was
// closed by the phone, phone off or offline) or it is online but cannot get
// a usable GPS fix (indoors, Location switched off, weak signal).
function gpsGapReason(employee, nowMs = Date.now()) {
  if (!employee?.is_checked_in) return null;
  const contactMs = employee.last_contact_at ? Date.parse(employee.last_contact_at) : NaN;
  const fixMs = employee.last_gps_fix_at ? Date.parse(employee.last_gps_fix_at) : NaN;
  const contactAge = Number.isFinite(contactMs) ? (nowMs - contactMs) / 1000 : Infinity;
  const fixAge = Number.isFinite(fixMs) ? (nowMs - fixMs) / 1000 : Infinity;
  if (contactAge > SILENT_AFTER_SECONDS) return { kind: "silent", since: Number.isFinite(contactMs) ? employee.last_contact_at : null };
  if (fixAge > SILENT_AFTER_SECONDS) return { kind: "weak_gps", since: Number.isFinite(fixMs) ? employee.last_gps_fix_at : null };
  return null;
}

function statusInfoFor(employee) {
  const info = statusInfo(employee?.tracking_status);
  if (String(employee?.tracking_status || "").toLowerCase() !== "gps_unavailable") return info;
  const gap = gpsGapReason(employee);
  if (gap?.kind === "silent") return { ...info, label: "GPS Unavailable · phone silent", icon: "bi-phone" };
  if (gap?.kind === "weak_gps") return { ...info, label: "GPS Unavailable · weak GPS", icon: "bi-reception-1" };
  return info;
}

function trackingMessage(employee) {
  const status = String(employee?.tracking_status || "").toLowerCase();
  const gap = status === "gps_unavailable" ? gpsGapReason(employee) : null;
  if (gap?.kind === "silent") {
    return `No contact from the phone ${gap.since ? `for ${ago(gap.since).replace(" ago", "")}` : "since check-in"}. HR One was most likely closed by the phone's battery manager, or the phone is switched off or offline. Ask the employee to open HR One; the phone-settings checklist on WFH Attendance shows what to fix.`;
  }
  if (gap?.kind === "weak_gps") {
    return `The phone is online (last contact ${ago(employee.last_contact_at)}) but has not delivered a usable GPS fix ${gap.since ? `for ${ago(gap.since).replace(" ago", "")}` : "yet"}. Location may be switched off, or the signal is weak indoors. This is not treated as leaving the approved area.`;
  }
  if (status === "outside") {
    const distance = employee.distance_m == null ? "Distance could not be calculated" : `${Math.round(Number(employee.distance_m))} m from the approved location`;
    return `Outside approved WFH area. Latest verified GPS reading is ${distance}.`;
  }
  if (status === "gps_unavailable") {
    return employee.latitude != null && employee.longitude != null
      ? `No new GPS reading has been received. The last verified position is shown from ${ist(employee.last_update_at)}.`
      : "No verified GPS reading has been received for this working session. Check that precise location and background location permissions are enabled on the employee’s phone.";
  }
  if (status === "gps_inaccurate") return "The latest phone location did not meet HRMS GPS accuracy requirements. A more accurate reading is needed.";
  if (status === "waiting_for_gps") return "The working session is active and HRMS is waiting for the first verified phone GPS reading.";
  if (status === "within_radius") return "The latest verified phone GPS reading is inside the approved WFH area.";
  if (status === "stopped") {
    const reason = String(employee?.tracking_stop_reason || "").toLowerCase();
    if (reason === "break") return "GPS tracking stopped because the employee checked out for a break. Tracking resumes when the next WFH working session starts.";
    if (reason === "checkout") return "GPS tracking stopped because the employee completed the final Check-Out for this date.";
    if (reason === "logout") return "GPS tracking stopped because the employee logged out.";
    return "The working session has ended. Live tracking is stopped; recorded session history remains available.";
  }
  return "The current GPS tracking status could not be confirmed.";
}

export default function WfhLiveTracking({ session }) {
  const [employees, setEmployees] = useState([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [lastRefresh, setLastRefresh] = useState(null);
  const [statusFilter, setStatusFilter] = useState("all");
  const [departmentFilter, setDepartmentFilter] = useState("all");
  const [employeeFilter, setEmployeeFilter] = useState("all");
  const [employeeSearch, setEmployeeSearch] = useState("");
  const [organizationTimezone, setOrganizationTimezone] = useState("Asia/Kolkata");
  const [selectedDate, setSelectedDate] = useState(() => organizationDate());
  const organizationTimezoneInitialized = useRef(false);
  const [selectedMapEmployeeId, setSelectedMapEmployeeId] = useState(null);
  const [sessionDetailsEmployee, setSessionDetailsEmployee] = useState(null);
  const [employeePage, setEmployeePage] = useState(1);
  // Bumped by Reset: makes the map fit all employees again.
  const [mapFitNonce, setMapFitNonce] = useState(0);
  // How much of today's route the map draws: "day", "4h" or "1h".
  const [trailWindow, setTrailWindow] = useState("day");
  const [selectedEmployeeIds, setSelectedEmployeeIds] = useState([]);
  const [tab, setTab] = useState("live");
  const token = getToken(session);

  const load = useCallback(async (quiet = false) => {
    if (!token) { setError("Your login session has expired. Please sign in again."); setLoading(false); return; }
    if (quiet) setRefreshing(true); else setLoading(true);
    try {
      const requestUrl = organizationTimezoneInitialized.current
        ? `${API}?attendance_date=${encodeURIComponent(selectedDate)}`
        : API;
      const response = await fetch(requestUrl, {
        headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
        cache: "no-store",
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data?.detail || "Unable to load authorized WFH live tracking.");
      setEmployees(Array.isArray(data?.items) ? data.items : []);
      if (!organizationTimezoneInitialized.current) {
        const serverTimezone = data?.organization_timezone || "Asia/Kolkata";
        setOrganizationTimezone(serverTimezone);
        setSelectedDate(data?.attendance_date || organizationDate(serverTimezone));
        organizationTimezoneInitialized.current = true;
      }
      setLastRefresh(new Date());
      setError("");
    } catch (err) {
      setError(err?.message || "Live tracking is temporarily unavailable.");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, [token, selectedDate, organizationTimezone]);

  useEffect(() => {
    load(false);
  }, [load]);
  useLiveRefresh(() => load(true), { intervalMs: REFRESH_MS });

  const activeEmployees = useMemo(() => employees.filter((item) => item.is_checked_in), [employees]);
  const stoppedEmployees = useMemo(() => employees.filter((item) => !item.is_checked_in), [employees]);
  const matchesStatus = (item, value) => value === "all" ||
    (value === "active" ? Boolean(item.is_checked_in) :
      value === "stopped" ? !item.is_checked_in :
        String(item.tracking_status || "").toLowerCase() === value);
  const searchText = employeeSearch.trim().toLocaleLowerCase();
  const matchesSearch = (item) => !searchText ||
    String(item.employee_name || "").toLocaleLowerCase().includes(searchText) ||
    String(item.employee_id || "").toLocaleLowerCase().includes(searchText);

  // Each filter's options are derived from the other active filters. This keeps
  // the controls mutually dependent without hiding a valid selected value.
  const departments = useMemo(() => [...new Set(employees.filter((item) =>
    matchesStatus(item, statusFilter) &&
    (employeeFilter === "all" || String(item.user_id) === employeeFilter) &&
    matchesSearch(item)
  ).map((item) => item.department).filter(Boolean))].sort(),
  [employees, statusFilter, employeeFilter, searchText]);

  const statusOptions = useMemo(() => {
    const available = new Set();
    employees.filter((item) =>
      (departmentFilter === "all" || (item.department || "") === departmentFilter) &&
      (employeeFilter === "all" || String(item.user_id) === employeeFilter) &&
      matchesSearch(item)
    ).forEach((item) => {
      available.add(item.is_checked_in ? "active" : "stopped");
      if (item.tracking_status) available.add(String(item.tracking_status).toLowerCase());
    });
    return [
      ["active", "Currently tracking"], ["stopped", "Tracking stopped"],
      ["within_radius", "Inside Approved Location"], ["outside", "Outside Approved Location"],
      ["waiting_for_gps", "Pending"], ["gps_unavailable", "GPS Unavailable"],
      ["gps_inaccurate", "GPS accuracy insufficient"],
    ].filter(([value]) => available.has(value));
  }, [employees, departmentFilter, employeeFilter, searchText]);

  const employeeOptions = useMemo(() => employees.filter((item) =>
    matchesStatus(item, statusFilter) &&
    (departmentFilter === "all" || (item.department || "") === departmentFilter) &&
    matchesSearch(item)
  ).sort((a, b) =>
    String(a.employee_name || a.employee_id || "").localeCompare(String(b.employee_name || b.employee_id || ""))
  ), [employees, statusFilter, departmentFilter, searchText]);

  const filteredEmployees = useMemo(() => employees.filter((item) =>
    matchesStatus(item, statusFilter) &&
    (departmentFilter === "all" || (item.department || "") === departmentFilter) &&
    (employeeFilter === "all" || String(item.user_id) === employeeFilter) &&
    matchesSearch(item)
  ), [employees, statusFilter, departmentFilter, employeeFilter, searchText]);
  const selectedMapEmployee = useMemo(() => employees.find((item) =>
    String(item.user_id) === String(selectedMapEmployeeId)
  ) || null, [employees, selectedMapEmployeeId]);
  const EMPLOYEES_PER_PAGE = 9; // Three visible rows on a three-column desktop layout.
  const totalEmployeePages = Math.max(1, Math.ceil(filteredEmployees.length / EMPLOYEES_PER_PAGE));
  const pagedEmployees = filteredEmployees.slice((employeePage - 1) * EMPLOYEES_PER_PAGE, employeePage * EMPLOYEES_PER_PAGE);

  useEffect(() => { setEmployeePage(1); }, [employeeFilter, statusFilter, departmentFilter, employeeSearch, selectedDate]);

  useEffect(() => {
    if (departmentFilter !== "all" && !departments.includes(departmentFilter)) setDepartmentFilter("all");
    if (statusFilter !== "all" && !statusOptions.some(([value]) => value === statusFilter)) setStatusFilter("all");
    if (employeeFilter !== "all" && !employeeOptions.some((item) => String(item.user_id) === employeeFilter)) setEmployeeFilter("all");
  }, [departmentFilter, statusFilter, employeeFilter, departments, statusOptions, employeeOptions]);

  // Keep map actions defined inside the page component. These handlers are
  // referenced by JSX; an omitted handler causes a render-time ReferenceError
  // and leaves the entire lazy-loaded route blank.
  const resetMap = useCallback(() => {
    setSelectedEmployeeIds([]);
    setSelectedMapEmployeeId(null);
    setMapFitNonce((value) => value + 1);
  }, []);

  const toggleEmployeeTracking = useCallback((userId) => {
    const id = String(userId);
    setSelectedEmployeeIds((current) => current.includes(id)
      ? current.filter((selectedId) => selectedId !== id)
      : [...current, id]);
  }, []);

  const located = useMemo(() => employees.filter((item) => selectedEmployeeIds.length === 0 || selectedEmployeeIds.includes(String(item.user_id))).flatMap((item) => {
    const isActive = Boolean(item.is_checked_in);
    const liveLat = isActive ? item.latitude : item.final_check_out?.latitude;
    const liveLon = isActive ? item.longitude : item.final_check_out?.longitude;
    const hasLiveCoordinate = liveLat != null && liveLon != null;
    // When GPS is pending/unavailable, show only the approved-area reference
    // pin (never describe it as the employee's current position).
    const lat = hasLiveCoordinate ? liveLat : (isActive ? item.approved_latitude : null);
    const lon = hasLiveCoordinate ? liveLon : (isActive ? item.approved_longitude : null);
    const latitude = Number(lat), longitude = Number(lon);
    if (lat == null || lon == null || !isValidWfhPoint({ latitude, longitude })) return [];
    const approvedLatitude = isActive ? item.approved_latitude : item.final_check_out?.approved_latitude;
    const approvedLongitude = isActive ? item.approved_longitude : item.final_check_out?.approved_longitude;
    return [{ ...item, latitude, longitude,
      approved_latitude: isValidWfhPoint({ latitude: approvedLatitude, longitude: approvedLongitude }) ? Number(approvedLatitude) : null,
      approved_longitude: isValidWfhPoint({ latitude: approvedLatitude, longitude: approvedLongitude }) ? Number(approvedLongitude) : null,
      radius_m: isActive ? item.radius_m : item.final_check_out?.radius_m,
      map_is_completed: !isActive,
      map_is_pending: isActive && !hasLiveCoordinate,
    }];
  }), [employees, selectedEmployeeIds]);

  const mapStatusColor = useCallback((employee) => {
    if (employee.map_is_completed) return "#64748b";
    const info = statusInfoFor(employee);
    return info.cls === "success" ? "#16834a" : info.cls === "danger" ? "#d63939" : "#d18a00";
  }, []);
  const mapStatusLabel = useCallback((employee) => (
    employee.map_is_completed ? "Tracking stopped" : statusInfoFor(employee).label
  ), []);
  // Refit when the set of mapped employees changes or Reset is pressed.
  const mapFitKey = `${located.map((item) => String(item.user_id)).sort().join(",")}|${mapFitNonce}`;
  const trailSinceMs = useMemo(() => {
    const hours = trailWindow === "1h" ? 1 : trailWindow === "4h" ? 4 : null;
    return hours ? (lastRefresh ? lastRefresh.getTime() : Date.now()) - hours * 3600 * 1000 : null;
  }, [trailWindow, lastRefresh]);

  if (!loading && !error && employees.length === 0) {
    return <section className="card border-0 shadow-sm m-3"><div className="card-body py-5 text-center">
      <div className="mb-2"><i className="bi bi-geo-alt fs-2 text-muted" aria-hidden="true" /></div>
      <h2 className="h5">WFH Live Tracking is unavailable</h2>
      <p className="text-muted mb-0">No team members currently have GPS Track enabled by both the organization setting and their individual WFH permission.</p>
    </div></section>;
  }

  return (
    <main className="wfh-live-page container-fluid py-3 px-2 px-md-3">
      <header className="wfh-live-header d-flex flex-wrap justify-content-between align-items-start gap-3 mb-3">
        <div>
          <div className="d-flex align-items-center gap-2 mb-1"><span className="wfh-live-title-icon"><i className="bi bi-geo-alt-fill" /></span><h2 className="h4 mb-0">WFH Live Employee Tracking</h2></div>
          <p className="text-muted small mb-0">Live GPS status and verified employee locations for your authorized reporting scope.</p>
        </div>
        <div className="d-flex align-items-center flex-wrap gap-2">
          <span className="wfh-live-refresh-text"><i className="bi bi-arrow-repeat me-1" />Auto-refresh every 30 seconds</span>
          <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => load(true)} disabled={refreshing}>
            <i className={`bi ${refreshing ? "bi-arrow-repeat" : "bi-arrow-clockwise"} me-1`} />Refresh
          </button>
        </div>
      </header>

      {error && <div className="alert alert-warning py-2" role="alert">{error}</div>}

      <ul className="nav nav-tabs mb-3" role="tablist">
        {[["live", "Live map", "bi-geo-alt"], ["incidents", "Incidents", "bi-exclamation-triangle"], ["compliance", "Compliance", "bi-pie-chart"]].map(([key, label, icon]) => (
          <li className="nav-item" role="presentation" key={key}>
            <button type="button" role="tab" aria-selected={tab === key} className={`nav-link ${tab === key ? "active" : ""}`} onClick={() => setTab(key)}>
              <i className={`bi ${icon} me-1`} aria-hidden="true" />{label}
            </button>
          </li>
        ))}
      </ul>

      {tab === "incidents" && <WfhIncidentRegister token={token} employees={employees} />}
      {tab === "compliance" && <WfhCompliancePanel token={token} employees={employees} />}

      {tab === "live" && <>

      <section className="alert alert-light border d-flex align-items-start gap-2 py-3 mb-3" aria-label="Tracking status information">
        <i className="bi bi-info-circle-fill text-primary mt-1" aria-hidden="true" />
        <div className="small"><strong className="d-block mb-1">About Tracking Stopped</strong>
          GPS tracking automatically stops when an employee completes Check-Out or the WFH working session is closed. A stopped session is retained in the attendance record for history, but it is no longer treated as a live location. Employees who are still checked in but have not sent a fresh GPS reading are shown as GPS unavailable or waiting for GPS.
        </div>
      </section>

      <section className="wfh-live-map-card card border-0 shadow-sm mb-3">
        <div className="card-header bg-white d-flex flex-wrap justify-content-between align-items-center gap-2 py-3">
          <div><h3 className="h6 mb-1">Employee Live Location Map</h3><div className="small text-muted">Live GPS positions on OpenStreetMap with approved areas and the day's route. Arrows show the direction of movement; red parts are outside the approved area. Hover or tap a dot for its time. Select an employee marker to view details.</div></div>
          <div className="d-flex align-items-center gap-2 flex-wrap"><span className="badge rounded-pill text-bg-primary">{activeEmployees.length} active · {stoppedEmployees.length} completed · {located.length} mapped</span><select className="form-select form-select-sm w-auto" value={trailWindow} onChange={(event) => setTrailWindow(event.target.value)} aria-label="Route shown on the map"><option value="day">Route: whole day</option><option value="4h">Route: last 4 hours</option><option value="1h">Route: last 1 hour</option></select><button type="button" className="btn btn-sm btn-outline-secondary" onClick={resetMap}><i className="bi bi-arrow-counterclockwise me-1" />Reset</button></div>
        </div>
        <div className="wfh-live-map">
          <WfhLeafletMap
            employees={located}
            selectedEmployeeId={selectedMapEmployeeId}
            onSelectEmployee={setSelectedMapEmployeeId}
            statusColor={mapStatusColor}
            statusLabel={mapStatusLabel}
            sinceMs={trailSinceMs}
            fitKey={mapFitKey}
            timeZone={organizationTimezone}
          />
          {!located.length && <div className="wfh-live-map-empty wfh-live-map-empty-overlay"><i className="bi bi-map" /><strong>{loading ? "Loading live employee locations…" : selectedEmployeeIds.length ? "GPS location is currently unavailable for the selected employee(s)." : activeEmployees.length ? "Waiting for verified GPS coordinates" : stoppedEmployees.length ? "No active tracking sessions" : "No WFH attendance records today"}</strong><span>{activeEmployees.length ? "Employees without a fresh GPS reading remain visible in the details below. No location is estimated." : stoppedEmployees.length ? "Today's completed sessions are retained below as Tracking Stopped; only checked-in employees appear on the live map." : "Authorized WFH employees appear here after successfully checking in."}</span></div>}
        </div>
        <div className="card-footer bg-white d-flex flex-wrap gap-3 small text-muted py-2">
          <span><i className="bi bi-circle-fill text-primary me-1" />Moving / active: {activeEmployees.filter((item) => item.tracking_status === "within_radius" || item.tracking_status === "outside").length}</span>
          <span><i className="bi bi-circle-fill text-warning me-1" />Waiting / unavailable: {activeEmployees.filter((item) => !["within_radius", "outside"].includes(item.tracking_status)).length}</span>
          <span><i className="bi bi-circle-fill text-secondary me-1" />Stopped: {stoppedEmployees.length}</span>
          <span><i className="bi bi-circle-fill text-success me-1" />Inside Approved Location</span>
          <span><i className="bi bi-circle-fill text-danger me-1" />Outside Approved Location</span>
          <span><i className="bi bi-circle-fill text-warning me-1" />GPS Unavailable / Pending (approved-area reference)</span>
          <span><i className="bi bi-circle text-success me-1" />Approved geofence area</span>
          <span><span className="wfh-legend-line" style={{ background: "#2563eb" }} />Route with direction arrows</span>
          <span><span className="wfh-legend-line" style={{ background: "#dc2626" }} />Route outside the approved area</span>
          <span className="ms-auto">Last refreshed: {lastRefresh ? ist(lastRefresh.toISOString()) : "—"}</span>
        </div>
      </section>

      {selectedMapEmployee && <div className="card border-primary shadow-sm mb-3" role="dialog" aria-label="Selected employee live location details">
        <div className="card-header bg-white d-flex justify-content-between align-items-center gap-2">
          <div><strong>{selectedMapEmployee.employee_name || "Employee"}</strong><div className="small text-muted">{selectedMapEmployee.employee_id || "Employee ID unavailable"}{selectedMapEmployee.department ? ` · ${selectedMapEmployee.department}` : ""}</div></div>
          <button type="button" className="btn-close" aria-label="Close employee details" onClick={() => setSelectedMapEmployeeId(null)} />
        </div>
        <div className="card-body py-2"><div className="row g-2 small">
          <div className="col-6 col-md-3"><span className="text-muted d-block">Tracking status</span><strong>{statusInfoFor(selectedMapEmployee).label}</strong></div>
          <div className="col-6 col-md-3"><span className="text-muted d-block">Last GPS update</span><strong>{ist(selectedMapEmployee.last_update_at)}</strong></div>
          <div className="col-6 col-md-3"><span className="text-muted d-block">Current latitude</span><strong>{selectedMapEmployee.latitude == null ? "Unavailable" : Number(selectedMapEmployee.latitude).toFixed(6)}</strong></div>
          <div className="col-6 col-md-3"><span className="text-muted d-block">Current longitude</span><strong>{selectedMapEmployee.longitude == null ? "Unavailable" : Number(selectedMapEmployee.longitude).toFixed(6)}</strong></div>
          <div className="col-12"><span className="text-muted d-block">GPS device</span><strong>{selectedMapEmployee.last_gps_device === "android_app" ? "HRMS Android mobile app" : selectedMapEmployee.last_gps_device === "web_browser" ? "Web browser" : "Device source not reported"}</strong></div>
        </div></div>
      </div>}

      <section className="wfh-live-employees-section">
        <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-2"><div><h3 className="h6 mb-1">WFH Employee Details</h3><p className="small text-muted mb-0">Attendance sessions and active or completed tracking status.</p></div><span className="small text-muted">{activeEmployees.length} active · {stoppedEmployees.length} stopped · {selectedDate}</span></div>
        <div className="wfh-live-filters card border-0 shadow-sm p-3 mb-3">
          <div className="row g-2 align-items-end">
            <div className="col-12 col-sm-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-filter-date">Attendance date</label><input id="wfh-filter-date" type="date" className="form-control form-control-sm" value={selectedDate} max={organizationDate(organizationTimezone)} onChange={(event) => {
              setSelectedDate(event.target.value || organizationDate(organizationTimezone));
              setEmployees([]);
              setLoading(true);
              setSelectedMapEmployeeId(null);
              setSessionDetailsEmployee(null);
              setSelectedEmployeeIds([]);
            }} /></div>
            <div className="col-12 col-sm-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-filter-status">Employee status</label><select id="wfh-filter-status" className="form-select form-select-sm" value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}><option value="all">All statuses</option>{statusOptions.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></div>
            <div className="col-12 col-sm-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-filter-department">Employee department</label><select id="wfh-filter-department" className="form-select form-select-sm" value={departmentFilter} onChange={(event) => setDepartmentFilter(event.target.value)}><option value="all">All departments</option>{departments.map((value) => <option key={value} value={value}>{value}</option>)}</select></div>
            
            <div className="col-12 col-sm-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-employee-filter">Employee name / ID</label><select id="wfh-employee-filter" className="form-select form-select-sm" value={employeeFilter} onChange={(event) => setEmployeeFilter(event.target.value)}><option value="all">All employees</option>{employeeOptions.map((item) => <option key={item.user_id} value={String(item.user_id)}>{item.employee_name || "Employee"}{item.employee_id ? ` · ${item.employee_id}` : ""}</option>)}</select></div>
            <div className="col-12 col-sm-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-employee-search">Search employee name / ID</label><input id="wfh-employee-search" type="search" className="form-control form-control-sm" value={employeeSearch} onChange={(event) => setEmployeeSearch(event.target.value)} placeholder="Enter employee name or ID" autoComplete="off" /></div>
          </div>
          <div className="d-flex justify-content-between align-items-center mt-2"><span className="small text-muted">Showing {filteredEmployees.length} of {employees.length} employees · Page {employeePage} of {totalEmployeePages}</span><button type="button" className="btn btn-sm btn-link text-decoration-none p-0" onClick={() => {
              const todayDate = organizationDate(organizationTimezone);
              if (selectedDate !== todayDate) {
                setSelectedDate(todayDate);
                setEmployees([]);
                setLoading(true);
              }
              setStatusFilter("all");
              setDepartmentFilter("all");
              setEmployeeFilter("all");
              setEmployeeSearch("");
              setSelectedMapEmployeeId(null);
              setSessionDetailsEmployee(null);
              setSelectedEmployeeIds([]);
            }}>Clear All Filters</button></div>
        </div>
        {loading && !employees.length ? <div className="card p-4 text-center text-muted"><span className="spinner-border spinner-border-sm me-2" />Loading employee tracking details…</div> : !employees.length ? <div className="card p-4 text-center text-muted">No WFH attendance records are available for your reporting scope today.</div> : !filteredEmployees.length ? <div className="card p-4 text-center text-muted">No employees match the selected filters.</div> :
          <><div className="wfh-live-employee-scroll"><div className="row g-3">{pagedEmployees.map((employee) => {
            const status = statusInfoFor(employee);
            const sessions = Array.isArray(employee.sessions) ? employee.sessions : [];
            return <div className="col-12 col-md-6 col-xxl-4" key={employee.user_id}>
              <article className="wfh-live-employee-card card h-100 shadow-sm">
                <div className="card-body">
                  <div className="d-flex justify-content-between align-items-start gap-2 mb-3">
                    <div className="min-w-0"><h4 className="h6 mb-1 text-truncate">{employee.employee_name || "Employee"}</h4><div className="small text-muted">{employee.employee_id || "Employee ID unavailable"}{employee.department ? ` · ${employee.department}` : ""}</div></div>
                    <div className="d-flex flex-column align-items-end gap-2 flex-shrink-0">
                      <span className={`badge text-bg-${status.cls}`}><i className={`bi ${status.icon} me-1`} />{status.label}</span>
                      <button type="button"
                        className={`btn btn-sm ${selectedEmployeeIds.includes(String(employee.user_id)) ? "btn-primary" : "btn-outline-primary"}`}
                        onClick={() => toggleEmployeeTracking(employee.user_id)}
                        aria-pressed={selectedEmployeeIds.includes(String(employee.user_id))}
                        title={selectedEmployeeIds.includes(String(employee.user_id)) ? "Remove employee from map selection" : "Track this employee on the map"}>
                        <i className="bi bi-geo-alt-fill me-1" />{selectedEmployeeIds.includes(String(employee.user_id)) ? "Tracking" : "Track"}
                      </button>
                    </div>
                  </div>
                  <div className="wfh-live-detail-grid">
                    <div><span>Attendance date</span><strong>{employee.attendance_date || "—"}</strong></div>
                    <div><span>Working sessions</span><strong>{sessions.length}</strong></div>
                    <div><span>Working mode</span><strong>{employee.working_mode || "WFH"}</strong></div>
                    <div><span>Last GPS update</span><strong>{ist(employee.last_update_at)}</strong></div>
                  </div>
                  <p className={`small mt-2 mb-0 ${employee.tracking_status === "outside" ? "text-danger" : employee.tracking_status === "within_radius" ? "text-success" : "text-muted"}`}>
                    {trackingMessage(employee)}
                  </p>
                  <p className="small text-primary mt-1 mb-0"><i className="bi bi-phone me-1" />GPS device: {employee.last_gps_device === "android_app" ? "HRMS Android mobile app" : employee.last_gps_device === "web_browser" ? "Web browser" : "Not reported"}</p>
                  <PhoneHealth employee={employee} />
                  {employee.compliance && <div className="mt-2">
                    <div className="small text-muted mb-1">Location compliance today <span className="fst-italic">(information only)</span></div>
                    <ComplianceBar score={employee.compliance} compact />
                  </div>}
                  <div className="border-top mt-3 pt-3">
                    <button type="button" className="btn btn-sm btn-outline-primary"
                      onClick={() => setSessionDetailsEmployee(employee)}
                      aria-label={`View daily session intervals for ${employee.employee_name || "employee"}`}>
                      <i className="bi bi-clock-history me-1" aria-hidden="true" />View daily session details
                    </button>
                  </div>
                  {employee.tracking_status === "stopped" ? <div className="alert alert-secondary small py-2 mt-2 mb-0"><i className="bi bi-stop-circle me-1" />{employee.tracking_stop_reason === "break" ? "Tracking stopped for Break" : employee.tracking_stop_reason === "checkout" ? "Tracking stopped after final Check-Out" : employee.tracking_stop_reason === "logout" ? "Tracking stopped after logout" : "Tracking stopped"}{employee.tracking_stopped_at ? ` at ${ist(employee.tracking_stopped_at)}` : employee.final_check_out?.time ? ` at ${ist(employee.final_check_out.time)}` : ""}. Historical session details remain available; no live location is shown.</div> : employee.latitude == null || employee.longitude == null ? <div className="alert alert-light border small py-2 mt-2 mb-0">No verified GPS coordinate is available yet. The map does not estimate this employee's location.</div> : <div className="small text-muted mt-2"><i className="bi bi-crosshair me-1" />Verified GPS coordinate received · {employee.distance_m != null ? ` ${Math.round(Number(employee.distance_m))} m from approved location` : "distance unavailable"}</div>}
                </div>
              </article>
            </div>;
          })}</div></div>
          {totalEmployeePages > 1 && <nav className="d-flex justify-content-center align-items-center gap-2 mt-3" aria-label="WFH employee pages">
            <button type="button" className="btn btn-sm btn-outline-secondary" disabled={employeePage <= 1} onClick={() => setEmployeePage((page) => Math.max(1, page - 1))}>Previous</button>
            <span className="small text-muted">Page {employeePage} of {totalEmployeePages}</span>
            <button type="button" className="btn btn-sm btn-outline-secondary" disabled={employeePage >= totalEmployeePages} onClick={() => setEmployeePage((page) => Math.min(totalEmployeePages, page + 1))}>Next</button>
          </nav>}</>}
      </section>
      </>}
      {sessionDetailsEmployee && (
        <WfhSessionDetailsModal
          employeeName={sessionDetailsEmployee.employee_name}
          employeeId={sessionDetailsEmployee.user_id}
          attendanceDate={selectedDate}
          organizationTimezone={organizationTimezone}
          sessions={sessionDetailsEmployee.sessions || []}
          onClose={() => setSessionDetailsEmployee(null)}
        />
      )}
    </main>
  );
}

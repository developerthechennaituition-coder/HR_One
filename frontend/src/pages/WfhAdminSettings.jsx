import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { roleLabel, ROLE_OPTIONS } from "../services/roleLabels";
import Pagination from "../components/Pagination";
import { formatIST } from "../services/attendanceHistoryFormat";
import WfhFaceAttemptsReport from "../components/WfhFaceAttemptsReport";
import WfhLeafletMap from "../components/WfhLeafletMap.jsx";
import WfhFaceDeviceApprovals, { FaceDeviceStatus, SIMILARITY } from "../components/WfhFaceDeviceApprovals";

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || HRONE_API_BASE).replace(/\/+$/, "");
const WFH_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const todayIso = () => {
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 10);
};
const allocationPeriods = {
  day: ["week", "month", "year"],
  week: ["month", "year"],
  month: ["year"],
  year: [],
};
const permittedYears = (from, to) => {
  const start = Number(String(from || "").slice(0, 4));
  const end = Number(String(to || "").slice(0, 4));
  if (!Number.isInteger(start) || !Number.isInteger(end) || end < start || end - start > 50) return [];
  return Array.from({ length: end - start + 1 }, (_, index) => start + index);
};
const permittedDurationYears = (from, to) => {
  if (!from || !to) return 0;
  const start = new Date(`${from}T00:00:00`);
  const end = new Date(`${to}T00:00:00`);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || end < start) return 0;
  return Math.max(1, Math.ceil((end - start) / (365 * 24 * 60 * 60 * 1000)));
};

function WfhAdminSettings({ session }) {
  const token = session?.token;
  const [employees, setEmployees] = useState([]);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [savingId, setSavingId] = useState("");
  const [busyAction, setBusyAction] = useState("");
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [faceDetails, setFaceDetails] = useState(null);
  // Registered WFH location shown on a map so HR can check it is plausible.
  const [locationPreview, setLocationPreview] = useState(null);
  const [faceDetailsLoading, setFaceDetailsLoading] = useState(false);
  const [faceDetailsError, setFaceDetailsError] = useState("");
  const [organizationGpsTrack, setOrganizationGpsTrack] = useState(false);
  const [organizationGpsLoading, setOrganizationGpsLoading] = useState(false);
  const [livenessMode, setLivenessMode] = useState("head_turn");
  const [livenessSaving, setLivenessSaving] = useState(false);

  // Filters (same fields and behaviour as the Daily Attendance page).
  const [searchTerm, setSearchTerm] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [departmentFilter, setDepartmentFilter] = useState("all");
  const [roleFilter, setRoleFilter] = useState("all");
  const [selectedEmployeeFilter, setSelectedEmployeeFilter] = useState("all");
  const [wfhFilter, setWfhFilter] = useState("all");
  const [gpsTrackFilter, setGpsTrackFilter] = useState("all");
  const [departmentOptions, setDepartmentOptions] = useState([]);
  const [departmentEmployeeIds, setDepartmentEmployeeIds] = useState(null);
  const [departmentLoading, setDepartmentLoading] = useState(false);
  const [departmentError, setDepartmentError] = useState("");
  const departmentRequest = useRef(0);

  // Manage Permission popup: edits a draft copy so Cancel discards changes.
  const [permissionUserId, setPermissionUserId] = useState("");
  const [permissionDraft, setPermissionDraft] = useState(null);
  const [permissionOriginal, setPermissionOriginal] = useState(null);
  const [permissionError, setPermissionError] = useState("");
  const [permissionTimesEditable, setPermissionTimesEditable] = useState(false);

  const headers = useCallback(() => {
    if (!token) throw new Error("Login session not found. Please login again.");
    return { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  }, [token]);

  const loadEmployees = useCallback(async () => {
    try {
      const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/admin/employees`, { headers: headers() });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data?.detail || "Unable to load WFH settings.");
      setEmployees(Array.isArray(data) ? data : []);
      setError("");
    } catch (e) {
      setError(e.message || "Unable to load WFH settings.");
    } finally {
      setLoading(false);
    }
  }, [headers]);

  useEffect(() => { loadEmployees(); }, [loadEmployees]);

  useEffect(() => {
    let active = true;
    fetch(`${API_BASE_URL}/api/attendance/wfh/tracking/settings`, { headers: headers() })
      .then(async (response) => { const data = await response.json().catch(() => ({})); if (!response.ok) throw new Error(data?.detail || "Unable to load GPS Tracking settings."); return data; })
      .then((data) => { if (active) setOrganizationGpsTrack(data.gps_track_enabled === true); })
      .catch((err) => { if (active) setError(err.message || "Unable to load GPS Tracking settings."); });
    return () => { active = false; };
  }, [headers]);

  useEffect(() => {
    let active = true;
    fetch(`${API_BASE_URL}/api/attendance/wfh/liveness/settings`, { headers: headers() })
      .then(async (response) => { const data = await response.json().catch(() => ({})); if (!response.ok) throw new Error(data?.detail || "Unable to load the liveness setting."); return data; })
      .then((data) => { if (active) setLivenessMode(data.liveness_mode === "blink" ? "blink" : "head_turn"); })
      .catch((err) => { if (active) setError(err.message || "Unable to load the liveness setting."); });
    return () => { active = false; };
  }, [headers]);

  const saveLivenessMode = async (mode) => {
    setLivenessSaving(true); setError(""); setSuccess("");
    try {
      const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/liveness/settings`, { method: "PUT", headers: headers(), body: JSON.stringify({ liveness_mode: mode }) });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "Unable to update the liveness check.");
      setLivenessMode(data.liveness_mode);
      setSuccess(`WFH check-in/out now asks employees to ${data.liveness_mode === "blink" ? "blink once" : "turn their head"}.`);
    } catch (err) { setError(err.message || "Unable to update the liveness check."); }
    finally { setLivenessSaving(false); }
  };

  const saveOrganizationGpsTrack = async (enabled) => {
    setOrganizationGpsLoading(true); setError(""); setSuccess("");
    try {
      const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/tracking/settings`, { method: "PUT", headers: headers(), body: JSON.stringify({ gps_track_enabled: enabled }) });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data?.detail || "Unable to update organization GPS Tracking.");
      setOrganizationGpsTrack(data.gps_track_enabled === true);
      setSuccess(`Organization GPS Tracking ${enabled ? "enabled" : "disabled"}.`);
    } catch (err) { setError(err.message || "Unable to update GPS Tracking."); }
    finally { setOrganizationGpsLoading(false); }
  };

  // Feedback is intentionally transient so a later message can use the same area.
  useEffect(() => {
    if (!success && !error) return undefined;
    const timer = window.setTimeout(() => { setSuccess(""); setError(""); }, 10000);
    return () => window.clearTimeout(timer);
  }, [success, error]);

  useEffect(() => {
    (async () => {
      try {
        const response = await fetch(`${API_BASE_URL}/api/attendance/departments`, { headers: headers() });
        const data = await response.json().catch(() => ([]));
        if (response.ok) setDepartmentOptions(Array.isArray(data) ? data : []);
      } catch { /* department filter simply stays empty */ }
    })();
  }, [headers]);

  const departments = useMemo(() => {
    const byId = new Map();
    departmentOptions.forEach((item) => {
      const id = String(item.id || item._id || "").trim();
      const name = String(item.department_name || item.name || "").trim();
      if (id && name && !byId.has(id)) byId.set(id, name);
    });
    return [...byId].map(([id, name]) => ({ id, name })).sort((x, y) => x.name.localeCompare(y.name));
  }, [departmentOptions]);

  // Employees of the selected department, resolved by the server.
  useEffect(() => {
    const requestId = ++departmentRequest.current;
    setSelectedEmployeeFilter("all");
    setDepartmentError("");
    if (departmentFilter === "all") {
      setDepartmentEmployeeIds(null);
      setDepartmentLoading(false);
      return undefined;
    }
    const controller = new AbortController();
    setDepartmentEmployeeIds(null);
    setDepartmentLoading(true);
    (async () => {
      try {
        const response = await fetch(
          `${API_BASE_URL}/api/attendance/department-employees?department_id=${encodeURIComponent(departmentFilter)}`,
          { headers: headers(), signal: controller.signal },
        );
        const data = await response.json().catch(() => ([]));
        if (!response.ok) throw new Error(data?.detail || "Unable to load department employees.");
        if (requestId !== departmentRequest.current) return;
        setDepartmentEmployeeIds(new Set((Array.isArray(data) ? data : []).map((item) => String(item.id))));
      } catch (requestError) {
        if (requestError.name === "AbortError" || requestId !== departmentRequest.current) return;
        setDepartmentEmployeeIds(new Set());
        setDepartmentError(requestError.message || "Unable to load department employees.");
      } finally {
        if (requestId === departmentRequest.current) setDepartmentLoading(false);
      }
    })();
    return () => controller.abort();
  }, [departmentFilter, headers]);

  const filteredEmployees = useMemo(() => {
    const query = searchTerm.trim().toLowerCase();
    return employees.filter((employee) => {
      const matchesSearch = !query
        || employee.name?.toLowerCase().includes(query)
        || employee.work_email?.toLowerCase().includes(query)
        || employee.employee_id?.toLowerCase().includes(query);
      const matchesStatus = statusFilter === "all" || (statusFilter === "active" ? employee.is_active : !employee.is_active);
      const matchesDepartment = departmentFilter === "all"
        || Boolean(departmentEmployeeIds && departmentEmployeeIds.has(String(employee.user_id)));
      const matchesRole = roleFilter === "all" || roleLabel(employee.role) === roleFilter;
      const matchesEmployee = selectedEmployeeFilter === "all" || String(employee.user_id) === String(selectedEmployeeFilter);
      const matchesWfh = wfhFilter === "all" || (wfhFilter === "enabled" ? Boolean(employee.is_wfh_enabled) : !employee.is_wfh_enabled);
      const matchesGps = gpsTrackFilter === "all" || (gpsTrackFilter === "enabled" ? Boolean(employee.gps_track_enabled) : !employee.gps_track_enabled);
      return matchesSearch && matchesStatus && matchesDepartment && matchesRole && matchesEmployee && matchesWfh && matchesGps;
    });
  }, [employees, searchTerm, statusFilter, departmentFilter, departmentEmployeeIds, roleFilter, selectedEmployeeFilter, wfhFilter, gpsTrackFilter]);

  // Restore every filter (including WFH Enabled) to its default and show the full list again.
  const filtersActive = searchTerm !== "" || statusFilter !== "all" || departmentFilter !== "all"
    || roleFilter !== "all" || selectedEmployeeFilter !== "all" || wfhFilter !== "all" || gpsTrackFilter !== "all";
  const resetFilters = () => {
    setSearchTerm("");
    setStatusFilter("all");
    setDepartmentFilter("all");
    setRoleFilter("all");
    setSelectedEmployeeFilter("all");
    setWfhFilter("all");
    setGpsTrackFilter("all");
    setDepartmentEmployeeIds(null);
    setDepartmentError("");
    setPage(1);
  };

  const pageSize = 10;
  const pageEmployees = filteredEmployees.slice((page - 1) * pageSize, page * pageSize);
  useEffect(() => { setPage(1); }, [filteredEmployees.length, searchTerm, statusFilter, departmentFilter, roleFilter, selectedEmployeeFilter, wfhFilter, gpsTrackFilter]);

  const permissionEmployee = employees.find((row) => row.user_id === permissionUserId) || null;
  const openPermission = (employee) => {
    setPermissionUserId(employee.user_id);
    setPermissionTimesEditable(false);
    const initialDraft = {
      gps_track_enabled: Boolean(employee.gps_track_enabled),
      wfh_permitted_from: employee.wfh_permitted_from || "",
      wfh_permitted_to: employee.wfh_permitted_to || "",
      wfh_permitted_start_time: employee.wfh_permitted_start_time || employee.schedule_start_time || "",
      wfh_permitted_end_time: employee.wfh_permitted_end_time || employee.schedule_end_time || "",
      wfh_permitted_weekdays: [...(employee.wfh_permitted_weekdays || WFH_WEEKDAYS)],
      wfh_allocation_mode: employee.working_category === "Hybrid" ? (employee.wfh_allocation_mode || "count") : "count",
      wfh_allocation_count: employee.wfh_allocation_count || 1,
      wfh_allocation_unit: employee.wfh_allocation_unit || "day",
      wfh_allocation_period: employee.wfh_allocation_period || "week",
      wfh_allocation_weeks: [...(employee.wfh_allocation_weeks || [1, 2, 3, 4, 5])],
      wfh_allocation_months: [...(employee.wfh_allocation_months || Array.from({ length: 12 }, (_, index) => index + 1))],
      wfh_allocation_years: [...(employee.wfh_allocation_years?.length ? employee.wfh_allocation_years : permittedYears(employee.wfh_permitted_from, employee.wfh_permitted_to))],
    };
    setPermissionDraft(initialDraft);
    setPermissionOriginal(initialDraft);
    setPermissionError("");
  };
  const closePermission = () => { setPermissionUserId(""); setPermissionDraft(null); setPermissionOriginal(null); setPermissionError(""); setPermissionTimesEditable(false); };

  const normalizePermissionDraft = (draft) => draft ? ({
    ...draft,
    gps_track_enabled: Boolean(draft.gps_track_enabled),
    wfh_allocation_count: Number(draft.wfh_allocation_count || 1),
    wfh_allocation_weeks: [...(draft.wfh_allocation_weeks || [])].map(Number).sort((a, b) => a - b),
    wfh_allocation_months: [...(draft.wfh_allocation_months || [])].map(Number).sort((a, b) => a - b),
    wfh_allocation_years: [...(draft.wfh_allocation_years || [])].map(Number).sort((a, b) => a - b),
    wfh_permitted_weekdays: [...(draft.wfh_permitted_weekdays || [])].sort(),
  }) : null;
  const permissionHasChanges = Boolean(permissionDraft && permissionOriginal &&
    JSON.stringify(normalizePermissionDraft(permissionDraft)) !== JSON.stringify(normalizePermissionDraft(permissionOriginal)));
  const updateDraft = (field, value) => { setPermissionDraft((draft) => ({ ...draft, [field]: value })); setPermissionError(""); };
  const updateAllocationUnit = (value) => {
    const periods = allocationPeriods[value] || [];
    setPermissionDraft((draft) => ({
      ...draft,
      wfh_allocation_unit: value,
      wfh_allocation_period: periods[0] || null,
    }));
    setPermissionError("");
  };
  const updatePermitRange = (field, value) => {
    setPermissionDraft((draft) => {
      const next = { ...draft, [field]: value };
      const years = permittedYears(next.wfh_permitted_from, next.wfh_permitted_to);
      next.wfh_allocation_years = (next.wfh_allocation_years || []).filter((year) => years.includes(Number(year)));
      if (!next.wfh_allocation_years.length) next.wfh_allocation_years = years;
      return next;
    });
    setPermissionError("");
  };

  const updateEmployee = (userId, field, value) => {
    setEmployees((rows) => rows.map((row) => row.user_id === userId ? { ...row, [field]: value } : row));
    setError("");
    setSuccess("");
  };

  const saveEmployee = async (employee, { inPopup = false } = {}) => {
    setSavingId(employee.user_id); setError(""); setSuccess(""); setPermissionError("");
    let saved = false;
    try {
      if (employee.is_wfh_enabled && (!employee.wfh_permitted_from || !employee.wfh_permitted_to)) {
        throw new Error("Choose both WFH permitted from and until dates before enabling WFH.");
      }
      if (employee.is_wfh_enabled && (!employee.wfh_permitted_start_time || !employee.wfh_permitted_end_time)) {
        throw new Error("WFH start time and end time are mandatory.");
      }
      if (employee.wfh_permitted_from && employee.wfh_permitted_from < todayIso()) throw new Error("WFH start date must be today or a future date.");
      if (employee.wfh_permitted_to && employee.wfh_permitted_to < todayIso()) throw new Error("WFH end date must be today or a future date.");
      if (employee.wfh_permitted_from && employee.wfh_permitted_to && employee.wfh_permitted_to < employee.wfh_permitted_from) throw new Error("WFH end date must be on or after the start date.");
      if (employee.wfh_permitted_start_time && employee.wfh_permitted_end_time && employee.wfh_permitted_end_time <= employee.wfh_permitted_start_time) throw new Error("WFH end time must be later than start time.");
      if (employee.is_wfh_enabled && !(employee.wfh_permitted_weekdays || WFH_WEEKDAYS).length) throw new Error("Select at least one permitted WFH weekday.");
      if (employee.working_category === "Work From Office") throw new Error("WFH permission cannot be allocated to a Work From Office employee.");
      const unit = employee.wfh_allocation_unit || "day";
      if (employee.working_category === "Hybrid" && (employee.wfh_allocation_mode || "count") === "count") {
        const periods = allocationPeriods[unit] || [];
        if (unit !== "year" && !periods.includes(employee.wfh_allocation_period)) throw new Error("Choose a valid allocation period for the selected unit.");
        if (unit === "year") {
          const durationYears = permittedDurationYears(employee.wfh_permitted_from, employee.wfh_permitted_to);
          if (Number(employee.wfh_allocation_count || 1) > durationYears) throw new Error(`Year count cannot exceed the permitted duration (${durationYears} year(s)).`);
          if ((employee.wfh_allocation_years || []).length > Number(employee.wfh_allocation_count || 1)) throw new Error("The number of selected permitted years cannot exceed the Year count.");
        }
        if (unit === "day" && employee.wfh_allocation_period === "week" && Number(employee.wfh_allocation_count || 1) > (employee.wfh_permitted_weekdays || WFH_WEEKDAYS).length) {
          throw new Error("Daily WFH count cannot exceed the number of permitted weekdays.");
        }
        if (unit === "day" && employee.wfh_allocation_period === "month" && Number(employee.wfh_allocation_count || 1) > 31) throw new Error("Daily WFH count per month cannot exceed 31 days.");
        if (unit === "day" && employee.wfh_allocation_period === "year" && Number(employee.wfh_allocation_count || 1) > 366) throw new Error("Daily WFH count per year cannot exceed 366 days.");
        if (unit === "week" && employee.wfh_allocation_period === "month" && Number(employee.wfh_allocation_count || 1) > (employee.wfh_allocation_weeks || []).length) throw new Error("Week count per month cannot exceed the selected permitted week numbers.");
        if (unit === "week" && employee.wfh_allocation_period === "year" && Number(employee.wfh_allocation_count || 1) > 53) throw new Error("Week count per year cannot exceed 53 weeks.");
        if (unit === "month" && employee.wfh_allocation_period === "year" && Number(employee.wfh_allocation_count || 1) > (employee.wfh_allocation_months || []).length) throw new Error("Month count per year cannot exceed the selected permitted months.");
        if ((employee.wfh_allocation_period === "week" || unit === "week") && !(employee.wfh_allocation_weeks || []).length) throw new Error("Select at least one week number.");
        if ((employee.wfh_allocation_period === "month" || unit === "month") && !(employee.wfh_allocation_months || []).length) throw new Error("Select at least one month.");
        if ((employee.wfh_allocation_period === "year" || unit === "year") && !(employee.wfh_allocation_years || []).length) throw new Error("Select at least one permitted year.");
      }

      const payload = {
        is_wfh_enabled: Boolean(employee.is_wfh_enabled),
        gps_track_enabled: Boolean(employee.gps_track_enabled),
        allowed_radius: Number(employee.allowed_radius || 100),
        wfh_permitted_from: employee.wfh_permitted_from || null,
        wfh_permitted_to: employee.wfh_permitted_to || null,
        wfh_permitted_start_time: employee.wfh_permitted_start_time || null,
        wfh_permitted_end_time: employee.wfh_permitted_end_time || null,
        wfh_permitted_weekdays: employee.wfh_permitted_weekdays || WFH_WEEKDAYS,
        wfh_allocation_mode: employee.wfh_allocation_mode || "count",
        wfh_allocation_count: Number(employee.wfh_allocation_count || 1),
        wfh_allocation_unit: employee.wfh_allocation_unit || "day",
        wfh_allocation_period: employee.wfh_allocation_unit === "year" ? null : employee.wfh_allocation_period,
        wfh_allocation_weeks: employee.wfh_allocation_weeks || [1, 2, 3, 4, 5],
        wfh_allocation_months: employee.wfh_allocation_months || Array.from({ length: 12 }, (_, index) => index + 1),
        wfh_allocation_years: employee.wfh_allocation_years || permittedYears(employee.wfh_permitted_from, employee.wfh_permitted_to),
      };
      const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/admin/employees/${employee.user_id}`, {
        method: "PUT", headers: headers(), body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail = data?.detail;
        const validationMessage = Array.isArray(detail)
          ? detail.map((item) => {
              const field = Array.isArray(item?.loc) ? item.loc.filter((part) => part !== "body").join(" → ") : "";
              const message = item?.msg || item?.message || "Invalid value";
              return field ? `${field}: ${message}` : message;
            }).join("; ")
          : typeof detail === "string"
            ? detail
            : detail && typeof detail === "object"
              ? (detail.message || detail.msg || JSON.stringify(detail))
              : `Unable to save WFH settings (HTTP ${response.status}).`;
        throw new Error(validationMessage || `Unable to save WFH settings (HTTP ${response.status}).`);
      }
      setEmployees((rows) => rows.map((row) => row.user_id === employee.user_id ? { ...row, ...data } : row));
      setSuccess(`WFH settings saved for ${employee.name || employee.employee_id || "account"}.`);
      saved = true;
    } catch (e) {
      if (inPopup) setPermissionError(e.message || "Unable to save WFH settings.");
      else setError(e.message || "Unable to save WFH settings.");
    } finally { setSavingId(""); }
    return saved;
  };

  const savePermission = async () => {
    if (!permissionEmployee || !permissionDraft) return;
    const saved = await saveEmployee({ ...permissionEmployee, ...permissionDraft }, { inPopup: true });
    if (saved) closePermission();
  };

  const resetLocation = async (employee) => {
    if (!window.confirm(`Reset the registered WFH location for ${employee.name}? They must register a new location from their WFH Attendance page.`)) return;
    setBusyAction(`${employee.user_id}:location`); setError(""); setSuccess("");
    try {
      const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/admin/employees/${employee.user_id}/location`, { method: "DELETE", headers: headers() });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data?.detail || "Unable to reset location.");
      setEmployees((rows) => rows.map((row) => row.user_id === employee.user_id ? {
        ...row, home_latitude: null, home_longitude: null, home_location_accuracy_meters: null,
        home_location_timestamp: null, home_location_updated_at: null,
        location_registration_required: true,
      } : row));
      setSuccess(`Location reset for ${employee.name}. They can register a new location on their WFH Attendance page.`);
    } catch (e) { setError(e.message || "Unable to reset location."); }
    finally { setBusyAction(""); }
  };

  const resetFace = async (employee) => {
    if (!window.confirm(`Reset the registered face template for ${employee.name}? They will need to register their face again.`)) return;
    setBusyAction(`${employee.user_id}:face`); setError(""); setSuccess("");
    try {
      const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/admin/employees/${employee.user_id}/face`, { method: "DELETE", headers: headers() });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data?.detail || "Unable to reset face registration.");
      setEmployees((rows) => rows.map((row) => row.user_id === employee.user_id ? { ...row, face_registered: false } : row));
      setSuccess(`Face registration reset for ${employee.name}.`);
    } catch (e) { setError(e.message || "Unable to reset face registration."); }
    finally { setBusyAction(""); }
  };

  const showLocation = (employee) => {
    if (employee.home_latitude == null || employee.home_longitude == null) {
      window.alert("Location is not registered yet. The employee must register it from their WFH Attendance page.");
      return;
    }
    setLocationPreview(employee);
  };

  const showFace = async (employee) => {
    setFaceDetails({
      employee: {
        name: employee.name,
        employee_id: employee.employee_id,
        role: employee.role,
      },
      face_registered: Boolean(employee.face_registered),
      registered_at: null,
      photograph_available: false,
      photograph_data_url: null,
    });
    setFaceDetailsError("");
    setFaceDetailsLoading(true);
    try {
      const response = await fetch(
        `${API_BASE_URL}/api/attendance/wfh/admin/employees/${employee.user_id}/face`,
        { headers: headers() }
      );
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data?.detail || "Unable to load face registration details.");
      setFaceDetails(data);
    } catch (e) {
      setFaceDetailsError(e.message || "Unable to load face registration details.");
    } finally {
      setFaceDetailsLoading(false);
    }
  };

  return (
    <>
    <section className="card border-0 shadow-sm mb-4">
      <div className="card-body">
        <div className="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-3">
          <div>
            <h3 className="h5 mb-1">WFH Settings & Permission Duration</h3>
            <p className="text-muted small mb-0">Manage WFH access, permitted dates, GPS tracking eligibility, allocation limits, and daily schedule.</p>
          </div>
          <button className="btn btn-outline-secondary btn-sm" type="button" onClick={() => { setLoading(true); loadEmployees(); }} disabled={loading}>Refresh</button>
        </div>
        <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 border rounded-3 p-3 mb-3">
          <div><div className="fw-semibold">Organization GPS Track</div><div className="small text-muted">Master switch. Employee GPS tracking works only when this and the employee switch are enabled.</div></div>
          <div className="form-check form-switch mb-0"><input className="form-check-input" type="checkbox" role="switch" id="wfh-org-gps-track" checked={organizationGpsTrack} disabled={organizationGpsLoading} onChange={(event) => saveOrganizationGpsTrack(event.target.checked)} /><label className="form-check-label" htmlFor="wfh-org-gps-track">{organizationGpsTrack ? "Enabled" : "Disabled"}</label></div>
        </div>
        <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 border rounded-3 p-3 mb-3">
          <div style={{ maxWidth: 640 }}>
            <div className="fw-semibold">Liveness check for check-in/out</div>
            <div className="small text-muted">
              What employees do on camera to show they are present. <strong>Blink</strong> is quicker and easier; <strong>Head turn</strong> is the stricter check.
              Either way the face must match the registered face. In Blink mode, an employee with a location tamper alert today (mock location, location off, permission revoked) is asked for a head turn instead. Face registration always uses head turns.
            </div>
          </div>
          <select className="form-select form-select-sm w-auto" aria-label="Liveness check for check-in/out" value={livenessMode} disabled={livenessSaving}
            onChange={(event) => saveLivenessMode(event.target.value)}>
            <option value="head_turn">Head turn (default)</option>
            <option value="blink">Blink</option>
          </select>
        </div>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        {success && <div className="alert alert-success py-2" role="status">{success}</div>}
        <div className="row g-3 mb-3 align-items-end" aria-label="WFH employee filters">
          <div className="col-6 col-md-4 col-xl-2">
            <label className="form-label">Department</label>
            <select className="form-select" value={departmentFilter} onChange={(e) => { setDepartmentFilter(e.target.value); setSelectedEmployeeFilter("all"); }}>
              <option value="all">All departments</option>
              {departments.map((department) => <option key={department.id} value={department.id}>{department.name}</option>)}
            </select>
            {departmentLoading && <div className="small text-muted mt-1">Loading employees…</div>}
            {departmentError && <div className="small text-danger mt-1">{departmentError}</div>}
          </div>
          <div className="col-6 col-md-4 col-xl-2">
            <label className="form-label">Role</label>
            <select className="form-select" value={roleFilter} onChange={(e) => setRoleFilter(e.target.value)}>
              <option value="all">All Roles</option>
              {ROLE_OPTIONS.map((role) => <option key={role} value={role}>{role}</option>)}
            </select>
          </div>
          <div className="col-12 col-md-6 col-xl-3">
            <label className="form-label">Search Employee</label>
            <input type="text" className="form-control" placeholder="Name, email or employee ID" value={searchTerm} onChange={(e) => setSearchTerm(e.target.value)} />
          </div>
          <div className="col-6 col-md-3 col-xl-2">
            <label className="form-label">GPS Track</label>
            <select className="form-select" value={gpsTrackFilter} onChange={(event) => setGpsTrackFilter(event.target.value)}>
              <option value="all">All employees</option><option value="enabled">GPS Track enabled</option><option value="disabled">GPS Track disabled</option>
            </select>
          </div>
          <div className="col-6 col-md-4 col-xl-2">
            <label className="form-label">Employee</label>
            <select className="form-select" value={selectedEmployeeFilter} onChange={(e) => setSelectedEmployeeFilter(e.target.value)}>
              <option value="all">All employees</option>
              {employees.filter((employee) => departmentFilter === "all" || Boolean(departmentEmployeeIds && departmentEmployeeIds.has(String(employee.user_id))))
                .map((employee) => <option key={employee.user_id} value={employee.user_id}>{employee.name} ({employee.employee_id || "No ID"})</option>)}
            </select>
          </div>
          <div className="col-6 col-md-4 col-xl-2">
            <label className="form-label">User Status</label>
            <select className="form-select" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
              <option value="all">All</option>
              <option value="active">Active</option>
              <option value="inactive">Inactive</option>
            </select>
          </div>
          <div className="col-6 col-md-4 col-xl-2">
            <label className="form-label">WFH Enabled</label>
            <select className="form-select" value={wfhFilter} onChange={(e) => setWfhFilter(e.target.value)}>
              <option value="all">All</option>
              <option value="enabled">Enable</option>
              <option value="disabled">Disable</option>
            </select>
          </div>
          <div className="col-6 col-md-4 col-xl-2">
            <button type="button" className="btn btn-outline-secondary w-100" onClick={resetFilters} disabled={!filtersActive} title="Clear all filters and show every employee">Reset</button>
          </div>
        </div>
        {loading ? <div className="text-muted py-3">Loading WFH settings...</div> : employees.length === 0 ? <div className="text-muted py-3">No eligible accounts found.</div> : filteredEmployees.length === 0 ? <div className="text-muted py-3">No employees match the selected filters.</div> : (
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0">
              <thead><tr><th>Employee / Role</th><th>Working Category</th><th>WFH Enabled</th><th>Manage Permission</th><th>Face</th><th>Location</th><th>Actions</th></tr></thead>
              <tbody>{pageEmployees.map((employee) => {
                const locationRegistered = employee.home_latitude != null && employee.home_longitude != null;
                const busy = busyAction.startsWith(`${employee.user_id}:`);
                const hasPermission = Boolean(employee.wfh_permitted_from && employee.wfh_permitted_to);
                return <tr key={employee.user_id}>
                  <td><div className="fw-semibold">{employee.name || "Unnamed account"}</div><small className="text-muted d-block">{employee.employee_id || "No employee ID"} · {roleLabel(employee.role) || "Employee"}{!employee.is_active && " · Inactive"}</small></td>
                  <td><span className={`badge ${employee.working_category === "Hybrid" ? "text-bg-info" : "text-bg-light"}`}>{employee.working_category || "Work From Home"}</span></td>
                  <td><div className="form-check form-switch"><input className="form-check-input" type="checkbox" role="switch" id={`wfh-enabled-${employee.user_id}`} checked={Boolean(employee.is_wfh_enabled)} onChange={(event) => updateEmployee(employee.user_id, "is_wfh_enabled", event.target.checked)} aria-label={`Enable WFH for ${employee.name}`} /></div></td>
                  <td>
                    <button type="button" className="btn btn-outline-primary btn-sm" disabled={!employee.is_wfh_enabled} onClick={() => openPermission(employee)}
                      title={employee.is_wfh_enabled ? "Manage permit dates, times and permitted days" : "Enable WFH to manage permission"}>
                      <i className="bi bi-calendar2-check me-1" aria-hidden="true" />Manage Permission
                    </button>
                    {employee.is_wfh_enabled && hasPermission && <small className="d-block text-muted mt-1">{employee.wfh_permitted_from} → {employee.wfh_permitted_to}</small>}
                  </td>
                  <td><button type="button" className={`btn btn-sm ${employee.face_registered ? "btn-outline-success" : "btn-outline-secondary"}`} onClick={() => showFace(employee)}>{employee.face_registered ? "Face Registered" : "Not Registered"}</button></td>
                  <td><button type="button" className={`btn btn-sm ${locationRegistered ? "btn-outline-success" : "btn-outline-secondary"}`} onClick={() => showLocation(employee)}>{locationRegistered ? "Location Registered" : "Not Registered"}</button>{locationRegistered && employee.home_location_accuracy_meters != null && <small className="d-block text-muted mt-1">±{Math.round(employee.home_location_accuracy_meters)} m</small>}{locationRegistered && employee.home_location_updated_at && <small className="d-block text-muted">{formatIST(employee.home_location_updated_at)}</small>}</td>
                  <td><div className="d-flex flex-wrap gap-1"><button type="button" className="btn btn-primary btn-sm" onClick={() => saveEmployee(employee)} disabled={savingId === employee.user_id}>{savingId === employee.user_id ? "Saving..." : "Save"}</button><button type="button" className="btn btn-outline-danger btn-sm" onClick={() => resetFace(employee)} disabled={!employee.face_registered || busy}>{busyAction === `${employee.user_id}:face` ? "Resetting..." : "Reset Face"}</button><button type="button" className="btn btn-outline-warning btn-sm" onClick={() => resetLocation(employee)} disabled={!locationRegistered || busy}>{busyAction === `${employee.user_id}:location` ? "Resetting..." : "Reset Location"}</button></div></td>
                </tr>;
              })}</tbody>
            </table>
<Pagination page={page} totalItems={filteredEmployees.length} pageSize={pageSize} onPageChange={setPage} />
          </div>
        )}
      </div>
      {permissionEmployee && permissionDraft && (
        <div
          className="modal d-block"
          role="dialog"
          aria-modal="true"
          aria-labelledby="wfh-permission-title"
          style={{ background: "rgba(0, 0, 0, 0.55)", zIndex: 1060 }}
          onClick={(event) => { if (event.target === event.currentTarget) closePermission(); }}
        >
          <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable modal-lg">
            <div className="modal-content">
              <div className="modal-header">
                <div>
                  <h2 className="modal-title h5 mb-1" id="wfh-permission-title">Manage WFH Permission</h2>
                  <div className="small text-muted">
                    {permissionEmployee.name || "Employee"}{permissionEmployee.employee_id ? ` · ${permissionEmployee.employee_id}` : ""} · {roleLabel(permissionEmployee.role) || "Employee"}
                  </div>
                </div>
                <button type="button" className="btn-close" aria-label="Close" onClick={closePermission} />
              </div>
              <div className="modal-body">
                {permissionError && <div className="alert alert-danger py-2" role="alert">{permissionError}</div>}
                <div className="row g-3">
                  <div className="col-12">
                    <div className="d-flex justify-content-between align-items-center border rounded-3 p-3">
                      <div><div className="fw-semibold">GPS Track</div><div className="small text-muted">Employee-level permission. Requires the organization master switch to be enabled.</div></div>
                      <div className="form-check form-switch mb-0"><input className="form-check-input" type="checkbox" role="switch" id="wfh-employee-gps-track" checked={Boolean(permissionDraft.gps_track_enabled)} onChange={(event) => updateDraft("gps_track_enabled", event.target.checked)} /><label className="form-check-label" htmlFor="wfh-employee-gps-track">{permissionDraft.gps_track_enabled ? "Enabled" : "Disabled"}</label></div>
                    </div>
                  </div>
                  <div className="col-12 col-sm-6">
                    <label className="form-label" htmlFor="wfh-permit-from">Permit From</label>
                    <input id="wfh-permit-from" className="form-control" type="date" min={todayIso()} value={permissionDraft.wfh_permitted_from} onChange={(event) => updatePermitRange("wfh_permitted_from", event.target.value)} />
                  </div>
                  <div className="col-12 col-sm-6">
                    <label className="form-label" htmlFor="wfh-permit-until">Permit Until</label>
                    <input id="wfh-permit-until" className="form-control" type="date" min={permissionDraft.wfh_permitted_from || todayIso()} value={permissionDraft.wfh_permitted_to} onChange={(event) => updatePermitRange("wfh_permitted_to", event.target.value)} />
                  </div>
                  <div className="col-12 d-flex justify-content-end">
                    <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => setPermissionTimesEditable((value) => !value)}>
                      <i className={`bi ${permissionTimesEditable ? "bi-lock" : "bi-pencil-square"} me-1`} aria-hidden="true" />
                      {permissionTimesEditable ? "Lock Schedule Times" : "Edit Schedule Times"}
                    </button>
                  </div>
                  <div className="col-12 col-sm-6">
                    <label className="form-label" htmlFor="wfh-start-time">Required Start Time</label>
                    <input id="wfh-start-time" className="form-control" type="time" required readOnly={!permissionTimesEditable} value={permissionDraft.wfh_permitted_start_time || permissionEmployee?.schedule_start_time || ""} onChange={(event) => updateDraft("wfh_permitted_start_time", event.target.value)} />
                    {!permissionTimesEditable && <div className="form-text">Automatically populated from the employee's scheduled working time. Select Edit Schedule Times to change it.</div>}
                  </div>
                  <div className="col-12 col-sm-6">
                    <label className="form-label" htmlFor="wfh-end-time">Required End Time</label>
                    <input id="wfh-end-time" className="form-control" type="time" required readOnly={!permissionTimesEditable} value={permissionDraft.wfh_permitted_end_time || permissionEmployee?.schedule_end_time || ""} onChange={(event) => updateDraft("wfh_permitted_end_time", event.target.value)} />
                  </div>
                  {permissionEmployee.working_category === "Hybrid" ? (
                    <>
                  <div className="col-12">
                    <label className="form-label" htmlFor="wfh-allocation-mode">Which basis is WFH allocated for this employee?</label>
                    <select id="wfh-allocation-mode" className="form-select" value={permissionDraft.wfh_allocation_mode || "count"} onChange={(event) => updateDraft("wfh_allocation_mode", event.target.value)}>
                      <option value="count">Count</option>
                      {permissionEmployee.working_category === "Hybrid" && <option value="employee_preference">Employee choose preference date</option>}
                    </select>
                  </div>
                  {permissionDraft.wfh_allocation_mode !== "employee_preference" && <>
                    <div className="col-12 col-sm-4">
                      <label className="form-label" htmlFor="wfh-allocation-count">Count</label>
                      <input id="wfh-allocation-count" className="form-control" type="number" min="1" max="366" value={permissionDraft.wfh_allocation_count || 1} onChange={(event) => updateDraft("wfh_allocation_count", event.target.value)} />
                    </div>
                    <div className="col-12 col-sm-4">
                      <label className="form-label" htmlFor="wfh-allocation-unit">Allocation unit</label>
                      <select id="wfh-allocation-unit" className="form-select" value={permissionDraft.wfh_allocation_unit || "day"} onChange={(event) => updateAllocationUnit(event.target.value)}>
                        <option value="day">Days</option><option value="week">Weeks</option><option value="month">Months</option><option value="year">Year</option>
                      </select>
                    </div>
                    {allocationPeriods[permissionDraft.wfh_allocation_unit || "day"].length > 0 && <div className="col-12 col-sm-4">
                      <label className="form-label" htmlFor="wfh-allocation-period">Per period</label>
                      <select id="wfh-allocation-period" className="form-select" value={permissionDraft.wfh_allocation_period || allocationPeriods[permissionDraft.wfh_allocation_unit || "day"][0]} onChange={(event) => updateDraft("wfh_allocation_period", event.target.value)}>
                        {allocationPeriods[permissionDraft.wfh_allocation_unit || "day"].map((period) => <option key={period} value={period}>{period[0].toUpperCase() + period.slice(1)}</option>)}
                      </select>
                    </div>}
                    {(permissionDraft.wfh_allocation_period === "week" || permissionDraft.wfh_allocation_unit === "week") && <div className="col-12">
                      <div className="form-label">Permitted week numbers</div>
                      <div className="d-flex flex-wrap gap-3">{[1, 2, 3, 4, 5].map((week) => <label key={week} className="form-check mb-0"><input className="form-check-input" type="checkbox" checked={(permissionDraft.wfh_allocation_weeks || []).includes(week)} onChange={(event) => updateDraft("wfh_allocation_weeks", event.target.checked ? [...(permissionDraft.wfh_allocation_weeks || []), week] : (permissionDraft.wfh_allocation_weeks || []).filter((item) => item !== week))} /><span className="form-check-label">Week {week}</span></label>)}</div>
                    </div>}
                    {(permissionDraft.wfh_allocation_period === "month" || permissionDraft.wfh_allocation_unit === "month") && <div className="col-12">
                      <div className="form-label">Permitted months</div>
                      <div className="d-flex flex-wrap gap-3">{Array.from({ length: 12 }, (_, index) => index + 1).map((month) => <label key={month} className="form-check mb-0"><input className="form-check-input" type="checkbox" checked={(permissionDraft.wfh_allocation_months || []).includes(month)} onChange={(event) => updateDraft("wfh_allocation_months", event.target.checked ? [...(permissionDraft.wfh_allocation_months || []), month] : (permissionDraft.wfh_allocation_months || []).filter((item) => item !== month))} /><span className="form-check-label">{new Date(2020, month - 1, 1).toLocaleString("en", { month: "short" })}</span></label>)}</div>
                    </div>}
                    {(permissionDraft.wfh_allocation_period === "year" || permissionDraft.wfh_allocation_unit === "year") && <div className="col-12">
                      <div className="form-label">Permitted years</div>
                      <div className="d-flex flex-wrap gap-3">{permittedYears(permissionDraft.wfh_permitted_from, permissionDraft.wfh_permitted_to).map((year) => <label key={year} className="form-check mb-0"><input className="form-check-input" type="checkbox" checked={(permissionDraft.wfh_allocation_years || []).includes(year)} onChange={(event) => updateDraft("wfh_allocation_years", event.target.checked ? [...(permissionDraft.wfh_allocation_years || []), year] : (permissionDraft.wfh_allocation_years || []).filter((item) => item !== year))} /><span className="form-check-label">{year}</span></label>)}</div>
                    </div>}
                  </>}
                    </>
                  ) : (
                    <div className="col-12">
                      <p className="small text-muted mb-0">Count and preference-date allocation apply to Hybrid employees. Work From Home employees can use the selected permitted weekdays throughout the approved period.</p>
                    </div>
                  )}
                  <div className="col-12">
                    <div className="form-label">Permitted Days</div>
                    <div className="d-flex flex-wrap gap-3">
                      {WFH_WEEKDAYS.map((day) => (
                        <label key={day} className="form-check mb-0">
                          <input className="form-check-input" type="checkbox" checked={permissionDraft.wfh_permitted_weekdays.includes(day)}
                            onChange={(event) => updateDraft("wfh_permitted_weekdays", event.target.checked ? [...permissionDraft.wfh_permitted_weekdays, day] : permissionDraft.wfh_permitted_weekdays.filter((item) => item !== day))} />
                          <span className="form-check-label text-capitalize">{day}</span>
                        </label>
                      ))}
                    </div>
                  </div>
                </div>
                <p className="small text-muted mt-3 mb-0">The same daily start/end time applies throughout the permitted date range. Employees who miss the check-in window are marked Absent automatically.</p>
              </div>
              <div className="modal-footer">
                <button type="button" className="btn btn-secondary" onClick={closePermission} disabled={savingId === permissionEmployee.user_id}>Cancel</button>
                <button type="button" className="btn btn-primary" onClick={savePermission} disabled={!permissionHasChanges || savingId === permissionEmployee.user_id}>{savingId === permissionEmployee.user_id ? "Saving..." : "Save Permission"}</button>
              </div>
            </div>
          </div>
        </div>
      )}
      {locationPreview && (
        <div
          className="modal d-block"
          role="dialog"
          aria-modal="true"
          aria-labelledby="wfh-location-preview-title"
          style={{ background: "rgba(0, 0, 0, 0.55)", zIndex: 1060 }}
          onClick={(event) => { if (event.target === event.currentTarget) setLocationPreview(null); }}
        >
          <div className="modal-dialog modal-dialog-centered modal-lg">
            <div className="modal-content">
              <div className="modal-header">
                <div>
                  <h2 className="modal-title h5 mb-1" id="wfh-location-preview-title">Registered WFH Location</h2>
                  <div className="small text-muted">{locationPreview.name || "Employee"}{locationPreview.employee_id ? ` · ${locationPreview.employee_id}` : ""}</div>
                </div>
                <button type="button" className="btn-close" aria-label="Close" onClick={() => setLocationPreview(null)} />
              </div>
              <div className="modal-body">
                <div className="wfh-map-frame mb-3" style={{ aspectRatio: "16 / 10" }}>
                  <WfhLeafletMap
                    employees={[{
                      user_id: locationPreview.user_id,
                      employee_name: locationPreview.name,
                      approved_latitude: Number(locationPreview.home_latitude),
                      approved_longitude: Number(locationPreview.home_longitude),
                      radius_m: Number(locationPreview.allowed_radius || 100),
                      map_is_pending: true,
                    }]}
                    statusColor={() => "#16834a"}
                    statusLabel={() => "Registered location"}
                    fitKey={`preview-${locationPreview.user_id}`}
                  />
                </div>
                <div className="d-flex flex-wrap gap-4 small">
                  <div><span className="text-muted d-block">GPS accuracy</span><strong>{locationPreview.home_location_accuracy_meters != null ? `±${Math.round(locationPreview.home_location_accuracy_meters)} m` : "Not reported"}</strong></div>
                  <div><span className="text-muted d-block">Approved radius</span><strong>{Math.round(Number(locationPreview.allowed_radius || 100))} m</strong></div>
                  <div><span className="text-muted d-block">Registered / updated</span><strong>{locationPreview.home_location_updated_at ? formatIST(locationPreview.home_location_updated_at) : "—"}</strong></div>
                </div>
                <p className="small text-muted mt-3 mb-0">
                  Check that the green circle sits on the employee's home or agreed work place. If it is clearly wrong, reset the location so the employee registers it again from where they work.
                  Coordinates are personal data: use them only to verify WFH attendance.
                </p>
              </div>
            </div>
          </div>
        </div>
      )}
      {faceDetails && (
        <div
          className="modal d-block"
          role="dialog"
          aria-modal="true"
          aria-labelledby="wfh-face-details-title"
          style={{ background: "rgba(0, 0, 0, 0.55)", zIndex: 1060 }}
          onClick={(event) => {
            if (event.target === event.currentTarget) setFaceDetails(null);
          }}
        >
          <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable modal-lg">
            <div className="modal-content">
              <div className="modal-header">
                <div>
                  <h2 className="modal-title h5 mb-1" id="wfh-face-details-title">
                    Face Registration Details
                  </h2>
                  <div className="small text-muted">
                    {faceDetails.employee?.name || "Employee"}
                    {faceDetails.employee?.employee_id ? ` · ${faceDetails.employee.employee_id}` : ""}
                  </div>
                </div>
                <button type="button" className="btn-close" aria-label="Close" onClick={() => setFaceDetails(null)} />
              </div>
              <div className="modal-body">
                {faceDetailsLoading ? (
                  <div className="text-muted py-4 text-center">Loading face registration details...</div>
                ) : faceDetailsError ? (
                  <div className="alert alert-danger mb-0" role="alert">{faceDetailsError}</div>
                ) : (
                  <div className="row g-4 align-items-start">
                    <div className="col-md-5 text-center">
                      {faceDetails.photograph_data_url ? (
                        <img
                          src={faceDetails.photograph_data_url}
                          alt={`Registered face for ${faceDetails.employee?.name || "employee"}`}
                          className="img-fluid rounded border"
                          style={{ maxHeight: "320px", objectFit: "contain" }}
                        />
                      ) : (
                        <div className="border rounded bg-light text-muted p-4">
                          <div className="fw-semibold mb-2">
                            {faceDetails.face_registered ? "Photograph not available" : "No face registered"}
                          </div>
                          <div className="small">
                            {faceDetails.face_registered
                              ? "This face was registered before photograph storage was enabled. Reset and register the face again to create a photograph."
                              : "The employee has not registered a face yet."}
                          </div>
                        </div>
                      )}
                    </div>
                    <div className="col-md-7">
                      <dl className="row mb-0">
                        <dt className="col-sm-5">Registration status</dt>
                        <dd className="col-sm-7">
                          <span className={`badge ${faceDetails.face_registered ? "text-bg-success" : "text-bg-secondary"}`}>
                            {faceDetails.face_registered ? "Face Registered" : "Not Registered"}
                          </span>
                        </dd>
                        <dt className="col-sm-5">Employee</dt>
                        <dd className="col-sm-7">{faceDetails.employee?.name || "—"}</dd>
                        <dt className="col-sm-5">Employee ID</dt>
                        <dd className="col-sm-7">{faceDetails.employee?.employee_id || "—"}</dd>
                        <dt className="col-sm-5">Role</dt>
                        <dd className="col-sm-7">{roleLabel(faceDetails.employee?.role) || "—"}</dd>
                        <dt className="col-sm-5">Registered at</dt>
                        <dd className="col-sm-7">
                          {faceDetails.registered_at
                            ? formatIST(faceDetails.registered_at)
                            : "Not available"}
                        </dd>
                        <dt className="col-sm-5">Photograph</dt>
                        <dd className="col-sm-7">
                          {faceDetails.photograph_available ? "Available (encrypted at rest)" : "Not available"}
                        </dd>
                        <dt className="col-sm-5">Registered on</dt>
                        <dd className="col-sm-7">{faceDetails.primary_device_class === "laptop" ? "Laptop / desktop" : faceDetails.primary_device_class === "phone" ? "Phone" : "Not recorded"}</dd>
                      </dl>
                      {(faceDetails.device_registrations || []).length > 0 && (
                        <div className="mt-3">
                          <div className="fw-semibold small mb-2">Registrations for another device</div>
                          {faceDetails.device_registrations.map((item) => (
                            <div key={item.id} className="d-flex align-items-center gap-2 border rounded p-2 mb-2">
                              {item.photograph_data_url && <img src={item.photograph_data_url} alt={`Registration on a ${item.device_label}`} className="rounded border" style={{ width: 56, height: 56, objectFit: "cover" }} />}
                              <div className="small flex-grow-1">
                                <div className="text-capitalize">{item.device_label} <FaceDeviceStatus item={item} /></div>
                                <div className="text-muted">{item.created_at ? formatIST(item.created_at) : ""} · {(SIMILARITY[item.similarity] || SIMILARITY.unknown).label}</div>
                                {item.decision_remarks && <div className="text-muted">Remarks: {item.decision_remarks}</div>}
                              </div>
                            </div>
                          ))}
                          <div className="small text-muted">Resetting the face registration also removes these.</div>
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </div>
              <div className="modal-footer">
                <button type="button" className="btn btn-secondary" onClick={() => setFaceDetails(null)}>Close</button>
              </div>
            </div>
          </div>
        </div>
      )}
    </section>
    <WfhFaceDeviceApprovals session={session} />
    <WfhFaceAttemptsReport session={session} />
    </>
  );
}

export default WfhAdminSettings;

import { getOrganizationTimezone, getOrganizationTimezoneLabel } from "../services/organizationTime.js";
import { HRONE_API_BASE } from "../config/api.js";
import { isNativeApp } from "../services/pdfFiles.js";
import { openFileInApp, saveFileInApp } from "../services/nativeFiles.js";
import { parseInstant } from "../services/attendanceHistoryFormat.js";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  deleteLeaveNotification,
  markLeaveNotificationRead,
  starLeaveNotification,
  unstarLeaveNotification,
} from "../services/notificationApi";
import { CALENDAR_FORWARD_DAYS, addDays, companyToday } from "../services/attendanceCalendarRange";
import WeeklyOffSelection from "../components/WeeklyOffSelection.jsx";
import { BulkActionBar, RowCheckbox, SelectAllCheckbox, useBulkSelection } from "../components/BulkApproval.jsx";
import LatePermissionCount from "../components/LatePermissionCount.jsx";
import WfhManualApprovals from "../components/WfhManualApprovals.jsx";

const API_URL = HRONE_API_BASE + "/api/leave";
// Permission can be applied for today and the next 14 days (checked by the backend too).
const PERMISSION_FORWARD_DAYS = 14;

function getSupportingDocumentMime(file) {
  const declared = String(file?.type || "").split(";", 1)[0].trim().toLowerCase();
  const extension = String(file?.name || "").split(".").pop().toLowerCase();
  const allowed = new Set(["application/pdf", "image/png", "image/jpeg"]);
  if (allowed.has(declared)) return declared;
  if (!declared || declared === "application/octet-stream") {
    if (extension === "pdf") return "application/pdf";
    if (extension === "png") return "image/png";
    if (extension === "jpg" || extension === "jpeg") return "image/jpeg";
  }
  return "";
}

async function fileToBase64(file) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  const chunkSize = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return window.btoa(binary);
}

function getSession() {
  try {
    return JSON.parse(sessionStorage.getItem("hrms_session") || "null");
  } catch {
    return null;
  }
}

async function apiRequest(path, options = {}) {
  const session = getSession();
  const token = session?.token || "";
  const response = await fetch(`${API_URL}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(options.headers || {}),
    },
  });
  let data = null;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok) {
    if (response.status === 401) throw new Error("Your session has expired. Please login again.");
    throw new Error(data?.detail || data?.message || "Unable to complete the request.");
  }
  return data;
}

function formatDate(value) {
  if (!value) return "-";
  const parsed = new Date(`${value}T00:00:00`);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
}

function currentOrganizationTime() {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: getOrganizationTimezone(), hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date());
  return `${parts.find((part) => part.type === "hour")?.value || "00"}:${parts.find((part) => part.type === "minute")?.value || "00"}`;
}

function formatDateTime(value) {
  if (!value) return "";
  const parsed = parseInstant(value);
  return !parsed ? "" : parsed.toLocaleString("en-IN", {
    timeZone: getOrganizationTimezone(),
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: true,
  });
}

function badgeClass(status) {
  const value = String(status || "").toLowerCase();
  if (value === "approved") return "badge bg-success";
  if (value === "partially_approved") return "badge bg-info text-dark";
  if (value === "rejected") return "badge bg-danger";
  if (value === "cancelled") return "badge bg-secondary";
  if (value === "pending_hr_admin") return "badge bg-info text-dark";
  return "badge bg-warning text-dark";
}

// Status text for a leave request under single-approver routing.
function requestStatusLabel(request) {
  if (request.status === "approved") return "Approved";
  if (request.status === "partially_approved") return "Partially Approved";
  if (request.status === "rejected") return "Rejected";
  if (request.status === "cancelled") return "Cancelled";
  if (request.routing_problem && !request.approver_id) return "Awaiting Approver Assignment";
  if (request.approval_level) return `Pending ${request.approval_level} Approval`;
  return request.status === "pending_hr_admin" ? "Pending HR Admin Approval" : "Pending Approval";
}

const APPROVAL_GUIDANCE = {
  employee: "Leave days exclude weekly offs and holidays. 1 day: Reporting Manager → Line Manager (final). 2 days: Reporting Manager → Line Manager → HOD (final). More than 2 days: Reporting Manager → Line Manager → HOD → HR Admin (final). Permissions follow Reporting Manager → Line Manager (final).",
  reporting_manager: "Leave days exclude weekly offs and holidays. All requests follow the same authority order: Reporting Manager → Line Manager → HOD (for 2 days) → HR Admin (for more than 2 days). Permissions finish with the Line Manager.",
  hod: "Leave days exclude weekly offs and holidays. All requests follow the same authority order: Reporting Manager → Line Manager → HOD (for 2 days) → HR Admin (for more than 2 days). Permissions finish with the Line Manager.",
  hr_admin: "Leave days exclude weekly offs and holidays. All requests follow the same authority order: Reporting Manager → Line Manager → HOD (for 2 days) → HR Admin (for more than 2 days). Permissions finish with the Line Manager.",
};

function policyFromApi(policy, id) {
  return {
    leave_type_id: policy.leave_type_id || id,
    annual_entitlement: policy.annual_entitlement ?? 0,
    allocation_period: policy.allocation_period || (policy.accrual_frequency === "monthly" ? "monthly" : "annual"),
    monthly_entitlement: policy.monthly_entitlement ?? 0,
    is_unlimited: Boolean(policy.is_unlimited),
    eligible_work_stages: Array.isArray(policy.eligible_work_stages) ? policy.eligible_work_stages : ["Probation", "Employee"],
    carry_forward_allowed: Boolean(policy.carry_forward_allowed),
    max_carry_forward: policy.max_carry_forward ?? 0,
    accrual_enabled: Boolean(policy.accrual_enabled),
    accrual_frequency: policy.accrual_frequency || "annual",
    is_active: policy.is_active !== false,
  };
}

function typeFromApi(type) {
  return {
    id: type.id,
    code: type.code || "",
    name: type.name || "",
    description: type.description || "",
    is_paid: type.is_paid !== false,
    allow_half_day: type.allow_half_day !== false,
    requires_attachment: Boolean(type.requires_attachment),
    is_active: type.is_active !== false,
  };
}

function StatCard({ title, value, subtitle, icon }) {
  return (
    <div className="col-sm-6 col-xl-3">
      <div className="card border-0 shadow-sm h-100">
        <div className="card-body">
          <div className="d-flex justify-content-between">
            <div><div className="text-muted small">{title}</div><div className="fs-3 fw-semibold">{value}</div><div className="small text-muted">{subtitle}</div></div>
            <i className={`bi ${icon} fs-3 text-primary`} />
          </div>
        </div>
      </div>
    </div>
  );
}


function approvalSubmissionMessage(request, label) {
  const chain = Array.isArray(request?.approval_chain) ? request.approval_chain : [];
  const names = chain.map((step) => step.approver_name || ({
    reporting_manager: "Reporting Manager",
    line_manager: "Line Manager",
    hod: "HOD",
    hr_admin: "HR Admin",
  }[step.stage] || step.stage)).filter(Boolean);
  const finalName = names[names.length - 1];
  if (!names.length) {
    const pending = request?.approval_level || "Reporting Manager";
    return `${label} request submitted successfully. It is awaiting approval from your ${pending}.`;
  }
  const first = names[0];
  const finalRole = ({
    reporting_manager: "Reporting Manager",
    line_manager: "Line Manager",
    hod: "HOD",
    hr_admin: "HR Admin",
  }[chain[chain.length - 1]?.stage] || "final approver");
  const sequence = names.join(" → ");
  return `${label} request submitted successfully. Approval sequence: ${sequence}. It is currently awaiting ${first}'s approval; ${finalName} (${finalRole}) is the final authority.`;
}

function Leave({ user, onNavigate, initialTab = "dashboard" }) {
  const currentYear = new Date().getFullYear();
  const role = String(user?.role || "").trim().toLowerCase();
  const isAdminApprover = ["hr admin", "administrator", "hr manager"].includes(role);
  const isHrAdmin = role === "hr admin";
  const [canViewApprovalQueue, setCanViewApprovalQueue] = useState(false);
  const [approvalRole, setApprovalRole] = useState("");
  const isApprover = isAdminApprover || canViewApprovalQueue || ["line manager", "hod", "head of department"].includes(role);

  const [activeTab, setActiveTab] = useState(initialTab);
  useEffect(() => { if (initialTab) setActiveTab(initialTab); }, [initialTab]);
  const [approvalHistory, setApprovalHistory] = useState([]);
  const [approvalHistoryLoading, setApprovalHistoryLoading] = useState(false);
  const [approvalHistoryRefresh, setApprovalHistoryRefresh] = useState(0);
  const [approvalHistorySearch, setApprovalHistorySearch] = useState("");
  const [approvalHistoryType, setApprovalHistoryType] = useState("all");
  const [approvalHistoryStatus, setApprovalHistoryStatus] = useState("all");
  const [approvalStatus, setApprovalStatus] = useState(null);
  const [approvalStatusLoading, setApprovalStatusLoading] = useState(false);
  // Ticks every 30s so cancellation buttons disable as soon as the deadline passes.
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 30000);
    return () => window.clearInterval(timer);
  }, []);
  const [leaveTypes, setLeaveTypes] = useState([]);
  const [balances, setBalances] = useState([]);
  const [requests, setRequests] = useState([]);
  const [pendingRequests, setPendingRequests] = useState([]);
  const [partiallyApprovedRequests, setPartiallyApprovedRequests] = useState([]);
  const [approvedRequests, setApprovedRequests] = useState([]);
  const [documentReviewRequests, setDocumentReviewRequests] = useState([]);
  const [expiredDocumentReviews, setExpiredDocumentReviews] = useState([]);
  const [permissionRequests, setPermissionRequests] = useState([]);
  const [permissionTimeBalance, setPermissionTimeBalance] = useState(null);
  // WFH Late Permission requests are a separate request type from regular Permission.
  const [latePermissions, setLatePermissions] = useState({ summary: null, requests: [] });
  const [pendingPermissions, setPendingPermissions] = useState([]);
  // Cancellation requests of approved leave/permission waiting for this user (original approver).
  const [leaveCancellations, setLeaveCancellations] = useState([]);
  const [permissionCancellations, setPermissionCancellations] = useState([]);
  const [approvalCategory, setApprovalCategory] = useState("");
  const [permissionDate, setPermissionDate] = useState("");
  const [permissionStart, setPermissionStart] = useState("09:00");
  const [permissionEnd, setPermissionEnd] = useState("10:00");
  const [permissionReason, setPermissionReason] = useState("");
  const [dashboard, setDashboard] = useState(null);
  const [report, setReport] = useState(null);
  const [notifications, setNotifications] = useState([]);
  const [leaveNotificationDate, setLeaveNotificationDate] = useState("");
  const [leaveNotificationStarFilter, setLeaveNotificationStarFilter] = useState("all");
  const [leaveNotificationReadFilter, setLeaveNotificationReadFilter] = useState("all");
  const [reportYear, setReportYear] = useState(currentYear);
  const [reportMonth, setReportMonth] = useState("");
  const [loading, setLoading] = useState(true);
  const [processingId, setProcessingId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [savingSetup, setSavingSetup] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const messageTimerRef = useRef(null);
  useEffect(() => {
    if (messageTimerRef.current) window.clearTimeout(messageTimerRef.current);
    if (!error && !success) return undefined;
    messageTimerRef.current = window.setTimeout(() => {
      setError("");
      setSuccess("");
      messageTimerRef.current = null;
    }, 10000);
    return () => {
      if (messageTimerRef.current) window.clearTimeout(messageTimerRef.current);
      messageTimerRef.current = null;
    };
  }, [error, success]);
  useEffect(() => {
    setError("");
    setSuccess("");
    setApprovalStatus(null);
  }, [activeTab]);

  const [leaveTypeId, setLeaveTypeId] = useState("");
  const [fromDate, setFromDate] = useState("");
  const [toDate, setToDate] = useState("");
  const [dayPart, setDayPart] = useState("full_day");
  const [reason, setReason] = useState("");
  const [attachmentName, setAttachmentName] = useState("");
  const [attachmentFile, setAttachmentFile] = useState(null);
  const [supportingDocumentDays, setSupportingDocumentDays] = useState("3");
  const [documentPreview, setDocumentPreview] = useState(null);

  const [setupType, setSetupType] = useState({ id: "", code: "", name: "", description: "", is_paid: true, allow_half_day: true, requires_attachment: false, is_active: true });
  const [setupPolicy, setSetupPolicy] = useState({ leave_type_id: "", annual_entitlement: 0, allocation_period: "annual", monthly_entitlement: 0, is_unlimited: false, eligible_work_stages: ["Probation", "Employee"], carry_forward_allowed: false, max_carry_forward: 0, accrual_enabled: false, accrual_frequency: "annual", is_active: true });
  const [companyPolicy, setCompanyPolicy] = useState({
    weekly_offs_per_month: 4,
    weekly_off_weekdays: [],
    probation_period_months: 3,
    sick_leave_after_probation: 1,
    sick_leave_before_probation_allowed: false,
    one_day_approver: "reporting_manager",
    continuous_two_day_leave_allowed: false,
    more_than_two_days_approver: "hr_admin",
    medical_certificate_required: true,
    religion_holidays_enabled: true,
  });
  const [savedSupportingDocumentRequired, setSavedSupportingDocumentRequired] = useState(true);

  // Remember which leave type is open in Leave Setup without re-triggering loadData.
  const setupIdRef = useRef("");

  const loadApprovalHistory = () => { setActiveTab("history"); setApprovalHistoryRefresh((value) => value + 1); };

  useEffect(() => {
    if (activeTab !== "history") return;
    let cancelled = false;
    setApprovalHistoryLoading(true);
    apiRequest("/approval-history?limit=200")
      .then((data) => { if (!cancelled) setApprovalHistory(Array.isArray(data) ? data : []); })
      .catch((err) => { if (!cancelled) setError(err?.message || "Unable to load approval history."); })
      .finally(() => { if (!cancelled) setApprovalHistoryLoading(false); });
    return () => { cancelled = true; };
  }, [activeTab, approvalHistoryRefresh]);

  const openApprovalStatus = async (requestType, requestId) => {
    setApprovalStatusLoading(true);
    setApprovalStatus({ loading: true });
    try {
      const data = await apiRequest(`/approval-status/${encodeURIComponent(requestType)}/${encodeURIComponent(requestId)}`);
      setApprovalStatus(data);
    } catch (err) {
      setApprovalStatus({ error: err?.message || "Unable to load approval status." });
    } finally {
      setApprovalStatusLoading(false);
    }
  };

  const loadPolicy = useCallback(async (id) => {
    if (!id) return;
    try {
      const policy = await apiRequest(`/policies/${id}`);
      setSetupPolicy(policyFromApi(policy, id));
    } catch {
      /* policy may not exist yet - keep current values */
    }
  }, []);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError("");
    let hasPermissionApproval = false;
    try {
      const [types, balanceData, requestData, dashboardData, notificationData, companyPolicyData] = await Promise.all([
        apiRequest("/types"),
        apiRequest(`/balance?year=${currentYear}`),
        apiRequest("/my-requests"),
        apiRequest(`/dashboard?year=${currentYear}`),
        apiRequest("/notifications"),
        apiRequest("/company-policy"),
      ]);
      setLeaveTypes((types || []).filter((item) => String(item.code || "").toUpperCase() !== "EL"));
      setBalances(balanceData || []);
      setRequests(requestData || []);
      setDashboard(dashboardData || null);
      setNotifications(Array.isArray(notificationData) ? notificationData : notificationData?.notifications || []);
      setCompanyPolicy((current) => ({ ...current, ...companyPolicyData }));
      setSavedSupportingDocumentRequired(Boolean(companyPolicyData?.medical_certificate_required ?? true));
      apiRequest("/my-approval-role")
        .then((data) => setApprovalCategory(data?.category || ""))
        .catch(() => setApprovalCategory(""));
      try {
        const [myPermissions, managerPermissions, permissionBalance] = await Promise.all([
          apiRequest("/permissions/my-requests"),
          apiRequest("/permissions/pending"),
          apiRequest("/permissions/time-balance"),
        ]);
        setPermissionRequests(Array.isArray(myPermissions) ? myPermissions : []);
        setPendingPermissions(managerPermissions?.requests || []);
        setPermissionCancellations(managerPermissions?.cancellation_requests || []);
        hasPermissionApproval = Boolean(managerPermissions?.can_approve || managerPermissions?.requests?.length || managerPermissions?.cancellation_requests?.length);
        setPermissionTimeBalance(permissionBalance || null);
      } catch {
        setPermissionRequests([]);
        setPendingPermissions([]);
        setPermissionCancellations([]);
        setPermissionTimeBalance(null);
      }
      // Loaded on its own so a failure here never hides regular Permission data.
      apiRequest("/permissions/my-late-permissions")
        .then((data) => setLatePermissions({ summary: data?.summary || null, requests: Array.isArray(data?.requests) ? data.requests : [] }))
        .catch(() => setLatePermissions({ summary: null, requests: [] }));

      if (types?.length) {
        setLeaveTypeId((current) => current || types[0].id);
        if (!setupIdRef.current) {
          setupIdRef.current = types[0].id;
          setSetupType(typeFromApi(types[0]));
          setSetupPolicy((current) => ({ ...current, leave_type_id: types[0].id }));
        }
      }
      // Approval Queue is available to HR/Admin roles and to employees who
      // are assigned as Reporting Managers. The backend determines the
      // current user's approval scope and returns only authorized requests.
      try {
        const pendingData = await apiRequest("/pending");
        if (Array.isArray(pendingData)) {
          // Backward compatibility with the older API response shape.
          setPendingRequests(pendingData);
          setPartiallyApprovedRequests([]);
          setApprovedRequests([]);
          setCanViewApprovalQueue(isAdminApprover && pendingData.length > 0);
          setApprovalRole(isAdminApprover ? "admin" : "");
        } else {
          setPendingRequests(pendingData?.requests || []);
          setPartiallyApprovedRequests(pendingData?.partially_approved_requests || []);
          setApprovedRequests(pendingData?.approved_requests || []);
          setDocumentReviewRequests(pendingData?.document_reviews || []);
          setExpiredDocumentReviews(pendingData?.expired_document_reviews || []);
          setLeaveCancellations(pendingData?.cancellation_requests || []);
          setCanViewApprovalQueue(Boolean(pendingData?.can_approve || hasPermissionApproval || ["line manager", "hod", "head of department"].includes(role)));
          setApprovalRole(pendingData?.approval_role || "");
        }
      } catch (pendingError) {
        setPendingRequests([]);
        setPartiallyApprovedRequests([]);
        setApprovedRequests([]);
        setDocumentReviewRequests([]);
        setExpiredDocumentReviews([]);
        setLeaveCancellations([]);
        setCanViewApprovalQueue(false);
        setApprovalRole("");
        throw pendingError;
      }

      if (isAdminApprover) {
        await loadPolicy(setupIdRef.current || types?.[0]?.id);
      }
    } catch (requestError) {
      setError(requestError.message || "Unable to load Leave module.");
    } finally {
      setLoading(false);
    }
  }, [currentYear, isAdminApprover, loadPolicy, role]);

  const refreshLeaveNotifications = useCallback(async () => {
    const [notificationData, pendingData] = await Promise.all([
      apiRequest("/notifications"),
      apiRequest("/pending"),
    ]);
    return { notificationData, pendingData };
  }, []);

  useEffect(() => { loadData(); }, [loadData]);
  useEffect(() => {
    const refreshAfterMutation = () => {
      if (document.visibilityState === "visible") loadData();
    };
    window.addEventListener("hrms-data-mutated", refreshAfterMutation);
    return () => window.removeEventListener("hrms-data-mutated", refreshAfterMutation);
  }, [loadData]);
  useEffect(() => {
    let cancelled = false;
    const refresh = async () => {
      if (document.visibilityState !== "visible") return;
      try {
        const { notificationData, pendingData } = await refreshLeaveNotifications();
        if (!cancelled) {
          setNotifications(Array.isArray(notificationData) ? notificationData : notificationData?.notifications || []);
          setPendingRequests(pendingData?.requests || []);
          setPartiallyApprovedRequests(pendingData?.partially_approved_requests || []);
          setApprovedRequests(pendingData?.approved_requests || []);
          setDocumentReviewRequests(pendingData?.document_reviews || []);
          setExpiredDocumentReviews(pendingData?.expired_document_reviews || []);
          setLeaveCancellations(pendingData?.cancellation_requests || []);
          setCanViewApprovalQueue(Boolean(pendingData?.can_approve));
          setApprovalRole(pendingData?.approval_role || "");
        }
      } catch (requestError) {
        if (!cancelled) {
          console.error("Unable to refresh Leave notifications:", requestError);
          setError(requestError.message || "Unable to refresh Leave notifications.");
        }
      }
    };
    const intervalId = window.setInterval(refresh, 10000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [refreshLeaveNotifications]);

  const selectedBalance = useMemo(() => balances.find((item) => item.leave_type_id === leaveTypeId), [balances, leaveTypeId]);
  const selectedType = useMemo(() => leaveTypes.find((item) => item.id === leaveTypeId), [leaveTypes, leaveTypeId]);
  const selectedSetupType = useMemo(() => leaveTypes.find((item) => item.id === setupType.id), [leaveTypes, setupType.id]);
  const isMedicalLeaveType = String(selectedType?.code || "").toUpperCase() === "ML";
  // The HR Admin company rule controls both visibility and mandatory validation.
  const requiresSupportingDocument = isMedicalLeaveType && savedSupportingDocumentRequired;
  const unreadLeaveNotificationCount = notifications.filter((item) => !item.is_read).length;

  // Leave: today .. day 90 (today + 89). Permission: today .. today + 14. India time.
  const todayIso = companyToday();
  const leaveMaxDate = addDays(todayIso, CALENDAR_FORWARD_DAYS);
  const permissionMaxDate = addDays(todayIso, PERMISSION_FORWARD_DAYS);

  // Leave days and approver as the backend will route them (it re-checks on submit).
  const [approvalPreview, setApprovalPreview] = useState(null);
  const [permissionApprovalPreview, setPermissionApprovalPreview] = useState(null);
  const [permissionEligibility, setPermissionEligibility] = useState(null);
  useEffect(() => {
    if (activeTab !== "permissions") return undefined;
    let cancelled = false;
    apiRequest("/permissions/approval-preview")
      .then((data) => { if (!cancelled) setPermissionApprovalPreview(data || null); })
      .catch((err) => { if (!cancelled) setPermissionApprovalPreview({ problem: err?.message || "Unable to load approval flow." }); });
    return () => { cancelled = true; };
  }, [activeTab]);
  useEffect(() => {
    if (activeTab !== "permissions" || !permissionDate || !permissionStart || !permissionEnd) {
      setPermissionEligibility(null);
      return undefined;
    }
    let cancelled = false;
    const timer = window.setTimeout(() => {
      setPermissionEligibility({ loading: true });
      const query = new URLSearchParams({
        permission_date: permissionDate,
        start_time: permissionStart,
        end_time: permissionEnd,
      });
      apiRequest(`/permissions/eligibility?${query}`)
        .then((data) => { if (!cancelled) setPermissionEligibility(data || { eligible: false, problem: "Unable to validate this permission date." }); })
        .catch((err) => { if (!cancelled) setPermissionEligibility({ eligible: false, problem: err?.message || "Unable to validate this permission date." }); });
    }, 250);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [activeTab, permissionDate, permissionStart, permissionEnd]);
  useEffect(() => {
    if (!fromDate || !toDate || toDate < fromDate) {
      setApprovalPreview(null);
      return undefined;
    }
    let cancelled = false;
    const query = new URLSearchParams({ from_date: fromDate, to_date: toDate, day_part: dayPart });
    apiRequest(`/approval-preview?${query}`)
      .then((data) => { if (!cancelled) setApprovalPreview(data || null); })
      .catch(() => { if (!cancelled) setApprovalPreview(null); });
    return () => { cancelled = true; };
  }, [fromDate, toDate, dayPart]);

  const handleFromDateChange = (value) => {
    setFromDate(value);
    // Half-day leave is always a single date.
    if (dayPart !== "full_day") setToDate(value);
  };

  const handleDayPartChange = (value) => {
    setDayPart(value);
    if (value !== "full_day" && fromDate) setToDate(fromDate);
  };

  const handleApply = async (event) => {
    event.preventDefault(); setError(""); setSuccess("");
    if (!leaveTypeId || !fromDate || !toDate || !reason.trim()) return setError("Please fill all required leave application fields.");
    if (toDate < fromDate) return setError("To date must be on or after From date.");
    if (fromDate < todayIso) return setError("Leave cannot be applied for a past date. Choose today or a later date.");
    if (toDate > leaveMaxDate) return setError(`Leave can be applied only up to ${formatDate(leaveMaxDate)} (90 days including today).`);
    if (dayPart !== "full_day" && !selectedType?.allow_half_day) return setError("Half-day leave is not allowed for this leave type.");
    if (dayPart !== "full_day" && fromDate !== toDate) return setError("Half-day leave can be applied for a single date only.");
    if (selectedType?.requires_attachment && !attachmentName.trim()) return setError("Attachment reference is required for this leave type.");
    const attachmentMime = attachmentFile ? getSupportingDocumentMime(attachmentFile) : "";
    if (attachmentFile && (attachmentFile.size > 5 * 1024 * 1024 || !attachmentMime)) return setError("Supporting document must be a valid PDF, PNG or JPEG file smaller than 5 MB.");
    setSubmitting(true);
    try {
      const attachmentContent = attachmentFile ? await fileToBase64(attachmentFile) : null;
      const saved = await apiRequest("/apply", { method: "POST", body: JSON.stringify({ leave_type_id: leaveTypeId, from_date: fromDate, to_date: toDate, day_part: dayPart, reason: reason.trim(), attachment_name: attachmentFile?.name || attachmentName.trim() || null, attachment_content_base64: attachmentContent, attachment_content_type: attachmentMime || null, supporting_document_days: Number(supportingDocumentDays) }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(`${approvalSubmissionMessage(saved, "Leave")}${saved?.approver_notified === false ? " The approver notification could not be created; the request is in their queue." : ""}`); setFromDate(""); setToDate(""); setReason(""); setAttachmentName(""); setAttachmentFile(null); setSupportingDocumentDays("3"); setDayPart("full_day"); await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to submit leave application."); }
    finally { setSubmitting(false); }
  };

  const submitPermission = async (event) => {
    event.preventDefault();
    setError(""); setSuccess("");
    if (!permissionDate || !permissionReason.trim()) { setError("Select a permission date and enter a reason."); return; }
    if (permissionEnd <= permissionStart) { setError("End time must be later than start time."); return; }
    if (permissionDate < todayIso || permissionDate > permissionMaxDate) { setError(`Permission can be applied only from today to ${formatDate(permissionMaxDate)}.`); return; }
    setSubmitting(true);
    try {
      const eligibilityQuery = new URLSearchParams({
        permission_date: permissionDate,
        start_time: permissionStart,
        end_time: permissionEnd,
      });
      const eligibility = await apiRequest(`/permissions/eligibility?${eligibilityQuery}`);
      if (!eligibility?.eligible) throw new Error(eligibility?.problem || "This date and time are not eligible for Permission.");
      const saved = await apiRequest("/permissions", { method: "POST", body: JSON.stringify({ permission_date: permissionDate, start_time: permissionStart, end_time: permissionEnd, reason: permissionReason.trim() }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(`${approvalSubmissionMessage(saved, "Permission")}${saved?.approver_notified === false ? " The approver notification could not be created; the request is in their queue." : ""}`);
      setPermissionReason(""); await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to submit permission request."); }
    finally { setSubmitting(false); }
  };

  const decidePermission = async (requestId, decision) => {
    const remarks = window.prompt(`${decision === "approve" ? "Approval" : "Rejection"} remarks (optional):`, "");
    if (remarks === null) return;
    setProcessingId(requestId); setError(""); setSuccess("");
    try {
      await apiRequest(`/permissions/${requestId}/${decision}`, { method: "PUT", body: JSON.stringify({ remarks: remarks.trim() || null }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(`Permission request ${decision === "approve" ? "approved" : "rejected"}.`); await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to process permission request."); }
    finally { setProcessingId(""); }
  };

  const handleCancel = async (request) => {
    const approved = request.status === "approved";
    let body;
    if (approved) {
      const reason = window.prompt("This leave is already approved. Your cancellation request will follow the same Reporting Manager → Line Manager → HOD → HR Admin approval hierarchy configured for this leave. Reason (optional):", "");
      if (reason === null) return;
      body = JSON.stringify({ reason: reason.trim() || null });
    } else if (!window.confirm("Are you sure you want to cancel this leave request?")) return;
    setProcessingId(request.id); setError(""); setSuccess("");
    try {
      const saved = await apiRequest(`/requests/${request.id}/cancel`, { method: "PUT", ...(body ? { body } : {}) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(approved ? `Cancellation request submitted to the leave approval hierarchy. The leave remains approved until the required approvers complete their review.` : "Leave request cancelled successfully.");
      await loadData();
    }
    catch (requestError) { setError(requestError.message || "Unable to cancel leave request."); await loadData(); }
    finally { setProcessingId(""); }
  };

  // Current assigned approver decides or forwards a cancellation through the leave approval hierarchy.
  const handleCancellationDecision = async (kind, requestId, decision) => {
    const remarks = window.prompt(`${decision === "approve" ? "Approve" : "Reject"} cancellation — remarks (optional):`, "");
    if (remarks === null) return;
    setProcessingId(requestId); setError(""); setSuccess("");
    try {
      await apiRequest(`/${kind === "leave" ? "requests" : "permissions"}/${requestId}/cancellation/${decision}`, { method: "PUT", body: JSON.stringify({ remarks: remarks.trim() || null }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(`Cancellation ${decision === "approve" ? "approved" : "rejected"}.`);
      await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to process the cancellation."); }
    finally { setProcessingId(""); }
  };

  const requestPermissionCancellation = async (request) => {
    const reason = window.prompt("This permission is approved. Your cancellation request goes to the person who approved it. Reason (optional):", "");
    if (reason === null) return;
    setProcessingId(request.id); setError(""); setSuccess("");
    try {
      const saved = await apiRequest(`/permissions/${request.id}/cancel`, { method: "PUT", body: JSON.stringify({ reason: reason.trim() || null }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(`Cancellation request sent to ${saved?.cancellation?.approver_name || "the original approver"}.`);
      await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to request cancellation."); }
    finally { setProcessingId(""); }
  };

  const closeDocumentPreview = () => {
    if (documentPreview?.url) URL.revokeObjectURL(documentPreview.url);
    setDocumentPreview(null);
  };

  const viewAttachment = async (request) => {
    const token = getSession()?.token;
    try {
      const response = await fetch(`${API_URL}/requests/${request.id}/attachment?inline=true`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
        cache: "no-store",
      });
      if (!response.ok) {
        let message = "Unable to open the supporting document.";
        try { const data = await response.json(); message = data?.detail || message; } catch { /* retain fallback */ }
        throw new Error(message);
      }
      const blob = await response.blob();
      const mime = String(blob.type || response.headers.get("Content-Type") || "").split(";", 1)[0].toLowerCase();
      if (mime !== "application/pdf" && mime !== "image/png" && mime !== "image/jpeg") {
        throw new Error("This document format cannot be previewed. Please download it instead.");
      }
      if (isNativeApp()) {
        await openFileInApp(blob, request.attachment_name || "Medical supporting document");
        return;
      }
      if (documentPreview?.url) URL.revokeObjectURL(documentPreview.url);
      setDocumentPreview({ url: URL.createObjectURL(blob), mime, name: request.attachment_name || "Medical supporting document" });
    } catch (requestError) {
      setError(requestError.message || "Unable to open the supporting document.");
    }
  };

  useEffect(() => () => {
    if (documentPreview?.url) URL.revokeObjectURL(documentPreview.url);
  }, [documentPreview?.url]);

  const downloadAttachment = async (request) => {
    const token = getSession()?.token;
    try {
      const response = await fetch(`${API_URL}/requests/${request.id}/attachment`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (!response.ok) {
        let message = "Unable to download the supporting document.";
        try {
          const data = await response.json();
          message = data?.detail || message;
        } catch {
          // Keep the fallback for non-JSON error responses.
        }
        throw new Error(message);
      }
      const blob = await response.blob();
      if (isNativeApp()) {
        await saveFileInApp(blob, request.attachment_name || `medical-supporting-document-${request.id}`);
        return;
      }
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      const filename = String(request.attachment_name || `medical-supporting-document-${request.id}`)
        .replaceAll("/", "_").replaceAll("\\\\", "_").replaceAll("\\r", "_").replaceAll("\\n", "_").replaceAll('"', "_");
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (requestError) {
      setError(requestError.message || "Unable to download the supporting document.");
    }
  };

  const handleDecision = async (requestId, decision) => {
    const remarks = window.prompt(`${decision === "approve" ? "Approval" : "Rejection"} remarks (optional):`, "");
    if (remarks === null) return;
    setProcessingId(requestId); setError(""); setSuccess("");
    try { await apiRequest(`/requests/${requestId}/${decision}`, { method: "PUT", body: JSON.stringify({ remarks: remarks.trim() || null }) }); window.dispatchEvent(new Event("hrms-notifications-updated")); setSuccess(`Leave request ${decision === "approve" ? "approved" : "rejected"} successfully.`); await loadData(); }
    catch (requestError) { setError(requestError.message || "Unable to process leave request."); }
    finally { setProcessingId(""); }
  };

  const handleUploadSupportingDocument = async (request, file) => {
    if (!file) return;
    const mime = getSupportingDocumentMime(file);
    if (file.size > 5 * 1024 * 1024 || !mime) { setError("Supporting document must be a valid PDF, PNG or JPEG file smaller than 5 MB."); return; }
    setProcessingId(request.id); setError(""); setSuccess("");
    try {
      await apiRequest(`/requests/${request.id}/supporting-document`, { method: "POST", body: JSON.stringify({ attachment_name: file.name, attachment_content_base64: await fileToBase64(file), attachment_content_type: mime }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess("Supporting document uploaded successfully and sent to the Leave Approver for review.");
      await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to upload the supporting document."); }
    finally { setProcessingId(""); }
  };

  const handleSupportingDocumentDecision = async (request, decision) => {
    const remarks = window.prompt(decision === "approve" ? "Approval remarks (optional):" : "Please enter the reason for rejecting this supporting document:", "");
    if (remarks === null) return;
    if (decision === "reject" && !remarks.trim()) { setError("A rejection reason is required."); return; }
    setProcessingId(request.id); setError(""); setSuccess("");
    try {
      await apiRequest(`/requests/${request.id}/supporting-document/${decision}`, { method: "PUT", body: JSON.stringify({ remarks: remarks.trim() || null }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(decision === "approve" ? "Supporting document approved. Medical Leave is now fully Approved." : "Supporting document rejected. The employee can upload a corrected document before the deadline.");
      await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to review the supporting document."); }
    finally { setProcessingId(""); }
  };

  const resolveExpiredMedicalLeave = async (request) => {
    const remarks = window.prompt("HR Admin resolution remarks (required):", "Supporting document submission deadline expired.");
    if (remarks === null) return;
    if (!remarks.trim()) { setError("Please enter HR Admin resolution remarks."); return; }
    setProcessingId(request.id); setError(""); setSuccess("");
    try {
      await apiRequest(`/requests/${request.id}/expired-document/reject`, { method: "PUT", body: JSON.stringify({ remarks: remarks.trim() }) });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess("Expired Medical Leave request resolved and rejected by HR Admin.");
      await loadData();
    } catch (requestError) { setError(requestError.message || "Unable to resolve the expired Medical Leave request."); }
    finally { setProcessingId(""); }
  };

  const loadReport = () => { if (isAdminApprover) setActiveTab("reports"); };

  useEffect(() => {
    if (activeTab !== "reports" || !isAdminApprover) return;
    let cancelled = false;
    setError("");
    apiRequest(`/reports?year=${reportYear}${reportMonth ? `&month=${reportMonth}` : ""}`)
      .then((data) => { if (!cancelled) setReport(data); })
      .catch((requestError) => { if (!cancelled) setError(requestError.message || "Unable to load leave report."); });
    return () => { cancelled = true; };
  }, [activeTab, isAdminApprover, reportYear, reportMonth]);

  const downloadReport = async () => {
    const session = getSession();
    const response = await fetch(`${API_URL}/reports/csv?year=${reportYear}${reportMonth ? `&month=${reportMonth}` : ""}`, { headers: { Authorization: `Bearer ${session?.token || ""}` } });
    if (!response.ok) { setError("Unable to export leave report."); return; }
    const blob = await response.blob();
    const filename = `leave-report-${reportYear}${reportMonth ? `-${String(reportMonth).padStart(2, "0")}` : ""}.csv`;
    if (isNativeApp()) {
      try { await saveFileInApp(blob, filename); }
      catch (saveError) { setError(saveError.message || "Unable to save the leave report."); }
      return;
    }
    const url = URL.createObjectURL(blob); const anchor = document.createElement("a"); anchor.href = url; anchor.download = filename; anchor.click(); URL.revokeObjectURL(url);
  };

  const handleTypeSelect = async (id) => {
    const selected = leaveTypes.find((item) => item.id === id);
    if (!selected) return;
    setupIdRef.current = id;
    setSetupType(typeFromApi(selected));
    setSetupPolicy({ leave_type_id: id, annual_entitlement: 0, allocation_period: selected.code === "LOP" ? "unlimited" : "annual", monthly_entitlement: 0, is_unlimited: selected.code === "LOP", eligible_work_stages: ["Probation", "Employee"], carry_forward_allowed: false, max_carry_forward: 0, accrual_enabled: false, accrual_frequency: "annual", is_active: true });
    await loadPolicy(id);
  };

  const handleSaveType = async (event) => {
    event.preventDefault(); if (!setupType.id || !setupType.name.trim()) return setError("Select a leave type and enter a name.");
    setSavingSetup(true); setError(""); setSuccess("");
    try { await apiRequest(`/types/${setupType.id}`, { method: "PUT", body: JSON.stringify({ name: setupType.name.trim(), description: setupType.description.trim() || null, is_paid: setupType.is_paid, allow_half_day: setupType.allow_half_day, requires_attachment: setupType.requires_attachment, is_active: setupType.is_active }) }); setSuccess("Leave type settings updated successfully."); await loadData(); }
    catch (requestError) { setError(requestError.message || "Unable to update leave type."); }
    finally { setSavingSetup(false); }
  };

  const handleSavePolicy = async (event) => {
    event.preventDefault(); if (!setupPolicy.leave_type_id) return setError("Select a leave type for the policy.");
    setSavingSetup(true); setError(""); setSuccess("");
    try { await apiRequest(`/policies/${setupPolicy.leave_type_id}`, { method: "PUT", body: JSON.stringify({ annual_entitlement: Number(setupPolicy.annual_entitlement), allocation_period: setupType.code === "LOP" ? "unlimited" : setupType.code === "CL" ? "monthly" : setupPolicy.allocation_period, monthly_entitlement: Number(setupPolicy.monthly_entitlement || 0), is_unlimited: setupType.code === "LOP" || setupPolicy.is_unlimited, eligible_work_stages: setupPolicy.eligible_work_stages || [], carry_forward_allowed: setupPolicy.carry_forward_allowed, max_carry_forward: Number(setupPolicy.max_carry_forward), accrual_enabled: false, accrual_frequency: "annual", is_active: setupPolicy.is_active }) }); setSuccess("Leave policy updated successfully."); await loadData(); }
    catch (requestError) { setError(requestError.message || "Unable to update leave policy."); }
    finally { setSavingSetup(false); }
  };

  const handleSaveCompanyPolicy = async (event) => {
    event.preventDefault();
    setSavingSetup(true); setError(""); setSuccess("");
    try {
      const savedPolicy = await apiRequest("/company-policy", {
        method: "PUT",
        body: JSON.stringify({
          ...companyPolicy,
          weekly_offs_per_month: Number(companyPolicy.weekly_offs_per_month),
          probation_period_months: Number(companyPolicy.probation_period_months),
          sick_leave_after_probation: Number(companyPolicy.sick_leave_after_probation),
          one_day_approver: "reporting_manager",
          continuous_two_day_leave_allowed: true,
          more_than_two_days_approver: "hr_admin",
        }),
      });
      setCompanyPolicy((current) => ({ ...current, ...savedPolicy }));
      const documentRequired = Boolean(savedPolicy?.medical_certificate_required ?? true);
      setSavedSupportingDocumentRequired(documentRequired);
      if (!documentRequired) {
        setAttachmentFile(null);
        setAttachmentName("");
      }
      setSuccess("Company leave policy updated successfully.");
    } catch (requestError) {
      setError(requestError.message || "Unable to update company leave policy.");
    } finally {
      setSavingSetup(false);
    }
  };

  const handleLeaveNotificationAction = async (item, action) => {
    const notificationId = item.leave_notification_id;
    if (!notificationId) return;
    setProcessingId(notificationId);
    setError("");
    try {
      if (action === "read") {
        await markLeaveNotificationRead(notificationId);
      } else if (action === "star") {
        await starLeaveNotification(notificationId);
      } else if (action === "unstar") {
        await unstarLeaveNotification(notificationId);
      } else if (action === "delete") {
        await deleteLeaveNotification(notificationId);
      }
      await loadData();
    } catch (requestError) {
      setError(requestError.message || "Unable to update the leave notification.");
    } finally {
      setProcessingId("");
    }
  };

  const renderActionCell = (request, approval, cancellation = false) => {
    if (cancellation) {
      return (
        <div className="d-flex flex-wrap justify-content-end gap-2">
          <button className="btn btn-sm btn-success" disabled={processingId === request.id} onClick={() => handleCancellationDecision("leave", request.id, "approve")}>Approve Cancellation</button>
          <button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => handleCancellationDecision("leave", request.id, "reject")}>Reject</button>
        </div>
      );
    }
    if (approval) {
      return (
        <div className="d-flex justify-content-end gap-2">
          <button className="btn btn-sm btn-success" disabled={processingId === request.id} onClick={() => handleDecision(request.id, "approve")}>Approve</button>
          <button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => handleDecision(request.id, "reject")}>Reject</button>
        </div>
      );
    }
    if (!["pending", "approved"].includes(request.status)) return null;
    if (request.cancellation?.status === "pending") return <span className="small text-muted">Cancellation pending</span>;
    // The server decides can_cancel when the list loads; the deadline is also
    // re-checked against the live clock so the button disables itself the
    // moment the cancellation period ends, without a page refresh.
    const deadlineMs = request.cancel_deadline ? new Date(request.cancel_deadline).getTime() : NaN;
    const deadlinePassed = Number.isFinite(deadlineMs) && nowMs >= deadlineMs;
    const cancellable = Boolean(request.can_cancel) && !deadlinePassed;
    const label = request.status === "approved" ? "Request Cancellation" : "Cancel";
    return (
      <button
        type="button"
        className="btn btn-sm btn-outline-danger"
        disabled={!cancellable || processingId === request.id}
        title={cancellable ? undefined : "The cancellation deadline for this leave has passed."}
        onClick={() => cancellable && handleCancel(request)}
      >
        {label}
      </button>
    );
  };

  const renderReadOnlyQueue = (rows, title) => (
    <div className="card border-0 shadow-sm mt-4">
      <div className="card-header bg-white d-flex flex-wrap justify-content-between gap-2">
        <div><h5 className="mb-0">{title}</h5><small className="text-muted">View only — no approval actions in this section.</small></div>
        <span className="badge bg-secondary">{rows.length}</span>
      </div>
      <div className="card-body p-0 leave-approval-queue-scroll" style={{ maxHeight: "420px", overflowY: "auto", overscrollBehavior: "contain" }}>
        <div className="table-responsive">
          <table className="table table-hover align-middle mb-0">
            <thead className="table-light"><tr><th>Employee</th><th>Department</th><th>Leave</th><th>Leave Dates</th><th>Days</th><th>Status</th><th>Supporting Document</th></tr></thead>
            <tbody>
              {rows.length === 0 ? <tr><td colSpan="7" className="text-center text-muted py-4">No requests found.</td></tr> : rows.map((request) => (
                <tr key={request.id}>
                  <td><strong>{request.employee_name || "Employee"}</strong><div className="small text-muted">{request.employee_id || "—"}</div></td>
                  <td>{request.department_name || request.department || "—"}</td>
                  <td><strong>{request.leave_type_code || "—"}</strong><div className="small text-muted">{request.leave_type_name || ""}</div></td>
                  <td>{formatDate(request.from_date)} – {formatDate(request.to_date)}</td>
                  <td>{Number(request.days || 0).toFixed(1)}</td>
                  <td><span className={badgeClass(request.status)}>{requestStatusLabel(request)}</span></td>
                  <td>
                    {request.supporting_document_required ? <><div className="small text-capitalize">{String(request.supporting_document_status || "pending_upload").replaceAll("_", " ")}</div>{request.supporting_document_deadline && <div className="small text-muted">Due: {formatDateTime(request.supporting_document_deadline)} {getOrganizationTimezoneLabel(parseInstant(request.supporting_document_deadline) || new Date())}</div>}{request.attachment_name && <div className="d-flex flex-wrap gap-2"><button type="button" className="btn btn-sm btn-outline-primary" onClick={() => viewAttachment(request)}><i className="bi bi-eye me-1" />View</button><button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => downloadAttachment(request)}><i className="bi bi-download me-1" />Download</button></div>}</> : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );

  const renderRequestsTable = (rows, approval = false, cancellation = false, selection = null) => (
    <>
    <div className="table-responsive d-none d-md-block">
      <table className="table table-hover align-middle mb-0">
        <thead className="table-light"><tr>{selection && <th style={{ width: 36 }}><SelectAllCheckbox selection={selection} id="leave-queue-select-all" label="Select all pending leave requests" /></th>}<th>Employee</th><th>Leave</th><th>Leave Dates</th><th>Applied On <span className="fw-normal text-muted">({getOrganizationTimezoneLabel()})</span></th><th>Days</th><th>Reason</th><th>Status</th><th className="text-end">Action</th></tr></thead>
        <tbody>{rows.length === 0 ? <tr><td colSpan={selection ? 9 : 8} className="text-center text-muted py-4">No leave requests found.</td></tr> : rows.map((request) => (
          <tr key={request.id} className={selection?.isSelected(request.id) ? "table-active" : undefined}>
            {selection && <td><RowCheckbox selection={selection} id={request.id} label={`Select leave request of ${request.employee_name || "employee"}`} /></td>}
            <td><strong>{approval ? (request.employee_name || "Employee") : (request.employee_name || "You")}</strong><div className="small text-muted">Employee ID: {request.employee_id || "—"}</div></td>
            <td><strong>{request.leave_type_code}</strong><div className="small text-muted">{request.leave_type_name}</div></td>
            <td>{formatDate(request.from_date)} - {formatDate(request.to_date)}<div className="small text-muted">{request.day_part_label}</div></td>
            <td className="text-nowrap">{request.created_at ? <><div className="fw-medium">{formatDateTime(request.created_at).split(", ")[0]}</div><div className="small text-muted">{formatDateTime(request.created_at).split(", ").slice(1).join(", ")}</div></> : <span className="text-muted">—</span>}</td>
            <td>{Number(request.days).toFixed(1)}</td>
            <td>{request.reason}{request.attachment_name && <div className="d-flex flex-wrap gap-2 mt-2"><button type="button" className="btn btn-sm btn-outline-primary" onClick={() => viewAttachment(request)}><i className="bi bi-eye me-1" />View document</button><button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => downloadAttachment(request)}><i className="bi bi-download me-1" />Download</button></div>}</td>
            <td>
              <span className={badgeClass(request.status)}>
                {requestStatusLabel(request)}
              </span>
              {request.supporting_document_required && <div className="small mt-1">Document: <strong>{String(request.supporting_document_status || "pending_upload").replaceAll("_", " ")}</strong>{request.supporting_document_deadline && <div className="text-muted">Due: {formatDateTime(request.supporting_document_deadline)}{request.status === "partially_approved" && request.supporting_document_status !== "expired" && <span> · {Math.max(0, Math.ceil((new Date(request.supporting_document_deadline).getTime() - nowMs) / 3600000))} hour(s) remaining</span>}</div>}</div>}
              {Array.isArray(request.approval_chain) && request.approval_chain.length > 1 && (
                <div className="d-flex flex-wrap gap-1 mt-2" aria-label="Approval progress">
                  {request.approval_chain.map((step, index) => {
                    const stageLabels = {
                      reporting_manager: "Reporting Manager",
                      line_manager: "Line Manager",
                      hod: "HOD",
                      hr_admin: "HR Admin",
                    };
                    const currentIndex = request.approval_chain.findIndex((item) => item.stage === request.approval_stage);
                    const completed = request.status === "approved" ||
                      (request.status === "partially_approved" && index <= currentIndex) ||
                      (currentIndex >= 0 && index < currentIndex);
                    const isCurrent = ["pending", "pending_hr_admin"].includes(request.status) && index === currentIndex;
                    const rejected = request.status === "rejected" && index === currentIndex;
                    return (
                      <span
                        key={`${step.stage}-${step.approver_id}`}
                        className={`badge rounded-pill ${completed ? "bg-success" : rejected ? "bg-danger" : isCurrent ? "bg-primary" : "bg-light text-secondary border"}`}
                        title={`${stageLabels[step.stage] || step.stage}: ${step.approver_name || "Assigned approver"}${step.approver_employee_id ? ` (${step.approver_employee_id})` : ""}` }
                      >
                        {completed ? "✓ " : rejected ? "✕ " : isCurrent ? "● " : ""}
                        {stageLabels[step.stage] || step.stage}
                      </span>
                    );
                  })}
                </div>
              )}
              {!approval && request.status === "partially_approved" && request.supporting_document_required && request.supporting_document_status !== "expired" && <div className="mt-2"><label className="btn btn-sm btn-outline-primary mb-0">{request.supporting_document_status === "rejected" ? "Upload Replacement" : "Upload Document"}<input type="file" accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg" hidden disabled={processingId === request.id || (request.supporting_document_deadline && Date.now() > new Date(request.supporting_document_deadline).getTime())} onChange={(event) => { const file = event.target.files?.[0]; if (file) handleUploadSupportingDocument(request, file); event.target.value = ""; }} /></label>{request.supporting_document_review_remarks && <div className="small text-danger mt-1">Rejection reason: {request.supporting_document_review_remarks}</div>}</div>}
              {approval && request.approval_level && (
                <div className="small text-muted mt-1">You are the {request.approval_level} approver</div>
              )}
              {!approval && ["pending", "pending_hr_admin"].includes(request.status) && request.assigned_approver_name && (
                <div className="small text-muted mt-1">Approver: {request.assigned_approver_name}</div>
              )}
              {!approval && ["pending", "pending_hr_admin"].includes(request.status) && request.routing_problem && !request.approver_id && (
                <div className="small text-danger mt-1">{request.routing_problem}</div>
              )}
              {["approved", "rejected"].includes(request.status) && request.approver_name && (
                <div className="small text-muted mt-1">By {request.approver_name}{request.approval_level ? ` (${request.approval_level})` : ""}</div>
              )}
              {request.status === "rejected" && request.remarks && (
                <div className="small text-danger mt-1">Rejection reason: {request.remarks}</div>
              )}
              {request.cancellation?.status === "pending" && (
                <div className="small text-warning-emphasis mt-1 text-break">Cancellation requested{cancellation ? "" : ` — ${request.cancellation.routing_problem && !request.cancellation.approver_id ? `awaiting approver assignment: ${request.cancellation.routing_problem}` : `waiting for ${request.cancellation.approver_name || "the next approver"}`}`}{request.cancellation.reason ? `: ${request.cancellation.reason}` : ""}</div>
              )}
              {request.cancellation?.status === "rejected" && !cancellation && (
                <div className="small text-muted mt-1">Cancellation rejected; leave remains approved.</div>
              )}
              {!approval && request.cancel_deadline && ["pending", "approved"].includes(request.status) && request.cancellation?.status !== "pending" && (
                <div className="small text-muted mt-1">
                  {request.can_cancel && !(nowMs >= new Date(request.cancel_deadline).getTime())
                    ? `Cancel until ${formatDateTime(request.cancel_deadline)}`
                    : `Cancellation closed on ${formatDateTime(request.cancel_deadline)}`}
                </div>
              )}
            </td>
            <td className="text-end"><div className="d-flex flex-wrap justify-content-end gap-2"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus("leave", request.id)} disabled={approvalStatusLoading}>Status</button>{renderActionCell(request, approval, cancellation)}</div></td>
          </tr>
        ))}</tbody>
      </table>
    </div>
    <div className="d-md-none p-2">
      {rows.length === 0 ? <div className="text-center text-muted py-4">No leave requests found.</div> : rows.map((request) => (
        <article className="border rounded-3 p-3 mb-2" key={`mobile-${request.id}`}>
          <div className="d-flex justify-content-between align-items-start gap-2">
            {selection && <div className="pt-1"><RowCheckbox selection={selection} id={request.id} label={`Select leave request of ${request.employee_name || "employee"}`} /></div>}
            <div className="min-w-0 me-auto"><strong className="text-break">{approval ? (request.employee_name || "Employee") : (request.employee_name || "You")}</strong><div className="small text-muted">Employee ID: {request.employee_id || "—"}</div></div>
            <span className={badgeClass(request.status)}>{requestStatusLabel(request)}</span>
          </div>
          <div className="row g-2 small mt-2">
            <div className="col-6"><span className="text-muted">Leave type</span><div className="fw-semibold">{request.leave_type_code || "—"} · {request.leave_type_name || ""}</div></div>
            <div className="col-6"><span className="text-muted">Days</span><div className="fw-semibold">{Number(request.days || 0).toFixed(1)}</div></div>
            <div className="col-12"><span className="text-muted">Leave dates</span><div className="fw-semibold">{formatDate(request.from_date)} – {formatDate(request.to_date)} · {request.day_part_label || "Full day"}</div></div>
            <div className="col-12"><span className="text-muted">Applied on ({getOrganizationTimezoneLabel()})</span><div className="fw-semibold">{formatDateTime(request.created_at) || "—"}</div></div>
            <div className="col-12"><span className="text-muted">Reason</span><div className="text-break">{request.reason || "—"}</div>
              {request.attachment_name && <div className="d-flex flex-wrap gap-2 mt-2"><button type="button" className="btn btn-sm btn-outline-primary" onClick={() => viewAttachment(request)}>View document</button><button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => downloadAttachment(request)}>Download</button></div>}
            </div>
          </div>
          {request.supporting_document_required && <div className="small mt-2 border-top pt-2">Document: <strong>{String(request.supporting_document_status || "pending_upload").replaceAll("_", " ")}</strong>{request.supporting_document_deadline && <div className="text-muted">Due: {formatDateTime(request.supporting_document_deadline)}</div>}{request.supporting_document_review_remarks && <div className="text-danger">Review remarks: {request.supporting_document_review_remarks}</div>}{!approval && request.status === "partially_approved" && request.supporting_document_status !== "expired" && <label className="btn btn-sm btn-outline-primary mt-2">{request.supporting_document_status === "rejected" ? "Upload Replacement" : "Upload Document"}<input type="file" accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg" hidden disabled={processingId === request.id || (request.supporting_document_deadline && Date.now() > new Date(request.supporting_document_deadline).getTime())} onChange={(event) => { const file = event.target.files?.[0]; if (file) handleUploadSupportingDocument(request, file); event.target.value = ""; }} /></label>}</div>}
          {!approval && request.assigned_approver_name && ["pending", "pending_hr_admin"].includes(request.status) && <div className="small text-muted mt-2">Approver: {request.assigned_approver_name}</div>}
          {request.status === "rejected" && request.remarks && <div className="small text-danger mt-2">Rejection reason: {request.remarks}</div>}
          {request.cancellation?.status === "pending" && <div className="small text-warning-emphasis mt-2">Cancellation requested{request.cancellation.reason ? `: ${request.cancellation.reason}` : ""}</div>}
          {request.cancellation?.status === "rejected" && <div className="small text-muted mt-2">Cancellation rejected; leave remains approved.</div>}
          {!approval && request.cancel_deadline && ["pending", "approved"].includes(request.status) && <div className="small text-muted mt-2">{request.can_cancel ? `Cancel until ${formatDateTime(request.cancel_deadline)}` : `Cancellation closed on ${formatDateTime(request.cancel_deadline)}`}</div>}
          <div className="d-flex flex-wrap gap-2 justify-content-end mt-3"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus("leave", request.id)} disabled={approvalStatusLoading}>Status</button>{renderActionCell(request, approval, cancellation)}</div>
        </article>
      ))}
    </div>
    </>
  );

  const filteredApprovalHistory = useMemo(() => {
    const keyword = approvalHistorySearch.trim().toLowerCase();
    return approvalHistory.filter((item) => {
      const matchesType = approvalHistoryType === "all" || item.request_type === approvalHistoryType;
      const matchesStatus = approvalHistoryStatus === "all" || String(item.status || "").toLowerCase() === approvalHistoryStatus;
      const matchesSearch = !keyword || [item.employee_name, item.employee_id, item.department, item.request_type, item.reason, item.request_number]
        .filter(Boolean).some((value) => String(value).toLowerCase().includes(keyword));
      return matchesType && matchesStatus && matchesSearch;
    });
  }, [approvalHistory, approvalHistorySearch, approvalHistoryType, approvalHistoryStatus]);

  // Approval Queue filters, shared by the pending Leave and Permission lists.
  const [queueSearch, setQueueSearch] = useState("");
  const [queueType, setQueueType] = useState("all");
  const [queueFrom, setQueueFrom] = useState("");
  const [queueTo, setQueueTo] = useState("");
  const queueFiltered = Boolean(queueSearch.trim() || queueType !== "all" || queueFrom || queueTo);
  const matchesQueueText = useCallback((item) => {
    const keyword = queueSearch.trim().toLowerCase();
    return !keyword || [item.employee_name, item.employee_id, item.department_name, item.department, item.reason]
      .filter(Boolean).some((value) => String(value).toLowerCase().includes(keyword));
  }, [queueSearch]);
  // A request matches the date range when any of its days falls inside it.
  const overlapsQueueRange = useCallback((from, to) => (!queueFrom || String(to || from || "") >= queueFrom) && (!queueTo || String(from || "") <= queueTo), [queueFrom, queueTo]);
  const filteredPendingRequests = useMemo(() => pendingRequests.filter((item) =>
    matchesQueueText(item) && overlapsQueueRange(item.from_date, item.to_date) &&
    (queueType === "all" || (queueType.startsWith("leave:") && item.leave_type_code === queueType.slice(6)))),
  [pendingRequests, matchesQueueText, overlapsQueueRange, queueType]);
  const filteredPendingPermissions = useMemo(() => pendingPermissions.filter((item) =>
    matchesQueueText(item) && overlapsQueueRange(item.permission_date, item.permission_date) &&
    (queueType === "all" || (queueType === "permission" && item.request_type !== "wfh_late_check_in") || (queueType === "wfh_late_check_in" && item.request_type === "wfh_late_check_in"))),
  [pendingPermissions, matchesQueueText, overlapsQueueRange, queueType]);
  const queueLeaveTypes = useMemo(() => [...new Set(pendingRequests.map((item) => item.leave_type_code).filter(Boolean))].sort(), [pendingRequests]);
  const leaveSelection = useBulkSelection(useMemo(() => filteredPendingRequests.map((item) => item.id), [filteredPendingRequests]));
  const permissionSelection = useBulkSelection(useMemo(() => filteredPendingPermissions.map((item) => item.id), [filteredPendingPermissions]));
  const leaveLabelFor = useCallback((id) => {
    const item = pendingRequests.find((request) => request.id === id);
    return item ? `${item.employee_name || "Employee"} (${item.employee_id || "—"}) · ${item.leave_type_code || "Leave"} · ${formatDate(item.from_date)} – ${formatDate(item.to_date)} · ${Number(item.days || 0).toFixed(1)} day(s)` : id;
  }, [pendingRequests]);
  const permissionLabelFor = useCallback((id) => {
    const item = pendingPermissions.find((request) => request.id === id);
    return item ? `${item.employee_name || "Employee"} (${item.employee_id || "—"}) · ${item.request_type === "wfh_late_check_in" ? "WFH Late Check-In" : "Permission"} · ${formatDate(item.permission_date)} ${item.start_time}–${item.end_time}` : id;
  }, [pendingPermissions]);

  const visibleLeaveNotifications = notifications.filter((item) => {
    const parsed = item.created_at ? parseInstant(item.created_at) : null;
    const matchesDate = !leaveNotificationDate || (parsed && !Number.isNaN(parsed.getTime()) &&
      new Intl.DateTimeFormat("en-CA", { timeZone: getOrganizationTimezone() }).format(parsed) === leaveNotificationDate);
    const matchesStar = leaveNotificationStarFilter === "all" ||
      (leaveNotificationStarFilter === "starred" ? Boolean(item.is_starred) : !item.is_starred);
    const matchesRead = leaveNotificationReadFilter === "all" ||
      (leaveNotificationReadFilter === "read" ? Boolean(item.is_read) : !item.is_read);
    return matchesDate && matchesStar && matchesRead;
  });

  return (
    <div className="container-fluid py-3">
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-4">
        <div><h2 className="mb-1">{({ dashboard: "Leave Management", "my-leave": "My Leave", permissions: "Permission", "weekly-off": "Weekly Off", approvals: "Approval Queue", history: "Approval History", reports: "Reports", setup: "Leave Setup", notifications: "Leave Notifications" })[activeTab] || "Leave Management"}</h2></div>
        <button className="btn btn-outline-secondary" onClick={() => onNavigate?.("profile")}>My Profile</button>
      </div>
      {error ? <div className="alert alert-danger" role="alert">{error}</div> : success ? <div className="alert alert-success" role="status">{success}</div> : null}

      
      {loading ? <div className="card border-0 shadow-sm"><div className="card-body text-center py-5">Loading Leave module...</div></div> : activeTab === "dashboard" ? (
        <>
          <div className="row g-3 mb-4">
            <StatCard title="Total Paid Leave Allocated" value={dashboard?.summary?.paid_leave_allocated ?? 0} subtitle="Configured paid entitlement" icon="bi-calendar2-check" />
            <StatCard title="Total Paid Leave Used" value={dashboard?.summary?.paid_leave_used ?? 0} subtitle="Approved usage" icon="bi-check2-circle" />
            <StatCard title="Total Pending Leave" value={dashboard?.summary?.pending_leave_days ?? 0} subtitle="Awaiting approval" icon="bi-hourglass-split" />
            <StatCard title="Remaining Paid Leave" value={dashboard?.summary?.remaining_paid_leave ?? 0} subtitle="Available paid balance" icon="bi-calendar-plus" />
            <StatCard title="Unpaid Leave Used (LOP)" value={dashboard?.summary?.unpaid_leave_used ?? 0} subtitle="Approved unpaid days" icon="bi-calendar-x" />
          </div>
          <div className="row g-4">
            <div className="col-12"><div className="card border-0 shadow-sm"><div className="card-header bg-white"><h5 className="mb-0">Leave Type Balances</h5></div><div className="card-body"><div className="table-responsive"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th>Leave Type</th><th>Category</th><th>Period</th><th>Allocated</th><th>Used</th><th>Pending</th><th>Available</th></tr></thead><tbody>{(dashboard?.leave_type_balances || balances).map((balance) => <tr key={balance.leave_type_id}><td><strong>{balance.code} - {balance.name}</strong></td><td><span className="badge bg-light text-dark">{balance.is_paid ? "Paid" : "Unpaid"}</span></td><td>{balance.allocation_period === "six_month_cycle" ? "Six-Month Cycle" : (balance.allocation_period || "annual").replace(/^./, (x) => x.toUpperCase())}</td><td>{balance.allocated ?? balance.entitled}</td><td>{Number(balance.used || 0).toFixed(1)}</td><td>{Number(balance.pending || 0).toFixed(1)}</td><td>{balance.available === "Unlimited" ? "Unlimited" : Number(balance.available || 0).toFixed(1)}</td></tr>)}</tbody></table></div></div></div></div>
            <div className="col-lg-6"><div className="card border-0 shadow-sm h-100"><div className="card-header bg-white"><h5 className="mb-0">Leave Usage by Type</h5></div><div className="card-body">{Object.keys(dashboard?.days_by_leave_type || {}).length === 0 ? <div className="text-muted">No leave usage yet.</div> : Object.entries(dashboard.days_by_leave_type).map(([code, days]) => <div className="d-flex justify-content-between border-bottom py-2" key={code}><span>{code}</span><strong>{Number(days).toFixed(1)} day(s)</strong></div>)}</div></div></div>
            <div className="col-lg-6"><div className="card border-0 shadow-sm h-100"><div className="card-header bg-white"><h5 className="mb-0">Request Summary</h5></div><div className="card-body"><div className="d-flex justify-content-between py-2"><span>Total requests</span><strong>{dashboard?.summary?.total_requests ?? 0}</strong></div><div className="d-flex justify-content-between py-2"><span>Approved days</span><strong>{dashboard?.summary?.approved_days ?? 0}</strong></div><div className="d-flex justify-content-between py-2"><span>All requested days</span><strong>{dashboard?.summary?.total_days ?? 0}</strong></div></div></div></div>
          </div>
        </>
      ) : activeTab === "my-leave" ? (
        <>
          <div className="card border-0 shadow-sm mb-4"><div className="card-header bg-white"><h5 className="mb-0">Apply Leave</h5></div><div className="card-body"><form onSubmit={handleApply}><div className="row g-3">
            <div className="col-md-4"><label className="form-label">Leave Type</label><select className="form-select" value={leaveTypeId} onChange={(e) => { setLeaveTypeId(e.target.value); setDayPart("full_day"); setAttachmentFile(null); setAttachmentName(""); }} required><option value="">Select leave type</option>{leaveTypes.map((type) => <option key={type.id} value={type.id}>{type.code} - {type.name}</option>)}</select></div>
            <div className="col-md-4"><label className="form-label">From Date</label><input type="date" className="form-control" value={fromDate} min={todayIso} max={leaveMaxDate} onChange={(e) => handleFromDateChange(e.target.value)} required /></div>
            <div className="col-md-4"><label className="form-label">To Date</label><input type="date" className="form-control" value={toDate} min={fromDate || todayIso} max={leaveMaxDate} disabled={dayPart !== "full_day"} onChange={(e) => setToDate(e.target.value)} required /><small className="text-muted">Today up to {formatDate(leaveMaxDate)} (90 days).</small></div>
            <div className="col-md-4"><label className="form-label">Day Type</label><select className="form-select" value={dayPart} onChange={(e) => handleDayPartChange(e.target.value)} disabled={!selectedType?.allow_half_day}><option value="full_day">Full Day</option><option value="first_half">First Half</option><option value="second_half">Second Half</option></select></div>
            {requiresSupportingDocument && <>
              <div className="col-12 col-md-6 col-lg-4"><label className="form-label" htmlFor="leave-supporting-document">Supporting Document (optional at submission)</label><input id="leave-supporting-document" type="file" accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg" className="form-control" onChange={(e) => { const file = e.target.files?.[0] || null; setAttachmentFile(file); setAttachmentName(file?.name || ""); }} /><small className="text-muted">You may upload now or submit the request first and provide the medical certificate later. PDF, PNG or JPEG, maximum 5 MB.</small></div>
              <div className="col-12 col-md-6 col-lg-4"><label className="form-label" htmlFor="supporting-document-days">Time to submit supporting document</label><select id="supporting-document-days" className="form-select" value={supportingDocumentDays} onChange={(e) => setSupportingDocumentDays(e.target.value)}><option value="1">Within 1 day</option><option value="2">Within 2 days</option><option value="3">Within 3 days</option></select><small className="text-muted">Deadline is calculated from the request submission time in the organization timezone. If the document is not attached now, the leave approver can partially approve the request.</small></div>
            </>}
            <div className="col-12"><label className="form-label">Reason</label><textarea className="form-control" rows="3" maxLength="1000" value={reason} onChange={(e) => setReason(e.target.value)} required /></div>
            {selectedBalance && <div className="col-12"><div className="alert alert-light border mb-0"><strong>{selectedBalance.name}:</strong> {selectedBalance.available === "Unlimited" ? "Unlimited leave available" : `${Number(selectedBalance.available).toFixed(1)} day(s) available. Carry forward: ${Number(selectedBalance.carry_forward).toFixed(1)}.`}{selectedBalance.code === "ML" && selectedBalance.cycle_start && <div className="small text-muted mt-1">Six-month cycle: {formatDate(selectedBalance.cycle_start)} to {formatDate(selectedBalance.cycle_end)}. Balance resets at the next cycle; previous cycle records remain stored.</div>}</div></div>}
            {approvalPreview && <div className="col-12"><div className={`alert ${approvalPreview.problem ? "alert-danger" : "alert-info"} mb-0`} role="status">
              {approvalPreview.problem
                ? <><i className="bi bi-exclamation-triangle me-2" />{approvalPreview.problem}</>
                : <><i className="bi bi-person-check me-2" /><strong>{Number(approvalPreview.days).toFixed(1)} leave day(s)</strong><div className="mt-2"><strong>Approval sequence:</strong>{(approvalPreview.approval_chain || []).map((step, index) => <div className="small" key={`${step.stage}-${step.approver_id}`}>{index + 1}. {step.approver_name || step.stage}{step.approver_employee_id ? ` · Employee ID: ${step.approver_employee_id}` : ""} ({String(step.stage).replaceAll("_", " ")})</div>)}</div></>}
            </div></div>}
            {APPROVAL_GUIDANCE[approvalCategory] && <div className="col-12"><div className="alert alert-light border small mb-0 text-break"><i className="bi bi-info-circle me-2" />{APPROVAL_GUIDANCE[approvalCategory]}</div></div>}
          </div><div className="mt-3"><button className="btn btn-primary" disabled={submitting || Boolean(approvalPreview?.problem)}>{submitting ? "Submitting..." : "Submit Leave Request"}</button></div></form></div></div>
          <div className="card border-0 shadow-sm"><div className="card-header bg-white"><h5 className="mb-0">My Leave Requests</h5></div><div className="card-body p-0" style={{ maxHeight: "420px", overflowY: "auto" }}>{renderRequestsTable(requests, false)}</div></div>
        </>
      ) : activeTab === "permissions" ? (
        <>
          <div className="card border-0 shadow-sm mb-4"><div className="card-header bg-white"><h5 className="mb-0">Apply Permission</h5><small className="text-muted">Choose the date and exact time interval. Your reporting manager will be notified.</small></div><div className="card-body"><form onSubmit={submitPermission}><div className="row g-3">
            <div className="col-md-3"><label className="form-label">Permission Date</label><input type="date" className="form-control" min={todayIso} max={permissionMaxDate} value={permissionDate} onChange={(e) => setPermissionDate(e.target.value)} required /><small className="text-muted">Today up to {formatDate(permissionMaxDate)}.</small></div>
            <div className="col-md-3"><label className="form-label">Start Time</label><input type="time" className="form-control" value={permissionStart} onChange={(e) => setPermissionStart(e.target.value)} required /></div>
            <div className="col-md-3"><label className="form-label">End Time</label><input type="time" className="form-control" value={permissionEnd} onChange={(e) => setPermissionEnd(e.target.value)} required /></div>
            <div className="col-md-12"><label className="form-label">Reason</label><textarea className="form-control" rows="2" maxLength="1000" value={permissionReason} onChange={(e) => setPermissionReason(e.target.value)} required /></div>
            {permissionEligibility && <div className="col-12"><div className={`alert ${permissionEligibility.loading ? "alert-info" : permissionEligibility.eligible ? "alert-success" : "alert-danger"} mb-0`} role="status">
              {permissionEligibility.loading ? "Validating attendance status, working schedule, and Permission time..." : permissionEligibility.problem || `Eligible for ${permissionEligibility.attendance_status}${permissionEligibility.remaining_half ? ` · remaining ${permissionEligibility.remaining_half.replace("_", " ")}` : ""}.`}
            </div></div>}
            {permissionApprovalPreview && <div className="col-12"><div className={`alert ${permissionApprovalPreview.problem ? "alert-danger" : "alert-info"} mb-0`}><strong>Approval flow preview</strong>{permissionApprovalPreview.problem ? <div>{permissionApprovalPreview.problem}</div> : (permissionApprovalPreview.approval_chain || []).map((step, index) => <div className="small" key={`${step.stage}-${step.approver_id}`}>{index + 1}. {step.approver_name || step.stage}{step.approver_employee_id ? ` · Employee ID: ${step.approver_employee_id}` : ""} ({String(step.stage).replaceAll("_", " ")})</div>)}</div></div>}
          </div><button className="btn btn-primary mt-3" disabled={submitting || Boolean(permissionApprovalPreview?.problem) || permissionEligibility?.loading || permissionEligibility?.eligible === false || !permissionEligibility}>{submitting ? "Submitting..." : "Submit Permission"}</button></form></div></div>
          {permissionTimeBalance && <div className="card border-0 shadow-sm mb-4"><div className="card-header bg-white"><h5 className="mb-0">Permission Time Balance</h5><small className="text-muted">Approved prior Permission time and compensatory Permission credits.</small></div><div className="card-body"><div className="row g-3 small">
            <div className="col-6 col-lg-3"><span className="text-muted d-block">Outstanding Permission time</span><strong>{permissionTimeBalance.outstanding_permission_minutes || 0} min</strong></div>
            <div className="col-6 col-lg-3"><span className="text-muted d-block">Permission time due</span><strong>{permissionTimeBalance.permission_time_due_minutes || 0} min</strong></div>
            <div className="col-6 col-lg-3"><span className="text-muted d-block">Available Permission credit</span><strong>{permissionTimeBalance.permission_time_credit_minutes || 0} min</strong></div>
            <div className="col-6 col-lg-3"><span className="text-muted d-block">Permission credit awaiting attendance</span><strong>{permissionTimeBalance.permission_time_credit_pending_minutes || 0} min</strong></div>
            <div className="col-6 col-lg-3"><span className="text-muted d-block">Permission credit used</span><strong>{permissionTimeBalance.permission_time_used_minutes || 0} min</strong></div>
            <div className="col-12 text-muted">Adjusted prior Permission time: {permissionTimeBalance.adjusted_permission_minutes || 0} min. Outstanding time is cleared through approved additional-work adjustments; available credits are applied automatically when a Permission request is approved.</div>
          </div></div></div>}
          <div className="card border-0 shadow-sm mb-4">
            <div className="card-header bg-white"><h5 className="mb-0">My Permission Requests</h5></div>
            <div className="card-body p-0" style={{ maxHeight: "420px", overflowY: "auto" }}>
              <div className="table-responsive d-none d-md-block">
                <table className="table table-hover align-middle mb-0">
                  <thead className="table-light"><tr><th>Employee ID</th><th>Applied On <span className="fw-normal text-muted">({getOrganizationTimezoneLabel()})</span></th><th>Permission Date</th><th>Time</th><th>Reason</th><th>Status</th><th className="text-end">Action</th></tr></thead>
                  <tbody>{permissionRequests.length ? permissionRequests.map((request) => <tr key={request.id}>
                    <td>{request.employee_id || "—"}</td><td className="text-nowrap">{formatDateTime(request.created_at) || "—"}</td>
                    <td>{formatDate(request.permission_date)}</td><td>{request.start_time} – {request.end_time}</td><td className="text-break">{request.reason}</td>
                    <td className="leave-status-cell"><span className={badgeClass(request.status)}>{String(request.status || "pending").replaceAll("_", " ")}</span>
                      {request.status === "pending" && request.approver_name && <div className="small text-muted">Approver: {request.approver_name}</div>}
                      {request.status === "pending" && request.routing_problem && !request.approver_id && <div className="small text-danger">Awaiting approver assignment: {request.routing_problem}</div>}
                      {request.decision_remarks && <div className="small text-muted">{request.decision_remarks}</div>}
                      {request.cancellation?.status === "pending" && <div className="small text-warning-emphasis">Cancellation requested — {request.cancellation.routing_problem && !request.cancellation.approver_id ? `awaiting approver assignment: ${request.cancellation.routing_problem}` : `waiting for ${request.cancellation.approver_name || "the original approver"}`}</div>}
                      {request.cancellation?.status === "rejected" && <div className="small text-muted">Cancellation rejected; permission remains approved.</div>}
                      {request.permission_time_credit_used_minutes > 0 && <div className="small text-info-emphasis">Permission credit applied: {request.permission_time_credit_used_minutes} min</div>}
                    </td>
                    <td className="text-end"><div className="d-flex flex-wrap justify-content-end gap-2"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus("permission", request.id)}>Status</button>{request.can_request_cancellation && <button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => requestPermissionCancellation(request)}>Request Cancellation</button>}</div></td>
                  </tr>) : <tr><td colSpan="7" className="text-center text-muted py-4">No permission requests yet.</td></tr>}</tbody>
                </table>
              </div>
              <div className="d-md-none p-2">{permissionRequests.length ? permissionRequests.map((request) => <article className="border rounded-3 p-3 mb-2" key={`mobile-permission-${request.id}`}>
                <div className="d-flex flex-wrap justify-content-between align-items-start gap-2"><div><strong>Employee ID: {request.employee_id || "—"}</strong><div className="small text-muted">Applied on ({getOrganizationTimezoneLabel()}): {formatDateTime(request.created_at) || "—"}</div></div><span className={badgeClass(request.status)}>{String(request.status || "pending").replaceAll("_", " ")}</span></div>
                <div className="small mt-2"><div><span className="text-muted">Permission date:</span> <strong>{formatDate(request.permission_date)}</strong></div><div><span className="text-muted">Time:</span> <strong>{request.start_time} – {request.end_time}</strong></div><div className="mt-1"><span className="text-muted">Reason:</span> <span className="text-break">{request.reason || "—"}</span></div>
                  {request.approver_name && request.status === "pending" && <div className="text-muted mt-1">Approver: {request.approver_name}</div>}
                  {request.status === "pending" && request.routing_problem && !request.approver_id && <div className="text-danger mt-1">Awaiting approver assignment: {request.routing_problem}</div>}
                  {request.decision_remarks && <div className="text-muted mt-1">{request.decision_remarks}</div>}
                  {request.cancellation?.status === "pending" && <div className="text-warning-emphasis mt-1">Cancellation requested — {request.cancellation.routing_problem && !request.cancellation.approver_id ? `awaiting approver assignment: ${request.cancellation.routing_problem}` : `waiting for ${request.cancellation.approver_name || "the original approver"}`}</div>}
                  {request.cancellation?.status === "rejected" && <div className="text-muted mt-1">Cancellation rejected; permission remains approved.</div>}
                  {request.permission_time_credit_used_minutes > 0 && <div className="text-info-emphasis mt-1">Permission credit applied: {request.permission_time_credit_used_minutes} min</div>}
                </div>
                <div className="d-flex flex-wrap justify-content-end gap-2 mt-3"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus("permission", request.id)}>Status</button>{request.can_request_cancellation && <button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => requestPermissionCancellation(request)}>Request Cancellation</button>}</div>
              </article>) : <div className="text-center text-muted py-4">No permission requests yet.</div>}</div>
            </div>
          </div>
          <div className="card border-0 shadow-sm mb-4">
            <div className="card-header bg-white d-flex flex-wrap justify-content-between align-items-center gap-2">
              <div><h5 className="mb-0">WFH Late Permission Details</h5><small className="text-muted">Late check-in permission requests submitted from WFH Attendance.</small></div>
              <LatePermissionCount summary={latePermissions.summary} />
            </div>
            {latePermissions.summary && <div className="px-3 pt-3 small text-muted">
              {latePermissions.summary.month_label}: {latePermissions.summary.approved} approved · {latePermissions.summary.pending} pending · {latePermissions.summary.rejected} rejected ({getOrganizationTimezoneLabel()})
            </div>}
            <div className="card-body p-0" style={{ maxHeight: "420px", overflowY: "auto" }}>
              <div className="table-responsive d-none d-md-block">
                <table className="table table-hover align-middle mb-0">
                  <thead className="table-light"><tr><th>Date</th><th>Requested Time</th><th>Reason</th><th>Status</th><th>Approver</th><th className="text-end">Action</th></tr></thead>
                  <tbody>{latePermissions.requests.length ? latePermissions.requests.map((request) => <tr key={request.id}>
                    <td className="text-nowrap">{formatDate(request.permission_date)}<div className="small text-muted">Applied {formatDateTime(request.created_at) || "—"}</div></td>
                    <td className="text-nowrap">{request.start_time} – {request.end_time}{request.check_in_clicked_time && <div className="small text-muted">Check-in attempted at {request.check_in_clicked_time}</div>}</td>
                    <td className="text-break small">{request.reason || "—"}</td>
                    <td className="leave-status-cell"><span className={badgeClass(request.status)}>{String(request.status || "pending").replaceAll("_", " ")}</span>{request.decision_remarks && <div className="small text-muted">{request.decision_remarks}</div>}</td>
                    <td className="small">{request.status === "pending"
                      ? <>{request.approver_name || "—"}{request.approver_employee_id ? ` (${request.approver_employee_id})` : ""}<div className="text-muted">{request.approval_level || "Reporting Manager"} · awaiting decision</div>{request.status === "pending" && request.routing_problem && !request.approver_id && <div className="small text-danger">Awaiting approver assignment: {request.routing_problem}</div>}</>
                      : <>{request.decided_by_name || request.approver_name || "—"}{request.decided_by_employee_id ? ` (${request.decided_by_employee_id})` : ""}{request.decided_at && <div className="text-muted">{formatDateTime(request.decided_at)}</div>}</>}</td>
                    <td className="text-end"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus("wfh_late_check_in", request.id)}>Status</button></td>
                  </tr>) : <tr><td colSpan="6" className="text-center text-muted py-4">No WFH Late Permission requests yet.</td></tr>}</tbody>
                </table>
              </div>
              <div className="d-md-none p-2">{latePermissions.requests.length ? latePermissions.requests.map((request) => <article className="border rounded-3 p-3 mb-2" key={`mobile-late-permission-${request.id}`}>
                <div className="d-flex flex-wrap justify-content-between align-items-start gap-2"><div><strong>{formatDate(request.permission_date)}</strong><div className="small text-muted">Applied ({getOrganizationTimezoneLabel()}): {formatDateTime(request.created_at) || "—"}</div></div><span className={badgeClass(request.status)}>{String(request.status || "pending").replaceAll("_", " ")}</span></div>
                <div className="small mt-2">
                  <div><span className="text-muted">Requested time:</span> <strong>{request.start_time} – {request.end_time}</strong></div>
                  {request.check_in_clicked_time && <div><span className="text-muted">Check-in attempted at:</span> {request.check_in_clicked_time}</div>}
                  <div className="mt-1"><span className="text-muted">Reason:</span> <span className="text-break">{request.reason || "—"}</span></div>
                  <div className="mt-1"><span className="text-muted">{request.status === "pending" ? "Awaiting" : "Decided by"}:</span> {request.status === "pending" ? `${request.approver_name || "—"} (${request.approval_level || "Reporting Manager"})` : (request.decided_by_name || request.approver_name || "—")}</div>
                  {request.status === "pending" && request.routing_problem && !request.approver_id && <div className="text-danger mt-1">Awaiting approver assignment: {request.routing_problem}</div>}
                  {request.decision_remarks && <div className="text-muted mt-1">{request.decision_remarks}</div>}
                </div>
                <div className="d-flex justify-content-end mt-3"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus("wfh_late_check_in", request.id)}>Status</button></div>
              </article>) : <div className="text-center text-muted py-4">No WFH Late Permission requests yet.</div>}</div>
            </div>
          </div>
        </>
      ) : activeTab === "weekly-off" ? (
        <WeeklyOffSelection user={user} showApprovalQueue={false} />
      ) : activeTab === "approvals" && isApprover ? (
        <>
        <WfhManualApprovals />
        <div className="card border-0 shadow-sm mb-4"><div className="card-body">
          <div className="row g-2 align-items-end">
            <div className="col-12 col-md-4"><label className="form-label small mb-1" htmlFor="queue-search">Employee</label><input id="queue-search" className="form-control form-control-sm" placeholder="Name, employee ID, department or reason" value={queueSearch} onChange={(event) => setQueueSearch(event.target.value)} /></div>
            <div className="col-6 col-md-3"><label className="form-label small mb-1" htmlFor="queue-type">Request type</label><select id="queue-type" className="form-select form-select-sm" value={queueType} onChange={(event) => setQueueType(event.target.value)}><option value="all">All types</option>{queueLeaveTypes.map((code) => <option key={code} value={`leave:${code}`}>Leave · {code}</option>)}<option value="permission">Permission</option><option value="wfh_late_check_in">WFH Late Check-In</option></select></div>
            <div className="col-6 col-md-2"><label className="form-label small mb-1" htmlFor="queue-from">From date</label><input id="queue-from" type="date" className="form-control form-control-sm" value={queueFrom} onChange={(event) => setQueueFrom(event.target.value)} /></div>
            <div className="col-6 col-md-2"><label className="form-label small mb-1" htmlFor="queue-to">To date</label><input id="queue-to" type="date" className="form-control form-control-sm" min={queueFrom || undefined} value={queueTo} onChange={(event) => setQueueTo(event.target.value)} /></div>
            <div className="col-6 col-md-1"><button type="button" className="btn btn-light border btn-sm w-100" disabled={!queueFiltered} onClick={() => { setQueueSearch(""); setQueueType("all"); setQueueFrom(""); setQueueTo(""); }}>Reset</button></div>
          </div>
          <div className="small text-muted mt-2">Filters apply to Permission and Leave approvals below. "Select all" selects only the requests shown.</div>
        </div></div>
        <div className="card border-0 shadow-sm mb-4">
          <div className="card-header bg-white"><h5 className="mb-0">Permission Approvals</h5><small className="text-muted">Regular Permission and WFH Late Check-In requests assigned to your current approval stage.</small></div>
          <div className="card-body p-0">
            <div className="px-3 pt-3"><BulkActionBar module="permission" idPrefix="permission-queue" itemName="permission request" selection={permissionSelection} labelFor={permissionLabelFor} onDone={loadData} /></div>
            {pendingPermissions.length && !filteredPendingPermissions.length ? <div className="text-center text-muted py-4">No Permission requests match these filters.</div> : pendingPermissions.length ? <div className="table-responsive"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th style={{ width: 36 }}><SelectAllCheckbox selection={permissionSelection} id="permission-queue-select-all" label="Select all pending permission requests" /></th><th>Employee</th><th>Request Type</th><th>Date</th><th>Time</th><th>Reason</th><th>Pending Stage</th><th>Action</th></tr></thead><tbody>{filteredPendingPermissions.map((request) => <tr key={request.id} className={permissionSelection.isSelected(request.id) ? "table-active" : undefined}><td><RowCheckbox selection={permissionSelection} id={request.id} label={`Select permission request of ${request.employee_name || "employee"}`} /></td><td>{request.employee_name}<div className="small text-muted">{request.employee_id || ""}</div><LatePermissionCount summary={request.late_permission_month_summary} className="mt-1" /></td><td>{request.request_type === "wfh_late_check_in" ? <span className="badge bg-warning text-dark">WFH Late Check-In</span> : "Permission"}</td><td>{formatDate(request.permission_date)}</td><td>{request.start_time} – {request.end_time}</td><td className="text-break">{request.reason}</td><td>{request.approval_level || String(request.approval_stage || "reporting_manager").replaceAll("_", " ")}</td><td className="text-nowrap"><div className="d-flex flex-wrap gap-2"><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus(request.request_type === "wfh_late_check_in" ? "wfh_late_check_in" : "permission", request.id)}>Status</button><button className="btn btn-sm btn-success" disabled={processingId === request.id} onClick={() => decidePermission(request.id, "approve")}>Approve</button><button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => decidePermission(request.id, "reject")}>Reject</button></div></td></tr>)}</tbody></table></div> : <div className="text-center text-muted py-4">No Permission requests are waiting for your decision.</div>}
          </div>
        </div>
        {permissionCancellations.length > 0 && <div className="card border-0 shadow-sm mb-4"><div className="card-header bg-white"><h5 className="mb-0">Permission Cancellation Approvals</h5></div><div className="card-body p-0"><div className="table-responsive"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th>Employee</th><th>Date</th><th>Time</th><th>Reason</th><th>Action</th></tr></thead><tbody>{permissionCancellations.map((request) => <tr key={request.id}><td>{request.employee_name}<div className="small text-muted">{request.employee_id || ""}</div></td><td>{formatDate(request.permission_date)}</td><td>{request.start_time} – {request.end_time}</td><td>{request.cancellation?.reason || "—"}</td><td className="text-nowrap"><button className="btn btn-sm btn-success me-2" disabled={processingId === request.id} onClick={() => handleCancellationDecision("permission", request.id, "approve")}>Approve</button><button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => handleCancellationDecision("permission", request.id, "reject")}>Reject</button></td></tr>)}</tbody></table></div></div></div>}
        <div className="mb-4"><WeeklyOffSelection user={user} approvalOnly showApprovalQueue /></div>
        <div className="card border-0 shadow-sm"><div className="card-header bg-white d-flex justify-content-between"><div><h5 className="mb-0">Pending Leave Approvals</h5><small className="text-muted">Review, approve or reject employee leave.</small></div><span className="badge bg-primary align-self-start">{pendingRequests.length} pending{queueFiltered ? ` · ${filteredPendingRequests.length} shown` : ""}</span></div><div className="px-3 pt-3"><BulkActionBar module="leave" idPrefix="leave-queue" itemName="leave request" selection={leaveSelection} labelFor={leaveLabelFor} onDone={loadData} note="Leave balance, overlap and Weekly Off checks run for each request. A request with more approval stages moves on to the next approver instead of being fully approved." /></div><div className="card-body p-0 leave-approval-queue-scroll" style={{ maxHeight: "420px", overflowY: "auto", overscrollBehavior: "contain" }}>{renderRequestsTable(filteredPendingRequests, true, false, leaveSelection)}</div></div>
        {renderReadOnlyQueue(partiallyApprovedRequests, "Partially Approved Leave Requests")}
        {renderReadOnlyQueue(approvedRequests, "Approved Leave Requests")}
        {documentReviewRequests.length > 0 && <div className="card border-0 shadow-sm mt-4"><div className="card-header bg-white"><h5 className="mb-0">Medical Leave Supporting Document Review</h5><small className="text-muted">Review the employee's uploaded medical certificate before final approval.</small></div><div className="card-body p-0"><div className="table-responsive"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th>Employee</th><th>Leave Dates</th><th>Document</th><th>Uploaded</th><th className="text-end">Decision</th></tr></thead><tbody>{documentReviewRequests.map((request) => <tr key={request.id}><td><strong>{request.employee_name}</strong><div className="small text-muted">{request.employee_id || ""}</div></td><td>{formatDate(request.from_date)} – {formatDate(request.to_date)}</td><td><div className="d-flex flex-wrap gap-2"><button type="button" className="btn btn-sm btn-outline-primary" onClick={() => viewAttachment(request)}><i className="bi bi-eye me-1" />View</button><button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => downloadAttachment(request)}><i className="bi bi-download me-1" />Download</button></div><div className="small text-muted text-break mt-1">{request.attachment_name || "Medical certificate"} · Version {request.supporting_document_version || 1}</div></td><td>{formatDateTime(request.updated_at)}</td><td className="text-end"><div className="d-flex flex-wrap justify-content-end gap-2"><button className="btn btn-sm btn-success" disabled={processingId === request.id} onClick={() => handleSupportingDocumentDecision(request, "approve")}>Approve Document</button><button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => handleSupportingDocumentDecision(request, "reject")}>Reject Document</button></div></td></tr>)}</tbody></table></div></div></div>}
        {isHrAdmin && expiredDocumentReviews.length > 0 && <div className="card border-0 shadow-sm mt-4"><div className="card-header bg-white"><h5 className="mb-0">Expired Medical Leave Documents – HR Admin Resolution</h5><small className="text-muted">These requests remain partially approved until HR Admin resolves them.</small></div><div className="card-body p-0"><div className="table-responsive"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th>Employee</th><th>Leave Dates</th><th>Deadline</th><th>Reason</th><th className="text-end">Action</th></tr></thead><tbody>{expiredDocumentReviews.map((request) => <tr key={request.id}><td><strong>{request.employee_name}</strong><div className="small text-muted">{request.employee_id || ""}</div></td><td>{formatDate(request.from_date)} – {formatDate(request.to_date)}</td><td>{formatDateTime(request.supporting_document_deadline)}</td><td>{request.reason}</td><td className="text-end"><button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => resolveExpiredMedicalLeave(request)}>Reject Request</button></td></tr>)}</tbody></table></div></div></div>}
        {leaveCancellations.length > 0 && <div className="card border-0 shadow-sm mt-4"><div className="card-header bg-white d-flex justify-content-between"><div><h5 className="mb-0">Leave Cancellation Requests</h5><small className="text-muted">Approved leave you approved that the employee asked to cancel. The leave stays approved until you decide.</small></div><span className="badge bg-warning text-dark align-self-start">{leaveCancellations.length} pending</span></div><div className="card-body p-0">{renderRequestsTable(leaveCancellations, true, true)}</div></div>}
        </>
      ) : activeTab === "reports" && isAdminApprover ? (
        <div className="card border-0 shadow-sm"><div className="card-header bg-white"><div className="row g-2 align-items-end"><div className="col-md-3"><label className="form-label">Year</label><input type="number" className="form-control" value={reportYear} onChange={(e) => setReportYear(e.target.value)} /></div><div className="col-md-3"><label className="form-label">Month</label><select className="form-select" value={reportMonth} onChange={(e) => setReportMonth(e.target.value)}><option value="">All Months</option>{Array.from({ length: 12 }, (_, i) => <option key={i + 1} value={i + 1}>{new Date(2000, i, 1).toLocaleString("en-IN", { month: "long" })}</option>)}</select></div><div className="col-md-auto"><button className="btn btn-primary" onClick={loadReport}>Load Report</button></div><div className="col-md-auto"><button className="btn btn-outline-success" onClick={downloadReport}>Export CSV</button></div></div></div><div className="card-body"><div className="row g-3 mb-4"><StatCard title="Requests" value={report?.totals?.requests ?? 0} subtitle="Report rows" icon="bi-files" /><StatCard title="Total Days" value={report?.totals?.days ?? 0} subtitle="Requested days" icon="bi-calendar3" /><StatCard title="Approved Days" value={report?.totals?.approved_days ?? 0} subtitle="Approved days" icon="bi-check-circle" /></div>{report ? <div className="table-responsive leave-report-table-scroll"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th>Employee</th><th>Leave</th><th>Dates</th><th>Days</th><th>Status</th></tr></thead><tbody>{report.rows.map((row) => <tr key={row.id}><td>{row.employee_name}<div className="small text-muted">{row.employee_id}</div></td><td>{row.leave_type_code}</td><td>{formatDate(row.from_date)} - {formatDate(row.to_date)}</td><td>{row.days}</td><td><span className={badgeClass(row.status)}>{row.status}</span></td></tr>)}</tbody></table></div> : <div className="text-muted">Select a period and load the report.</div>}</div></div>
      ) : activeTab === "setup" && isAdminApprover ? (
        <div className="row g-4">
          <div className="col-lg-6"><div className="card border-0 shadow-sm"><div className="card-header bg-white"><h5 className="mb-0">Leave Type Configuration</h5></div><div className="card-body"><form onSubmit={handleSaveType}><div className="mb-3"><label className="form-label">Leave Type</label><select className="form-select" value={setupType.id} onChange={(e) => handleTypeSelect(e.target.value)}><option value="">Select leave type</option>{leaveTypes.map((type) => <option key={type.id} value={type.id}>{type.code} - {type.name}</option>)}</select></div><div className="mb-3"><label className="form-label">Name</label><input className="form-control" value={setupType.name} onChange={(e) => setSetupType({ ...setupType, name: e.target.value })} /></div><div className="mb-3"><label className="form-label">Description</label><textarea className="form-control" rows="2" value={setupType.description} onChange={(e) => setSetupType({ ...setupType, description: e.target.value })} /></div><div className="form-check mb-2"><input className="form-check-input" type="checkbox" checked={setupType.is_paid} onChange={(e) => setSetupType({ ...setupType, is_paid: e.target.checked })} id="paid" /><label className="form-check-label" htmlFor="paid">Paid Leave</label></div><div className="form-check mb-2"><input className="form-check-input" type="checkbox" checked={setupType.allow_half_day} onChange={(e) => setSetupType({ ...setupType, allow_half_day: e.target.checked })} id="half" /><label className="form-check-label" htmlFor="half">Allow Half Day</label></div><div className="form-check mb-2"><input className="form-check-input" type="checkbox" checked={setupType.requires_attachment} onChange={(e) => setSetupType({ ...setupType, requires_attachment: e.target.checked })} id="attach" /><label className="form-check-label" htmlFor="attach">Attachment Required</label></div><div className="form-check mb-3"><input className="form-check-input" type="checkbox" checked={setupType.is_active} onChange={(e) => setSetupType({ ...setupType, is_active: e.target.checked })} id="active" /><label className="form-check-label" htmlFor="active">Active</label></div><button className="btn btn-primary" disabled={savingSetup || !selectedSetupType}>{savingSetup ? "Saving..." : "Save Leave Type"}</button></form></div></div></div>
          <div className="col-lg-6"><div className="card border-0 shadow-sm"><div className="card-header bg-white"><h5 className="mb-0">Advanced Leave Policy</h5></div><div className="card-body"><form onSubmit={handleSavePolicy}><div className="mb-3"><label className="form-label">Leave Type</label><select className="form-select" value={setupPolicy.leave_type_id} onChange={(e) => handleTypeSelect(e.target.value)}><option value="">Select leave type</option>{leaveTypes.map((type) => <option key={type.id} value={type.id}>{type.code} - {type.name}</option>)}</select></div>{setupType.code === "LOP" ? <div className="alert alert-info py-2">LOP is configured as unlimited unpaid leave. A finite allocation is not required.</div> : setupType.code === "CL" ? <><div className="alert alert-info py-2">CL is limited to one day per calendar month. Unused CL automatically moves into the employee’s ML balance at month end and is available within the employee’s six-month ML cycle.</div><div className="mb-3"><label className="form-label">CL Days per Month</label><input type="number" min="0" max="1" step="0.5" className="form-control" value={setupPolicy.monthly_entitlement} onChange={(e) => setSetupPolicy({ ...setupPolicy, monthly_entitlement: e.target.value })} /></div></> : <><div className="mb-3"><label className="form-label">Allocation Period</label><select className="form-select" value={setupPolicy.allocation_period || "annual"} onChange={(e) => setSetupPolicy({ ...setupPolicy, allocation_period: e.target.value })}><option value="monthly">Monthly</option><option value="annual">Annual</option></select></div>{setupPolicy.allocation_period === "monthly" ? <div className="mb-3"><label className="form-label">Leave Days per Month</label><input type="number" min="0" step="0.5" className="form-control" value={setupPolicy.monthly_entitlement} onChange={(e) => setSetupPolicy({ ...setupPolicy, monthly_entitlement: e.target.value })} /></div> : <div className="mb-3"><label className="form-label">Leave Days per Year</label><input type="number" min="0" step="0.5" className="form-control" value={setupPolicy.annual_entitlement} onChange={(e) => setSetupPolicy({ ...setupPolicy, annual_entitlement: e.target.value })} /></div>}</>}          <div className="mb-3"><label className="form-label d-block">Eligible Work Stages</label>{["Probation", "Employee", "Internship"].map((stage) => <div className="form-check form-check-inline" key={stage}><input className="form-check-input" type="checkbox" id={`eligible-${stage}`} checked={(setupPolicy.eligible_work_stages || ["Probation", "Employee"]).includes(stage)} onChange={(e) => setSetupPolicy((current) => ({ ...current, eligible_work_stages: e.target.checked ? [...(current.eligible_work_stages || []), stage] : (current.eligible_work_stages || []).filter((value) => value !== stage) }))} /><label className="form-check-label" htmlFor={`eligible-${stage}`}>{stage}</label></div>)}</div><div className="form-check mb-2"><input className="form-check-input" type="checkbox" checked={setupPolicy.carry_forward_allowed && setupPolicy.allocation_period !== "monthly"} disabled={setupPolicy.allocation_period === "monthly" || setupType.code === "LOP"} onChange={(e) => setSetupPolicy({ ...setupPolicy, carry_forward_allowed: e.target.checked })} id="carry" /><label className="form-check-label" htmlFor="carry">Allow Carry Forward</label></div><div className="mb-3"><label className="form-label">Maximum Carry Forward</label><input type="number" min="0" step="0.5" className="form-control" disabled={!setupPolicy.carry_forward_allowed || setupPolicy.allocation_period === "monthly" || setupType.code === "LOP"} value={setupPolicy.max_carry_forward} onChange={(e) => setSetupPolicy({ ...setupPolicy, max_carry_forward: e.target.value })} /></div><button className="btn btn-primary" disabled={savingSetup}>{savingSetup ? "Saving..." : "Save Leave Policy"}</button></form></div></div></div>
          <div className="col-12"><div className="card border-0 shadow-sm"><div className="card-header bg-white"><h5 className="mb-0">Company Leave Rules</h5><small className="text-muted">These rules are checked by the backend for every leave request.</small></div><div className="card-body"><form onSubmit={handleSaveCompanyPolicy}><div className="row g-3">
            <div className="col-md-3"><label className="form-label">Weekly Offs per Month</label><input type="number" min="1" max="4" className="form-control" value={companyPolicy.weekly_offs_per_month} onChange={(e) => setCompanyPolicy({ ...companyPolicy, weekly_offs_per_month: e.target.value })} disabled={!isHrAdmin || savingSetup} /></div>
            <div className="col-md-9"><span className="form-label d-block">Weekly Off Days</span><div className="d-flex flex-wrap gap-3">{["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"].map((day) => <div className="form-check" key={day}><input className="form-check-input" type="checkbox" id={`weekly-off-${day}`} checked={(companyPolicy.weekly_off_weekdays || []).includes(day)} onChange={(e) => setCompanyPolicy({ ...companyPolicy, weekly_off_weekdays: e.target.checked ? [...(companyPolicy.weekly_off_weekdays || []), day] : (companyPolicy.weekly_off_weekdays || []).filter((item) => item !== day) })} disabled={!isHrAdmin || savingSetup || (!(companyPolicy.weekly_off_weekdays || []).includes(day) && (companyPolicy.weekly_off_weekdays || []).length >= 6)} /><label className="form-check-label" htmlFor={`weekly-off-${day}`}>{day[0].toUpperCase() + day.slice(1)}</label></div>)}</div>{!(companyPolicy.weekly_off_weekdays || []).length && <small className="text-warning-emphasis">No weekly off is configured. Select the company's weekly off day(s); they are used for leave day counts and the attendance calendar.</small>}</div>
            <div className="col-md-3"><label className="form-label">Probation (Months)</label><input type="number" min="0" max="24" className="form-control" value={companyPolicy.probation_period_months} onChange={(e) => setCompanyPolicy({ ...companyPolicy, probation_period_months: e.target.value })} disabled={!isHrAdmin || savingSetup} /></div>
            <div className="col-md-3"><label className="form-label">Medical Leave</label><div className="form-control bg-light">Medical Leave allocation and eligibility follow the configured leave policy above.</div></div>
            <div className="col-md-6"><label className="form-label">Employee Leave Approval</label><div className="form-control bg-light h-auto">1 day: Reporting Manager → Line Manager · 2 days: Reporting Manager → Line Manager → HOD · more than 2 days: Reporting Manager → Line Manager → HOD → HR Admin</div></div>
            <div className="col-md-6"><label className="form-label">Reporting Manager / HR Admin Leave</label><div className="form-control bg-light h-auto">All roles follow the same approval chain; the Line Manager is the Reporting Manager of the Reporting Manager</div></div>
            
            <div className="col-md-6"><div className="form-check"><input id="medical-certificate" type="checkbox" className="form-check-input" checked={companyPolicy.medical_certificate_required} onChange={(e) => setCompanyPolicy({ ...companyPolicy, medical_certificate_required: e.target.checked })} disabled={!isHrAdmin || savingSetup} /><label className="form-check-label" htmlFor="medical-certificate">Required supporting document for Medical Leave</label></div></div>
            <div className="col-md-6"><div className="form-check"><input id="religion-holidays" type="checkbox" className="form-check-input" checked={companyPolicy.religion_holidays_enabled} onChange={(e) => setCompanyPolicy({ ...companyPolicy, religion_holidays_enabled: e.target.checked })} disabled={!isHrAdmin || savingSetup} /><label className="form-check-label" htmlFor="religion-holidays">Enable religion-specific calendar holidays</label></div></div>
            {isHrAdmin && <div className="col-12"><button className="btn btn-primary" disabled={savingSetup}>{savingSetup ? "Saving..." : "Save Company Rules"}</button></div>}
          </div></form></div></div></div>
        </div>
      ) : activeTab === "history" ? (
        <div className="card border-0 shadow-sm"><div className="card-header bg-white d-flex justify-content-between align-items-center"><h5 className="mb-0">Approval History</h5><button type="button" className="btn btn-sm btn-outline-secondary" onClick={loadApprovalHistory} disabled={approvalHistoryLoading}>{approvalHistoryLoading ? "Refreshing..." : "Refresh"}</button></div><div className="card-body"><div className="row g-2 mb-3"><div className="col-12 col-md-5"><label className="form-label" htmlFor="leave-approval-history-search">Search</label><input id="leave-approval-history-search" className="form-control" value={approvalHistorySearch} onChange={(event) => setApprovalHistorySearch(event.target.value)} placeholder="Search employee, ID, department or reason" /></div><div className="col-6 col-md-3"><label className="form-label" htmlFor="leave-approval-history-type">Request Type</label><select id="leave-approval-history-type" className="form-select" value={approvalHistoryType} onChange={(event) => setApprovalHistoryType(event.target.value)}><option value="all">All types</option><option value="leave">Leave</option><option value="permission">Permission</option><option value="wfh_late_check_in">WFH Late Check-In</option><option value="weekly_off">Weekly Off</option><option value="wfh_manual">Manual WFH Attendance</option></select></div><div className="col-6 col-md-3"><label className="form-label" htmlFor="leave-approval-history-status">Status</label><select id="leave-approval-history-status" className="form-select" value={approvalHistoryStatus} onChange={(event) => setApprovalHistoryStatus(event.target.value)}><option value="all">All statuses</option><option value="pending">Pending</option><option value="approved">Approved</option><option value="rejected">Rejected</option><option value="partially_approved">Partially Approved</option></select></div></div><div className="table-responsive leave-approval-history-table-scroll"><table className="table table-hover align-middle mb-0"><thead className="table-light"><tr><th>Employee</th><th>Department</th><th>Request Type</th><th>Request Details</th><th>Current / Final Status</th><th>Last Updated</th><th>Action</th></tr></thead><tbody>{approvalHistoryLoading ? <tr><td colSpan="7" className="text-center py-4">Loading approval history...</td></tr> : filteredApprovalHistory.length === 0 ? <tr><td colSpan="7" className="text-center text-muted py-4">No approval history matches the selected filters.</td></tr> : filteredApprovalHistory.map((item) => <tr key={`${item.request_type}-${item.id}`}><td><strong>{item.employee_name}</strong><div className="small text-muted">{item.employee_id || "—"}</div></td><td>{item.department || "—"}</td><td className="text-capitalize">{item.request_type === "wfh_manual" ? "Manual WFH attendance" : String(item.request_type || "").replaceAll("_", " ")}</td><td>{["permission", "wfh_late_check_in"].includes(item.request_type) ? `${item.permission_date || "—"} · ${item.start_time || ""}–${item.end_time || ""}` : item.request_type === "weekly_off" ? (item.attendance_dates || []).join(", ") : item.request_type === "wfh_manual" ? `${item.purpose === "check_out" ? "Check-Out" : "Check-In"} · ${item.attendance_date || "—"} at ${item.event_time || "—"}` : `${item.from_date || "—"} – ${item.to_date || "—"}`}</td><td><span className={badgeClass(item.status)}>{item.status || "—"}</span><div className="small text-muted">Awaiting: {["approved", "rejected", "cancelled", "canceled", "withdrawn"].includes(String(item.status || "").toLowerCase()) || String(item.approval_stage || "").toLowerCase() === "completed" ? "Completed" : String(item.approval_stage || "—").replaceAll("_", " ")}</div></td><td>{item.updated_at || item.request_date ? formatDateTime(item.updated_at || item.request_date) : "—"}</td><td><button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus(item.request_type, item.id)}>Status</button></td></tr>)}</tbody></table></div></div></div>
      ) : (
        <div className="card border-0 shadow-sm"><div className="card-header bg-white"><h5 className="mb-0">Leave Notifications</h5></div><div className="card-body"><div className="row g-2 mb-3"><div className="col-sm-6 col-md-4"><label className="form-label" htmlFor="leave-notification-date">Date</label><input id="leave-notification-date" type="date" className="form-control" value={leaveNotificationDate} onChange={(event) => setLeaveNotificationDate(event.target.value)} /></div><div className="col-sm-6 col-md-4"><label className="form-label" htmlFor="leave-notification-star">Starred status</label><select id="leave-notification-star" className="form-select" value={leaveNotificationStarFilter} onChange={(event) => setLeaveNotificationStarFilter(event.target.value)}><option value="all">All</option><option value="starred">Starred</option><option value="unstarred">Unstarred</option></select></div><div className="col-sm-6 col-md-4"><label className="form-label" htmlFor="leave-notification-read">Read status</label><select id="leave-notification-read" className="form-select" value={leaveNotificationReadFilter} onChange={(event) => setLeaveNotificationReadFilter(event.target.value)}><option value="all">All notifications</option><option value="unread">Unread</option><option value="read">Read</option></select></div></div><div className="leave-notification-scroll" style={{ maxHeight: "min(65vh, 680px)", overflowY: "auto", overscrollBehavior: "contain" }}>{visibleLeaveNotifications.length === 0 ? <div className="text-muted">No leave notifications match the selected filters.</div> : visibleLeaveNotifications.map((item) => <div className={`border rounded p-3 mb-3 ${item.is_read ? "bg-light" : ""}`} key={item.id}><div className="d-flex flex-wrap justify-content-between gap-3"><div className="flex-grow-1"><div className="d-flex align-items-center gap-2"><strong>{item.title}</strong><span className="small text-muted">{item.leave_notification_id}</span>{!item.is_read && <span className="badge bg-primary">New</span>}</div><div className="mt-1">{item.message}</div>        <small className="text-muted">{item.created_at ? `${formatDateTime(item.created_at)} ${getOrganizationTimezoneLabel(parseInstant(item.created_at) || new Date())}` : ""}</small></div><div className="d-flex align-items-start gap-2">{item.permission_request_id && <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => setActiveTab("permissions")}>Review request</button>}{item.attendance_request_id && <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => { sessionStorage.setItem("hrms_open_attendance_request", item.attendance_request_id); onNavigate?.("attendance"); }}>{["hr admin", "administrator"].includes(role) ? "Review & Respond" : "Open Request"}</button>}{item.weekly_off_request_id && ["hr admin", "administrator"].includes(role) && <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => setActiveTab("weekly-off")}>Review Weekly Off</button>}<button type="button" className="btn btn-sm btn-outline-warning" title={item.is_starred ? "Unstar" : "Star"} aria-label={item.is_starred ? "Unstar leave notification" : "Star leave notification"} disabled={processingId === item.leave_notification_id} onClick={() => handleLeaveNotificationAction(item, item.is_starred ? "unstar" : "star")}><i className={`bi ${item.is_starred ? "bi-star-fill" : "bi-star"}`} /></button>{!item.is_read && <button type="button" className="btn btn-sm btn-outline-success" title="Mark as read" aria-label="Mark leave notification as read" disabled={processingId === item.leave_notification_id} onClick={() => handleLeaveNotificationAction(item, "read")}><i className="bi bi-check-lg" /></button>}<button type="button" className="btn btn-sm btn-outline-danger" title="Delete" aria-label="Delete leave notification" disabled={processingId === item.leave_notification_id} onClick={() => handleLeaveNotificationAction(item, "delete")}><i className="bi bi-trash" /></button></div></div></div>)}</div></div></div>
      )}
      {approvalStatus && (
        <div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4" style={{ zIndex: 1090, background: "rgba(15, 23, 42, 0.65)" }} role="dialog" aria-modal="true" aria-label="Approval status">
          <div className="leave-approval-status-dialog bg-white rounded-3 shadow-lg w-100 d-flex flex-column" style={{ maxWidth: "820px", maxHeight: "92dvh", minHeight: 0, overflow: "hidden" }}>
            <div className="d-flex justify-content-between align-items-center border-bottom p-3 p-md-4">
              <div><h5 className="mb-1">Approval Status</h5><small className="text-muted">Request details and approval progress</small></div>
              <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setApprovalStatus(null)} aria-label="Close">Close</button>
            </div>
            <div className="leave-approval-status-body p-3 p-md-4 overflow-auto">
              {approvalStatus.loading || approvalStatusLoading ? <div className="text-center py-5"><div className="spinner-border spinner-border-sm text-primary me-2" role="status" />Loading approval status...</div> : approvalStatus.error ? <div className="alert alert-danger mb-0">{approvalStatus.error}</div> : <>
                <div className="rounded-3 border bg-light p-3 mb-3">
                  <div className="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-2"><strong>Request overview</strong><span className={badgeClass(approvalStatus.status)}>{String(approvalStatus.status || "unknown").replaceAll("_", " ")}</span></div>
                  <div className="row g-3 small">
                    <div className="col-6 col-md-4"><div className="text-muted">Employee</div><strong>{approvalStatus.employee_name || "—"}</strong></div>
                    <div className="col-6 col-md-4"><div className="text-muted">Employee ID</div><strong>{approvalStatus.employee_id || "—"}</strong></div>
                    <div className="col-6 col-md-4"><div className="text-muted">Applied on ({getOrganizationTimezoneLabel()})</div><strong>{formatDateTime(approvalStatus.created_at || approvalStatus.submitted_at || approvalStatus.request_date) || "—"}</strong></div>
                    {["permission", "wfh_late_check_in"].includes(approvalStatus.request_type) ? <>
                      <div className="col-6 col-md-4"><div className="text-muted">{approvalStatus.request_type === "wfh_late_check_in" ? "WFH attendance date" : "Permission date"}</div><strong>{approvalStatus.permission_date ? formatDate(approvalStatus.permission_date) : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">{approvalStatus.request_type === "wfh_late_check_in" ? "Scheduled start time" : "Start time"}</div><strong>{approvalStatus.start_time || "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">End time</div><strong>{approvalStatus.end_time || "—"}</strong></div>
                      {approvalStatus.permission_time_is_past && <div className="col-12"><span className="badge text-bg-warning">Requested permission time has already passed</span></div>}
                      {approvalStatus.late_permission_month_summary && <div className="col-12"><div className="text-muted">Employee's Late Permissions this month</div><LatePermissionCount summary={approvalStatus.late_permission_month_summary} /> <span className="small text-muted">{approvalStatus.late_permission_month_summary.approved} approved · {approvalStatus.late_permission_month_summary.pending} pending · {approvalStatus.late_permission_month_summary.rejected} rejected</span></div>}
                      <div className="col-12"><div className="text-muted">{approvalStatus.request_type === "wfh_late_check_in" ? "Late check-in request details" : "Permission reason"}</div><strong className="text-break">{approvalStatus.reason || "—"}</strong></div>
                    </> : approvalStatus.request_type === "wfh_manual" ? <>
                      <div className="col-6 col-md-4"><div className="text-muted">Manual punch</div><strong>{approvalStatus.purpose === "check_out" ? `Check-Out${approvalStatus.finish_day ? " (finished the day)" : " (break)"}` : "Check-In"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Attendance date</div><strong>{approvalStatus.attendance_date ? formatDate(approvalStatus.attendance_date) : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Recorded time</div><strong>{approvalStatus.event_time || "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Location</div><strong>{approvalStatus.location ? `${approvalStatus.location.distance_meters} m from ${approvalStatus.location.location_name || "the approved place"}` : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Failed face checks before it</div><strong>{approvalStatus.failed_attempt_count ?? "—"}</strong></div>
                      {approvalStatus.decision_remarks && <div className="col-6 col-md-4"><div className="text-muted">Decision remarks</div><strong className="text-break">{approvalStatus.decision_remarks}</strong></div>}
                      <div className="col-12"><div className="text-muted">Employee's reason</div><strong className="text-break">{approvalStatus.reason || "—"}</strong></div>
                    </> : approvalStatus.request_type === "weekly_off" ? <>
                      <div className="col-6 col-md-4"><div className="text-muted">Weekly Off date</div><strong>{approvalStatus.attendance_date ? formatDate(approvalStatus.attendance_date) : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Attendance before request</div><strong>{approvalStatus.original_status || "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Previous Weekly Off</div><strong>{approvalStatus.previous_weekly_off_date ? formatDate(approvalStatus.previous_weekly_off_date) : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Approved on</div><strong>{approvalStatus.approved_at ? `${formatDateTime(approvalStatus.approved_at)} ${getOrganizationTimezoneLabel()}` : "—"}</strong></div>
                      <div className="col-12"><div className="text-muted">Request details</div><strong className="text-break">{approvalStatus.approval_reason || approvalStatus.reason || "—"}</strong></div>
                    </> : <>
                      <div className="col-6 col-md-4"><div className="text-muted">Leave type</div><strong>{approvalStatus.leave_type_name || "Leave"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Duration</div><strong>{approvalStatus.days != null ? `${approvalStatus.days} day(s)${approvalStatus.day_part && approvalStatus.day_part !== "full_day" ? ` · ${{first_half: "First Half", second_half: "Second Half", both_halves: "Both Halves"}[approvalStatus.day_part] || String(approvalStatus.day_part).replaceAll("_", " ")}` : ""}` : approvalStatus.day_part && approvalStatus.day_part !== "full_day" ? (approvalStatus.day_part === "first_half" ? "First Half" : approvalStatus.day_part === "second_half" ? "Second Half" : "Both Halves") : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">From date</div><strong>{approvalStatus.from_date ? formatDate(approvalStatus.from_date) : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">To date</div><strong>{approvalStatus.to_date ? formatDate(approvalStatus.to_date) : "—"}</strong></div>
                      <div className="col-6 col-md-4"><div className="text-muted">Reason</div><strong className="text-break">{approvalStatus.reason || "—"}</strong></div>
                    </>}
                  </div>
                </div>
                <div className="mb-3"><strong>{approvalStatus.request_type === "permission" ? "Permission approval workflow" : approvalStatus.request_type === "wfh_late_check_in" ? "WFH Late Check-In approval workflow" : approvalStatus.request_type === "wfh_manual" ? "Manual WFH attendance approval workflow" : approvalStatus.request_type === "weekly_off" ? "Weekly Off approval workflow" : "Leave approval workflow"}</strong><div className="small text-muted mt-1">Current stage: {approvalStatus.approval_stage === "completed" ? "Completed" : String(approvalStatus.approval_stage || "Not specified").replaceAll("_", " ")}</div>{approvalStatus.routing_problem && !approvalStatus.current_approver_id && <div className="small text-danger mt-1">Awaiting approver assignment: {approvalStatus.routing_problem}</div>}</div>
                <div className="list-group mb-4">{(approvalStatus.approval_chain || []).map((step, index) => { const history = (approvalStatus.approval_history || []).filter((entry) => String(entry.approver_id || "") === String(step.approver_id || "") && entry.stage === step.stage); const current = String(approvalStatus.current_approver_id || "") === String(step.approver_id || "") && !["approved", "rejected", "cancelled"].includes(String(approvalStatus.status || "").toLowerCase()); const action = history[history.length - 1]; return <div className="list-group-item p-3" key={`${step.stage}-${step.approver_id}-${index}`}><div className="d-flex justify-content-between align-items-start gap-2"><div className="d-flex gap-2"><span className="badge rounded-pill bg-secondary">{index + 1}</span><div><strong>{step.approver_name || step.stage}</strong><div className="small text-muted">{step.approver_employee_id ? `Employee ID: ${step.approver_employee_id} · ` : ""}{String(step.stage || "").replaceAll("_", " ")}</div></div></div><span className={`badge ${action?.action === "approved" || action?.action === "forwarded" ? "bg-success" : action?.action?.includes("reject") ? "bg-danger" : current ? "bg-primary" : "bg-secondary"}`}>{action?.action ? String(action.action).replaceAll("_", " ") : current ? "Awaiting approval" : "Pending"}</span></div>{action?.remarks && <div className="small mt-2">Response: {action.remarks}</div>}{action?.at && <div className="small text-muted mt-1">Action date: {formatDateTime(action.at)}</div>}</div>; })}</div>
                {approvalStatus.cancellation && <div className="border rounded-3 p-3 mb-3"><div className="d-flex flex-wrap justify-content-between gap-2"><strong>Cancellation approval</strong><span className={badgeClass(approvalStatus.cancellation.status)}>{String(approvalStatus.cancellation.status || "—").replaceAll("_", " ")}</span></div><div className="small text-muted mt-1">{approvalStatus.cancellation.status === "pending" ? `Currently awaiting ${approvalStatus.cancellation.approver_name || String(approvalStatus.cancellation.approval_stage || "approver").replaceAll("_", " ")}` : "Cancellation workflow status"}</div>{approvalStatus.cancellation.reason && <div className="small mt-2"><strong>Cancellation reason:</strong> {approvalStatus.cancellation.reason}</div>}{(approvalStatus.cancellation.approval_chain || []).length > 0 && <div className="list-group mt-3">{approvalStatus.cancellation.approval_chain.map((step, index) => { const action = (approvalStatus.cancellation.approval_history || []).filter((entry) => String(entry.approver_id || "") === String(step.approver_id || "") && entry.stage === step.stage).slice(-1)[0]; const current = String(approvalStatus.cancellation.approver_id || "") === String(step.approver_id || "") && approvalStatus.cancellation.status === "pending"; return <div className="list-group-item py-2" key={`cancel-${step.stage}-${step.approver_id}-${index}`}><div className="d-flex justify-content-between flex-wrap gap-2"><span><strong>{step.approver_name || step.stage}</strong><span className="small text-muted ms-2">{String(step.stage || "").replaceAll("_", " ")}</span></span><span className={`badge ${action?.action === "approved" || action?.action === "forwarded" ? "bg-success" : action?.action === "rejected" ? "bg-danger" : current ? "bg-primary" : "bg-secondary"}`}>{action?.action ? String(action.action).replaceAll("_", " ") : current ? "Awaiting approval" : "Pending"}</span></div>{action?.remarks && <div className="small mt-1">{action.remarks}</div>}{action?.at && <div className="small text-muted mt-1">{formatDateTime(action.at)}</div>}</div>; })}</div>}{(approvalStatus.cancellation.approval_history || []).length > 0 && <div className="small mt-3"><strong>Cancellation activity</strong>{approvalStatus.cancellation.approval_history.map((entry, index) => <div className="border-bottom py-2" key={`cancel-history-${index}`}><strong>{entry.approver_name || entry.stage || "Approver"}</strong> · {String(entry.action || "updated").replaceAll("_", " ")}{entry.remarks ? ` — ${entry.remarks}` : ""}<div className="text-muted">{entry.at ? formatDateTime(entry.at) : ""}</div></div>)}</div>}</div>}
                {(approvalStatus.approval_history || []).length > 0 && <div><strong>Approval activity</strong><div className="mt-2">{approvalStatus.approval_history.map((entry, index) => <div className="small border-bottom py-2" key={`${entry.stage}-${entry.at}-${index}`}><strong>{entry.approver_name || entry.stage || "Approver"}</strong> · {String(entry.action || "updated").replaceAll("_", " ")}{entry.remarks ? ` — ${entry.remarks}` : ""}<div className="text-muted">{entry.at ? formatDateTime(entry.at) : ""}</div></div>)}</div></div>}
              </>}
            </div>
          </div>
        </div>
      )}
      {documentPreview && (
        <div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4" style={{ zIndex: 1080, background: "rgba(15, 23, 42, 0.72)" }} role="dialog" aria-modal="true" aria-label="Medical supporting document preview">
          <div className="bg-white rounded shadow-lg w-100 d-flex flex-column" style={{ maxWidth: "1100px", height: "min(92vh, 900px)" }}>
            <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 border-bottom p-3">
              <div className="fw-semibold text-break">{documentPreview.name}</div>
              <div className="d-flex gap-2"><button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => { const link = document.createElement("a"); link.href = documentPreview.url; link.download = documentPreview.name; link.click(); }}>Download</button><button type="button" className="btn btn-sm btn-outline-danger" onClick={closeDocumentPreview} aria-label="Close document preview"><i className="bi bi-x-lg" /> Close</button></div>
            </div>
            <div className="flex-grow-1 overflow-auto p-2 p-md-3 text-center">
              {documentPreview.mime === "application/pdf" ? <iframe title={documentPreview.name} src={documentPreview.url} className="w-100 h-100 border rounded" style={{ minHeight: "60vh" }} /> : <img src={documentPreview.url} alt={documentPreview.name} className="img-fluid rounded" style={{ maxHeight: "100%", objectFit: "contain" }} />}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default Leave;

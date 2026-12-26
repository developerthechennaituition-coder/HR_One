import { useEffect, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";

const PAGE_URLS = {
  dashboard: "/dashboard", "company-setup": "/company-setup", "holiday-calendar": "/holiday-calendar",
  employees: "/employees", users: "/users", attendance: "/attendance", "attendance-requests": "/attendance-requests",
  "my-attendance": "/attendance/my-attendance", "wfh-attendance": "/attendance/wfh-attendance", "wfh-live-tracking": "/attendance/wfh-live-tracking", "wfh-settings": "/attendance/wfh-settings",
  "user-attendance": "/attendance/employee-attendance", "essl-setup": "/attendance/essl-setup", attendance: "/attendance/daily-attendance", "attendance-requests": "/attendance/attendance-requests", leave: "/leave",
  "payslip-management": "/payslips", notifications: "/notifications",
  "mobile-releases": "/mobile-releases", "mobile-app-download": "/mobile-app-download",
  "leave-dashboard": "/leave/dashboard", "leave-my-leave": "/leave/my-leave",
  "leave-permissions": "/leave/permissions", "leave-weekly-off": "/leave/weekly-off",
  "leave-approvals": "/leave/approvals", "leave-history": "/leave/history",
  "leave-reports": "/leave/reports", "leave-setup": "/leave/setup",
  "performance-plans": "/performance-plans",
  documents: "/documents",
  "approval-inbox": "/approvals",
  "recruitment-dashboard": "/recruitment/dashboard", "recruitment-jobs": "/recruitment/jobs",
  "recruitment-candidates": "/recruitment/candidates", "recruitment-followups": "/recruitment/follow-ups",
  "recruitment-interviews": "/recruitment/interviews", "my-interviews": "/my-interviews",
  "recruitment-requisitions": "/recruitment/requests", "recruitment-reports": "/recruitment/reports",
  referrals: "/refer", "manpower-requests": "/manpower-requests",
};
const RECRUITMENT_PAGES = [
  "recruitment-dashboard", "recruitment-jobs", "recruitment-interviews", "recruitment-candidates", "recruitment-followups",
  "recruitment-requisitions", "recruitment-reports", "my-interviews", "referrals",
];
const PAYROLL_PAGES = [
  ["payroll-dashboard", "Payroll Dashboard", "speedometer2"],
  ["employee-salary-setup", "Employee Salary Setup", "person-vcard"],
  ["monthly-payroll", "Monthly Payroll", "calendar2-week"],
  ["payslip-management", "Payslip Management", "file-earmark-pdf"],
];

function Sidebar({
  activePage,
  activeLeaveTab = "dashboard",
  onNavigate,
  isMobileOpen = false,
  role = "",
  canManageUsers,
  canManageAttendance,
  canAccessAttendance,
  canAccessAttendanceApprovals = false,
  canAccessLeave,
  canAccessLeaveApprovals = false,
  canManageEmployeeMaster,
  approvalIndicators = {},
  showWfhAttendance = true,
  showWfhLiveTracking = false,
  showPerformancePlans = false,
  showApprovalInbox = false,
  canAccessRecruitment = false,
  showMyInterviews = false,
  showManpowerRequests = false,
}) {
  const normalizedRole = String(role || "").trim().toLowerCase();
  const isHrAdmin = normalizedRole === "hr admin";
  const isAdministrator = normalizedRole === "administrator";
  const showAttendanceApprovals = isHrAdmin || isAdministrator || canAccessAttendanceApprovals || ["reporting manager", "line manager", "hod", "head of department"].includes(normalizedRole);
  const canManageOrganization = isHrAdmin || isAdministrator;
  const canManageUsersForRole = isHrAdmin;
  const [isPayrollOpen, setIsPayrollOpen] = useState(
    ["employee-salary-setup", "payroll-dashboard", "monthly-payroll", "payslip-management"].includes(activePage),
  );
  const attendancePages = [
    "attendance", "attendance-requests", "my-attendance", "wfh-attendance", "wfh-live-tracking", "wfh-settings", "user-attendance", "essl-setup",
  ];
  const [isAttendanceOpen, setIsAttendanceOpen] = useState(attendancePages.includes(activePage));
  const [isOrganizationOpen, setIsOrganizationOpen] = useState(
    ["company-setup", "holiday-calendar"].includes(activePage),
  );
  const [isLeaveOpen, setIsLeaveOpen] = useState(activePage === "leave");
  const mobileApplicationPages = ["mobile-releases", "mobile-app-download"];
  const [isMobileApplicationsOpen, setIsMobileApplicationsOpen] = useState(mobileApplicationPages.includes(activePage));
  const [isRecruitmentOpen, setIsRecruitmentOpen] = useState(RECRUITMENT_PAGES.includes(activePage));

  useEffect(() => {
    if (RECRUITMENT_PAGES.includes(activePage)) setIsRecruitmentOpen(true);
    if (attendancePages.includes(activePage)) {
      setIsAttendanceOpen(true);
    }
    if (activePage === "leave") setIsLeaveOpen(true);
    if (mobileApplicationPages.includes(activePage)) setIsMobileApplicationsOpen(true);
    if (["employee-salary-setup", "payroll-dashboard", "monthly-payroll", "payslip-management"].includes(activePage)) {
      setIsPayrollOpen(true);
    }
    if (["company-setup", "holiday-calendar"].includes(activePage)) {
      setIsOrganizationOpen(true);
    }
  }, [activePage]);

  // Count for the Approval Inbox badge. The notification bell refreshes the
  // approval indicators every few seconds with a new object, so depend on their
  // values, not the object: the badge reloads only when something changed.
  const [inboxCount, setInboxCount] = useState(0);
  const lastInboxFetchRef = useRef(0);
  const indicatorKey = JSON.stringify(approvalIndicators || {});
  useEffect(() => {
    if (!showApprovalInbox) return undefined;
    let cancelled = false;
    const load = async (force = false) => {
      if (!force && Date.now() - lastInboxFetchRef.current < 30000) return;
      lastInboxFetchRef.current = Date.now();
      try {
        const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
        if (!session?.token) return;
        const response = await fetch(`${HRONE_API_BASE}/api/approvals/inbox/summary`, { headers: { Authorization: `Bearer ${session.token}` } });
        if (!response.ok) return;
        const data = await response.json();
        if (!cancelled) setInboxCount(Number(data?.counts?.total || 0));
      } catch {
        // The badge is a convenience; the inbox page shows the real list.
      }
    };
    // Runs on mount and whenever an indicator value really changes.
    load(true);
    // Notification events can come in bursts (e.g. a bulk action); throttle them.
    const onChange = () => load(Date.now() - lastInboxFetchRef.current > 5000);
    window.addEventListener("hrms-notifications-updated", onChange);
    return () => { cancelled = true; window.removeEventListener("hrms-notifications-updated", onChange); };
  }, [showApprovalInbox, indicatorKey]);

  const navigate = (event, page) => {
    event.preventDefault();
    onNavigate(page);
  };

  const item = (page, label, icon, onClick, badge = 0) => {
    const hasNewApproval =
      (page === "leave-approvals" && Boolean(approvalIndicators.leave || approvalIndicators.permission || approvalIndicators.weekly_off)) ||
      (page === "attendance-requests" && Boolean(approvalIndicators.attendance || approvalIndicators.time_adjustment));
    return (
      <a key={page} href={PAGE_URLS[page] || `/${page}`} className={(activePage === page || (page.startsWith("leave-") && activePage === "leave" && activeLeaveTab === page.slice(6))) ? "active" : ""}
        aria-current={(activePage === page || (page.startsWith("leave-") && activePage === "leave" && activeLeaveTab === page.slice(6))) ? "page" : undefined}
        onClick={(event) => onClick ? onClick(event) : navigate(event, page)}>
        <i className={`bi bi-${icon}`} aria-hidden="true" />
        <span>{label}</span>
        {badge > 0 && <span className="badge rounded-pill text-bg-danger ms-auto" aria-label={`${badge} waiting`}>{badge > 99 ? "99+" : badge}</span>}
        {hasNewApproval && <span className="sidebar-new-approval-dot" title="New approval waiting" aria-label="New approval waiting" />}
      </a>
    );
  };

  const payrollPages = isHrAdmin
    ? PAYROLL_PAGES
    : [["payslip-management", "My Payslips", "file-earmark-pdf"]];

  return (
    <aside className={`sidebar${isMobileOpen ? " sidebar-mobile-open" : ""}`} aria-label="Main navigation">
      <div className="sidebar-brand">
        <h4>HRMS</h4>
        <small>Human Resource Management</small>
      </div>
      <nav className="sidebar-menu">
       
        {(canManageUsers || ["hr manager", "employee"].includes(normalizedRole)) && item("dashboard", "Dashboard", "grid-1x2-fill")}
        {showApprovalInbox && item("approval-inbox", "Approval Inbox", "inbox-fill", undefined, inboxCount)}
        {canManageOrganization && (
          <div className="sidebar-group">
            <button type="button" className={`sidebar-parent ${isOrganizationOpen ? "expanded" : ""}`}
              onClick={() => setIsOrganizationOpen((open) => !open)} aria-expanded={isOrganizationOpen}>
              <i className="bi bi-diagram-3" aria-hidden="true" />
              <span>Organization Setup</span>
              <i className={`bi ${isOrganizationOpen ? "bi-chevron-up" : "bi-chevron-down"} sidebar-chevron`} aria-hidden="true" />
            </button>
            {isOrganizationOpen && <div className="sidebar-submenu">
              {item("company-setup", "Company / Legal Entity", "building")}
              {item("holiday-calendar", "Holiday Calendar", "calendar-event")}
            </div>}
          </div>
        )}
        {canManageEmployeeMaster && item("employees", "Employees", "people-fill")}
        {canManageUsersForRole && item("users", "User Management", "person-gear")}
        {true && (
          <div className="sidebar-group sidebar-attendance-group">
            <button type="button"
              className={`sidebar-parent ${isAttendanceOpen ? "expanded" : ""} ${attendancePages.includes(activePage) ? "section-active" : ""}`}
              onClick={() => setIsAttendanceOpen((open) => !open)} aria-expanded={isAttendanceOpen}>
              <i className="bi bi-calendar-check" aria-hidden="true" />
              <span>Attendance</span>
              {Boolean(approvalIndicators.attendance || approvalIndicators.time_adjustment) && <span className="sidebar-new-approval-dot" title="New attendance approval waiting" aria-label="New attendance approval waiting" />}
              <i className={`bi ${isAttendanceOpen ? "bi-chevron-up" : "bi-chevron-down"} sidebar-chevron`} aria-hidden="true" />
            </button>
            {isAttendanceOpen && <div className="sidebar-submenu">
              {canAccessAttendance && item("attendance", (isHrAdmin || isAdministrator) ? "Daily Attendance" : "My Attendance", "calendar-check")}
              {showAttendanceApprovals && item("attendance-requests", "Attendance Requests & Approvals", "clipboard-check")}
              {(isHrAdmin || isAdministrator) && item("my-attendance", "My Attendance", "person-check")}
              {(isHrAdmin || isAdministrator || ["hr manager", "hod", "head of department"].includes(normalizedRole)) && item("user-attendance", "Employee Attendance", "person-lines-fill")}
              {showWfhAttendance && (normalizedRole === "employee" || normalizedRole === "hr manager" || isHrAdmin || isAdministrator) && item("wfh-attendance", "WFH Attendance", "house-check")}
              {showWfhLiveTracking && ((showAttendanceApprovals && normalizedRole !== "hr manager") || ["hr admin", "administrator", "reporting manager", "line manager", "hod", "head of department", "hr manager"].includes(normalizedRole)) && item("wfh-live-tracking", "WFH Live Tracking", "geo-alt-fill")}
              {(isHrAdmin || isAdministrator) && item("wfh-settings", "WFH Settings", "geo-alt")}
              {(isHrAdmin || isAdministrator) && item("essl-setup", "ESSL Attendance Setup", "fingerprint")}
            </div>}
          </div>
        )}
        {canAccessLeave && <div className="sidebar-group sidebar-leave-group">
          <button type="button" className={`sidebar-parent ${isLeaveOpen ? "expanded" : ""} ${activePage === "leave" ? "section-active" : ""}`} onClick={() => setIsLeaveOpen((open) => !open)} aria-expanded={isLeaveOpen}>
            <i className="bi bi-calendar2-check" aria-hidden="true" /><span>Leave</span>
            <i className={`bi ${isLeaveOpen ? "bi-chevron-up" : "bi-chevron-down"} sidebar-chevron`} aria-hidden="true" />
          </button>
          {isLeaveOpen && <div className="sidebar-submenu">
            {item("leave-dashboard", "Leave Management", "grid-1x2")}
            {item("leave-my-leave", "My Leave", "person-check")}
            {item("leave-permissions", "Permission", "clock-history")}
            {item("leave-weekly-off", "Weekly Off", "calendar-week")}
            {canAccessLeaveApprovals && item("leave-approvals", "Approval Queue", "clipboard-check")}
            {canAccessLeaveApprovals && item("leave-history", "Approval History", "clock-history")}
            {(isHrAdmin || isAdministrator || normalizedRole === "hr manager") && item("leave-reports", "Reports", "bar-chart")}
            {(isHrAdmin || isAdministrator) && item("leave-setup", "Leave Setup", "gear")}
          </div>}
        </div>}
        {showPerformancePlans && item("performance-plans", "Performance Plans", "graph-up-arrow")}
        {item("documents", isHrAdmin ? "Documents" : "My Documents", "folder2-open")}
        {canAccessRecruitment && <div className="sidebar-group sidebar-recruitment-group">
          <button type="button" className={`sidebar-parent ${isRecruitmentOpen ? "expanded" : ""} ${RECRUITMENT_PAGES.includes(activePage) ? "section-active" : ""}`}
            onClick={() => setIsRecruitmentOpen((open) => !open)} aria-expanded={isRecruitmentOpen}>
            <i className="bi bi-person-badge" aria-hidden="true" /><span>Recruitment</span>
            <i className={`bi ${isRecruitmentOpen ? "bi-chevron-up" : "bi-chevron-down"} sidebar-chevron`} aria-hidden="true" />
          </button>
          {isRecruitmentOpen && <div className="sidebar-submenu">
            {item("recruitment-dashboard", "Today", "speedometer2")}
            {item("recruitment-jobs", "Jobs & Pipeline", "briefcase")}
            {item("recruitment-interviews", "Interviews", "calendar-week")}
            {(isHrAdmin || isAdministrator) && item("recruitment-candidates", "Candidates", "people")}
            {(isHrAdmin || isAdministrator) && item("recruitment-followups", "Follow-ups", "alarm")}
            {item("recruitment-requisitions", "Manpower Requests", "person-plus")}
            {item("recruitment-reports", "Reports", "bar-chart")}
            {item("my-interviews", "My Interviews", "person-video3")}
            {item("referrals", "Refer a Candidate", "megaphone")}
          </div>}
        </div>}
        {!canAccessRecruitment && showMyInterviews && item("my-interviews", "My Interviews", "person-video3")}
        {!canAccessRecruitment && showManpowerRequests && item("manpower-requests", "Manpower Requests", "person-plus")}
        {!canAccessRecruitment && item("referrals", "Refer a Candidate", "megaphone")}
        <div className="sidebar-group sidebar-payroll-group">
          {isHrAdmin ? (
            <>
              <button type="button"
                className={`sidebar-parent ${isPayrollOpen ? "expanded" : ""} ${payrollPages.some(([page]) => activePage === page) ? "section-active" : ""}`}
                onClick={() => setIsPayrollOpen((open) => !open)} aria-expanded={isPayrollOpen}>
                <i className="bi bi-cash-stack" aria-hidden="true" />
                <span>Payroll</span>
                <i className={`bi ${isPayrollOpen ? "bi-chevron-up" : "bi-chevron-down"} sidebar-chevron`} aria-hidden="true" />
              </button>
              {isPayrollOpen && <div className="sidebar-submenu payroll-submenu">
                {payrollPages.map(([page, label, icon]) => item(page, label, icon))}
              </div>}
            </>
          ) : item("payslip-management", "My Payslips", "file-earmark-pdf")}
        </div>
        {isHrAdmin ? (
          <div className="sidebar-group sidebar-mobile-group">
            <button
              type="button"
              className={`sidebar-parent ${isMobileApplicationsOpen ? "expanded" : ""} ${mobileApplicationPages.includes(activePage) ? "section-active" : ""}`}
              onClick={() => setIsMobileApplicationsOpen((open) => !open)}
              aria-expanded={isMobileApplicationsOpen}
              aria-controls="mobile-applications-submenu"
            >
              <i className="bi bi-phone" aria-hidden="true" />
              <span>Mobile Applications</span>
              <i className={`bi ${isMobileApplicationsOpen ? "bi-chevron-up" : "bi-chevron-down"} sidebar-chevron`} aria-hidden="true" />
            </button>
            {isMobileApplicationsOpen && (
              <div className="sidebar-submenu" id="mobile-applications-submenu">
                {item("mobile-releases", "Mobile App Releases", "phone")}
                {item("mobile-app-download", "Mobile App Download", "download")}
              </div>
            )}
          </div>
        ) : item("mobile-app-download", "Mobile App Download", "download")}
      </nav>
    </aside>
  );
}

export default Sidebar;

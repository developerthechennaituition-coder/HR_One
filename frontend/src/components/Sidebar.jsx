import { useEffect, useState } from "react";

const PAGE_URLS = {
  dashboard: "/dashboard", "company-setup": "/company-setup", "holiday-calendar": "/holiday-calendar",
  employees: "/employees", users: "/users", attendance: "/attendance", "attendance-requests": "/attendance-requests",
  "my-attendance": "/attendance/my-attendance", "wfh-attendance": "/attendance/wfh-attendance", "wfh-settings": "/attendance/wfh-settings",
  "user-attendance": "/attendance/employee-attendance", "essl-setup": "/attendance/essl-setup", attendance: "/attendance/daily-attendance", "attendance-requests": "/attendance/attendance-requests", leave: "/leave",
  "payslip-management": "/payslips", notifications: "/notifications",
  "leave-dashboard": "/leave/dashboard", "leave-my-leave": "/leave/my-leave",
  "leave-permissions": "/leave/permissions", "leave-weekly-off": "/leave/weekly-off",
  "leave-approvals": "/leave/approvals", "leave-history": "/leave/history",
  "leave-reports": "/leave/reports", "leave-setup": "/leave/setup",
  "performance-plans": "/performance-plans",
  documents: "/documents",
};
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
  showPerformancePlans = false,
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
    "attendance", "attendance-requests", "my-attendance", "wfh-attendance", "wfh-settings", "user-attendance", "essl-setup",
  ];
  const [isAttendanceOpen, setIsAttendanceOpen] = useState(attendancePages.includes(activePage));
  const [isOrganizationOpen, setIsOrganizationOpen] = useState(
    ["company-setup", "holiday-calendar"].includes(activePage),
  );
  const [isLeaveOpen, setIsLeaveOpen] = useState(activePage === "leave");

  useEffect(() => {
    if (attendancePages.includes(activePage)) {
      setIsAttendanceOpen(true);
    }
    if (activePage === "leave") setIsLeaveOpen(true);
    if (["employee-salary-setup", "payroll-dashboard", "monthly-payroll", "payslip-management"].includes(activePage)) {
      setIsPayrollOpen(true);
    }
    if (["company-setup", "holiday-calendar"].includes(activePage)) {
      setIsOrganizationOpen(true);
    }
  }, [activePage]);

  const navigate = (event, page) => {
    event.preventDefault();
    onNavigate(page);
  };

  const item = (page, label, icon, onClick) => {
    const hasNewApproval =
      (page === "leave" && Boolean(approvalIndicators.leave || approvalIndicators.permission || approvalIndicators.weekly_off)) ||
      (page === "attendance-requests" && Boolean(approvalIndicators.attendance || approvalIndicators.time_adjustment));
    return (
      <a key={page} href={PAGE_URLS[page] || `/${page}`} className={(activePage === page || (page.startsWith("leave-") && activePage === "leave" && activeLeaveTab === page.slice(6))) ? "active" : ""}
        aria-current={(activePage === page || (page.startsWith("leave-") && activePage === "leave" && activeLeaveTab === page.slice(6))) ? "page" : undefined}
        onClick={(event) => onClick ? onClick(event) : navigate(event, page)}>
        <i className={`bi bi-${icon}`} aria-hidden="true" />
        <span>{label}</span>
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
        {(canManageUsers || normalizedRole === "employee") && item("dashboard", "Dashboard", "grid-1x2-fill")}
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
              {(isHrAdmin || isAdministrator) && item("user-attendance", "Employee Attendance", "person-lines-fill")}
              {(normalizedRole === "employee" || normalizedRole === "hr manager" || isHrAdmin || isAdministrator) && item("wfh-attendance", "WFH Attendance", "house-check")}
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
      </nav>
    </aside>
  );
}

export default Sidebar;

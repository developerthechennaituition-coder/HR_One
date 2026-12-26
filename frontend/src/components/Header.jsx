import { getOrganizationTimezone, getOrganizationTimezoneLabel } from "../services/organizationTime.js";
import { HRONE_API_BASE } from "../config/api.js";
import { useCallback, useEffect, useRef, useState } from "react";
import { logout } from "../logout";
import NotificationBell from "./NotificationBell";
import ProjectGuidance from "./ProjectGuidance";
import { roleLabel } from "../services/roleLabels";

const REPORTING_MANAGER_API =
  HRONE_API_BASE + "/api/reporting-manager";

// Display title for each logical page key used by MainLayout.
const pageTitles = {
  dashboard: "Dashboard",
  "company-setup": "Company / Legal Entity",
  "organization-setup": "Organization Structure",
  "holiday-calendar": "Holiday Calendar",
  employees: "Employee Master",
  users: "User Management",
  profile: "My Profile",
  attendance: "Attendance",
  "wfh-attendance": "WFH Attendance",
  "wfh-live-tracking": "WFH Live Employee Tracking",
  "wfh-settings": "WFH Settings",
  "user-attendance": "Employee Attendance",
  "my-attendance": "My Attendance",
  leave: "Leave Management",

  "employee-details": "Employee Details",
  "change-password": "Change Password",
  "403": "Access Denied",
  "essl-setup": "ESSL Attendance Setup",
  notifications: "Notifications",
  "team-members": "Team Members",
  "team-member-details": "Team Member Details",
  "performance-plans": "Performance Improvement Plans",
  documents: "Documents",
  "payroll-dashboard": "Payroll Dashboard",
  "employee-salary-setup": "Employee Salary Setup",
  "monthly-payroll": "Monthly Payroll",
  "payslip-management": "Payslip Management",
  "mobile-releases": "Mobile App Releases",
  "mobile-app-download": "Mobile App Download",
  "recruitment-dashboard": "Recruitment",
  "recruitment-jobs": "Recruitment · Jobs & Pipeline",
  "recruitment-candidates": "Recruitment · Candidates",
  "recruitment-followups": "Recruitment · Follow-ups",
  "recruitment-interviews": "Recruitment · Interviews",
  "my-interviews": "My Interviews",
  "recruitment-requisitions": "Recruitment · Manpower Requests",
  "recruitment-reports": "Recruitment · Reports",
  "manpower-requests": "Manpower Requests",
  "referrals": "Refer a Candidate"
};

function getSession() {
  try {
    return JSON.parse(
      sessionStorage.getItem("hrms_session") || "null"
    );
  } catch {
    return null;
  }
}

function Header({
  activePage,
  user = {},
  onLogout,
  onNavigate,
  onToggleSidebar,
  isMobileSidebarOpen = false,
  activeLeaveTab = "dashboard",
  onUnreadCountChange,
  onApprovalIndicatorsChange,
  onOpenEmployeeDetails,
}) {
  const [isProfileOpen, setIsProfileOpen] =
    useState(false);
  const [isClockOpen, setIsClockOpen] = useState(false);
  const [unreadNotificationCount, setUnreadNotificationCount] = useState(0);
  const [clockNow, setClockNow] = useState(() => Date.now());
  const [clockOffset, setClockOffset] = useState(0);
  const [clockTimezone, setClockTimezone] = useState(getOrganizationTimezone());
  const [masterReminder, setMasterReminder] = useState(false);
  const [masterReminderModal, setMasterReminderModal] = useState(false);

  const [isReportingManager, setIsReportingManager] =
    useState(false);

  const profileMenuRef = useRef(null);

  const leaveTabTitles = {
    dashboard: "Leave Management", "my-leave": "My Leave", permissions: "Permission",
    "weekly-off": "Weekly Off", approvals: "Approval Queue", history: "Approval History",
    reports: "Leave Reports", setup: "Leave Setup",
  };
  const pageTitle = activePage === "leave"
    ? (leaveTabTitles[activeLeaveTab] || "Leave Management")
    : (pageTitles[activePage] || "Dashboard");

  useEffect(() => {
    const baseTitle = `${pageTitle} | HRMS`;
    document.title = unreadNotificationCount > 0
      ? `(${unreadNotificationCount > 99 ? "99+" : unreadNotificationCount}) ${baseTitle}`
      : baseTitle;
    return () => {
      document.title = "HRMS";
    };
  }, [pageTitle, unreadNotificationCount]);

  const handleUnreadCountChange = useCallback((count) => {
    setUnreadNotificationCount(count);
    onUnreadCountChange?.(count);
  }, [onUnreadCountChange]);

  // The backend is the source of truth for the organization's timezone.
  // Keep the displayed clock synchronized to its epoch time, not the device TZ.
  useEffect(() => {
    let cancelled = false;
    const loadOrganizationClock = async () => {
      try {
        const requestStartedAt = Date.now();
        const response = await fetch(`${HRONE_API_BASE}/api/system/time`, {
          cache: "no-store",
          headers: { Accept: "application/json" },
        });
        if (!response.ok) return;
        const data = await response.json();
        if (cancelled) return;
        if (Number.isFinite(data?.server_time_ms)) {
          const requestMidpoint = (requestStartedAt + Date.now()) / 2;
          setClockOffset(data.server_time_ms - requestMidpoint);
        }
        if (typeof data?.timezone === "string" && data.timezone.trim()) {
          setClockTimezone(data.timezone);
        }
      } catch {
        // Keep the safe India-time fallback if the clock endpoint is offline.
      }
    };
    loadOrganizationClock();
    const syncTimer = window.setInterval(loadOrganizationClock, 5 * 60 * 1000);
    const tickTimer = window.setInterval(() => setClockNow(Date.now()), 1000);
    return () => {
      cancelled = true;
      window.clearInterval(syncTimer);
      window.clearInterval(tickTimer);
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    let delayTimer = null;
    const checkMasterCompletion = async () => {
      const session = getSession();
      const token = session?.token || session?.access_token || session?.user?.token;
      if (!token || !(user?.id || user?._id || user?.user_id)) return;
      try {
        const response = await fetch(`${HRONE_API_BASE}/api/employee-details/me/master-completion`, {
          headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
          cache: "no-store",
        });
        if (!response.ok) return;
        const result = await response.json();
        if (cancelled || result?.complete || !(result?.missing_fields || []).length) return;
        delayTimer = window.setTimeout(() => {
          if (!cancelled) setMasterReminderModal(true);
        }, 5000);
      } catch (error) {
        console.warn("Employee Master completion reminder unavailable:", error);
      }
    };
    checkMasterCompletion();
    return () => { cancelled = true; if (delayTimer) window.clearTimeout(delayTimer); };
  }, [user?.id, user?._id, user?.user_id]);

  const openMasterCompletion = () => {
    setMasterReminderModal(false);
    setMasterReminder(false);
    onOpenEmployeeDetails?.(user?.id || user?._id || user?.user_id);
    window.setTimeout(() => document.getElementById("employee-master-information")?.scrollIntoView({ behavior: "smooth", block: "start" }), 700);
  };

  const organizationNow = new Date(clockNow + clockOffset);
  const clockDate = new Intl.DateTimeFormat("en-IN", {
    timeZone: clockTimezone, weekday: "long", day: "2-digit", month: "long", year: "numeric",
  }).format(organizationNow);
  const clockTime = new Intl.DateTimeFormat("en-IN", {
    timeZone: clockTimezone, hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true,
  }).format(organizationNow);
  const clockZoneLabel = getOrganizationTimezoneLabel(organizationNow);

  // ==========================================================
  // CHECK REPORTING MANAGER STATUS
  // ==========================================================

  useEffect(() => {
    let cancelled = false;

    const checkReportingManager = async () => {
      try {
        const session = getSession();

        if (!session?.token) {
          if (!cancelled) {
            setIsReportingManager(false);
          }
          return;
        }

        const response = await fetch(
          `${REPORTING_MANAGER_API}/me`,
          {
            method: "GET",
            headers: {
              Authorization: `Bearer ${session.token}`,
            },
          }
        );

        if (!response.ok) {
          if (!cancelled) {
            setIsReportingManager(false);
          }
          return;
        }

        const data = await response.json();

        if (!cancelled) {
          setIsReportingManager(
            Boolean(
              data?.is_reporting_manager
            )
          );
        }
      } catch (error) {
        console.error(
          "Reporting Manager status error:",
          error
        );

        if (!cancelled) {
          setIsReportingManager(false);
        }
      }
    };

    checkReportingManager();

    return () => {
      cancelled = true;
    };
  }, [user?.id, user?.employee_id]);

  // ==========================================================
  // CLOSE PROFILE MENU OUTSIDE CLICK
  // ==========================================================

  useEffect(() => {
    const closeProfileMenu = (event) => {
      if (
        !profileMenuRef.current?.contains(
          event.target
        )
      ) {
        setIsProfileOpen(false);
      }
    };

    document.addEventListener(
      "mousedown",
      closeProfileMenu
    );

    return () => {
      document.removeEventListener(
        "mousedown",
        closeProfileMenu
      );
    };
  }, []);

  // ==========================================================
  // PROFILE
  // ==========================================================

  const handleProfileClick = () => {
    window.location.hash = "profile";

    onNavigate("profile");

    setIsProfileOpen(false);
  };

  // ==========================================================
  // TEAM MEMBERS
  // ==========================================================

  const handleTeamMembersClick = () => {
    window.location.hash = "team-members";

    onNavigate("team-members");

    setIsProfileOpen(false);
  };

  return (
    <header className="top-header">

      <div className="header-title-group">
        <button
          type="button"
          className="mobile-menu-toggle"
          aria-label={isMobileSidebarOpen ? "Close navigation menu" : "Open navigation menu"}
          aria-expanded={isMobileSidebarOpen}
          onClick={onToggleSidebar}
        >
          <i className={`bi ${isMobileSidebarOpen ? "bi-x-lg" : "bi-list"}`} aria-hidden="true" />
        </button>
        <h5>{pageTitle}</h5>
      </div>

      {masterReminderModal && (
        <div role="dialog" aria-modal="true" aria-labelledby="master-completion-title" style={{ position: "fixed", inset: 0, zIndex: 3000, background: "rgba(15,23,42,.55)", display: "grid", placeItems: "center", padding: 16 }}>
          <section style={{ width: "min(480px, 100%)", background: "#fff", borderRadius: 16, padding: 24, boxShadow: "0 20px 60px rgba(0,0,0,.25)" }}>
            <h3 id="master-completion-title" style={{ fontSize: 20, fontWeight: 700, marginBottom: 10 }}>Complete Your Employee Master Information</h3>
            <p style={{ color: "#475569", marginBottom: 20 }}>Some personal information is not yet registered. Please complete the blank fields in Employee Details. Once you save a value, only HR Admin can change it.</p>
            <div className="d-flex flex-wrap justify-content-end gap-2">
              <button type="button" className="btn btn-outline-secondary" onClick={() => { setMasterReminderModal(false); setMasterReminder(true); }}>Skip for now</button>
              <button type="button" className="btn btn-primary" onClick={openMasterCompletion}>Go to Employee Details</button>
            </div>
          </section>
        </div>
      )}

      <div className="header-right">

        {masterReminder && (
          <button type="button" className="btn btn-sm btn-warning header-complete-profile" onClick={() => { setMasterReminder(false); setMasterReminderModal(true); }} title="Complete Profile – open Employee Master completion reminder" aria-label="Complete Profile">
            <i className="bi bi-exclamation-circle" aria-hidden="true" />
            <span className="header-complete-profile-label">Complete Profile</span>
          </button>
        )}

        <ProjectGuidance role={user?.role} onNavigate={onNavigate} />

        {/* Notification Bell */}
        <NotificationBell
          user={user}
          onNavigate={onNavigate}
          onUnreadCountChange={handleUnreadCountChange}
          onApprovalIndicatorsChange={onApprovalIndicatorsChange}
        />

        {/* Organization date and time */}
        <div className="organization-clock-wrap">
          <button
            type="button"
            className="organization-clock-trigger"
            aria-label="View current organization date and time"
            aria-expanded={isClockOpen}
            aria-haspopup="dialog"
            title="Current organization date and time"
            onClick={() => setIsClockOpen((open) => !open)}
          >
            <span className="organization-clock-icon" aria-hidden="true">
              <i className="bi bi-calendar2-week" />
              <i className="bi bi-clock-fill" />
            </span>
          </button>
          {isClockOpen && (
            <section className="organization-clock-panel" role="dialog" aria-label="Current organization date and time">
              <div className="d-flex align-items-start justify-content-between gap-3">
                <div>
                  <div className="small text-muted mb-1">Organization date &amp; time</div>
                  <div className="fw-semibold organization-clock-date">{clockDate}</div>
                  <div className="organization-clock-time" aria-live="off">{clockTime}</div>
                  <div className="small text-muted">{clockZoneLabel} · {clockTimezone}</div>
                </div>
                <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setIsClockOpen(false)} aria-label="Close">
                  <i className="bi bi-x-lg" aria-hidden="true" />
                </button>
              </div>
            </section>
          )}
        </div>

        {/* User Profile Menu */}
        <div
          className="user-menu"
          ref={profileMenuRef}
        >
          <button
            type="button"
            className="user-info"
            aria-expanded={isProfileOpen}
            aria-haspopup="menu"
            onClick={() =>
              setIsProfileOpen(
                (isOpen) => !isOpen
              )
            }
          >
            <span className="user-avatar">
              {(user.name || "U")
                .charAt(0)
                .toUpperCase()}
            </span>

            <span>
              <strong>
                {user.name || "User"}
              </strong>

              <small>
                {roleLabel(user.role) || "Unassigned"}
              </small>
            </span>

            <i
              className="bi bi-chevron-down"
              aria-hidden="true"
            />
          </button>

          {isProfileOpen && (
            <div
              className="profile-dropdown"
              role="menu"
            >
              {/* Profile */}
              <button
                type="button"
                className="profile-dropdown-item"
                role="menuitem"
                onClick={handleProfileClick}
              >
                <i
                  className="bi bi-person"
                  aria-hidden="true"
                />

                <span>
                  Profile
                </span>
              </button>

              {/* Team Members */}
              {isReportingManager && (
                <button
                  type="button"
                  className="profile-dropdown-item"
                  role="menuitem"
                  onClick={
                    handleTeamMembersClick
                  }
                >
                  <i
                    className="bi bi-people"
                    aria-hidden="true"
                  />

                  <span>
                    Team Members
                  </span>
                </button>
              )}

              {/* Logout */}
              <button
                type="button"
                className="profile-dropdown-item"
                role="menuitem"
                onClick={() =>
                  logout(onLogout)
                }
              >
                <i
                  className="bi bi-box-arrow-right"
                  aria-hidden="true"
                />

                <span>
                  Logout
                </span>
              </button>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}

export default Header;
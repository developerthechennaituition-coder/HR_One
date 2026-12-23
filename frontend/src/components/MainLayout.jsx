import { HRONE_API_BASE } from "../config/api.js";
import { lazy, Suspense, useEffect, useState } from "react";

import Sidebar from "./Sidebar";
import Header from "./Header";

const CompanySetup = lazy(() => import("../pages/CompanySetup"));
const EmployeeMaster = lazy(() => import("../pages/EmployeeMaster"));
const EmployeeSalarySetup = lazy(() => import("../pages/EmployeeSalarySetup"));
const PayrollWorkspace = lazy(() => import("../pages/PayrollWorkspace"));
const EmployeePayslips = lazy(() => import("../pages/EmployeePayslips"));
const EmployeeDetails = lazy(() => import("../pages/EmployeeDetails"));
const HolidayCalendarSetup = lazy(() => import("../pages/HolidayCalendarSetup"));
const UserManagement = lazy(() => import("../pages/UserManagement"));
const Attendance = lazy(() => import("../pages/Attendance"));
const AttendanceRequestsPage = lazy(() => import("./AttendanceRequestsPage"));
const EmployeeAttendance = lazy(() => import("../pages/EmployeeAttendance"));
const WfhAttendance = lazy(() => import("../pages/WfhAttendance"));
const WfhAdminSettings = lazy(() => import("../pages/WfhAdminSettings"));
const UserAttendance = lazy(() => import("../pages/UserAttendance"));
const EsslSetup = lazy(() => import("../pages/EsslSetup"));
const AccessDenied = lazy(() => import("../pages/AccessDenied"));
const Profile = lazy(() => import("../pages/Profile"));
const ChangePassword = lazy(() => import("../pages/ChangePassword"));
const Leave = lazy(() => import("../pages/Leave"));
const NotificationManagement = lazy(() => import("../pages/NotificationManagement"));
const Dashboard = lazy(() => import("../pages/Dashboard"));

const TeamMembers = lazy(() => import("../pages/TeamMembers"));
const TeamMemberDetails = lazy(() => import("../pages/TeamMemberDetails"));
const PerformancePlans = lazy(() => import("../pages/PerformancePlans"));
const MyDocuments = lazy(() => import("../pages/MyDocuments"));

import { canManageUsers } from "../auth";

const API_BASE_URL = HRONE_API_BASE;

/*
 * =========================================================
 * SESSION HELPERS
 * =========================================================
 */

function getStoredSession() {
  try {
    return JSON.parse(
      sessionStorage.getItem("hrms_session") || "null"
    );
  } catch {
    return null;
  }
}

function getUserId(user) {
  return user?.id || user?._id || null;
}

/*
 * =========================================================
 * INITIAL PAGE
 * =========================================================
 */

const PAGE_PATHS = {
  "dashboard": "/dashboard", "company-setup": "/company-setup", "holiday-calendar": "/holiday-calendar",
  "employees": "/employees", "employee-salary-setup": "/employee-salary-setup", "payroll-dashboard": "/payroll-dashboard",
  "monthly-payroll": "/monthly-payroll", "payslip-management": "/payslips", "employee-details": "/employees/details",
  "users": "/users",
  "my-attendance": "/attendance/my-attendance", "wfh-attendance": "/attendance/wfh-attendance", "wfh-settings": "/attendance/wfh-settings",
  "user-attendance": "/attendance/employee-attendance", "essl-setup": "/attendance/essl-setup", "attendance": "/attendance/daily-attendance", "attendance-requests": "/attendance/attendance-requests", "leave": "/leave",
  "notifications": "/notifications", "profile": "/profile", "change-password": "/change-password",
  "team-members": "/team-members", "team-member-details": "/team-member-details", "403": "/403",
  "performance-plans": "/performance-plans",
  "documents": "/documents",
};

const LEAVE_TABS = new Set(["dashboard", "my-leave", "permissions", "weekly-off", "approvals", "history", "reports", "setup"]);
const LEAVE_TAB_PATHS = {
  dashboard: "dashboard", "my-leave": "my-leave", permissions: "permissions",
  "weekly-off": "weekly-off", approvals: "approvals", history: "history",
  reports: "reports", setup: "setup",
};
const PATH_PAGES = Object.fromEntries(Object.entries(PAGE_PATHS).map(([page, path]) => [path, page]));
const ATTENDANCE_LEGACY_PATHS = {
  "/attendance": "attendance", "/attendance-requests": "attendance-requests",
  "/my-attendance": "my-attendance", "/wfh-attendance": "wfh-attendance",
  "/wfh-settings": "wfh-settings", "/employee-attendance": "user-attendance",
  "/essl-setup": "essl-setup",
};
const ATTENDANCE_ROUTE_PAGES = new Set([
  "attendance", "attendance-requests", "my-attendance", "wfh-attendance",
  "wfh-settings", "user-attendance", "essl-setup",
]);

function getLeaveTabFromLocation() {
  const path = window.location.pathname.replace(/\/+$/, "");
  const match = path.match(/\/leave(?:\/([^/]+))?$/i);
  const legacyTab = new URLSearchParams(window.location.search).get("tab");
  const candidate = match?.[1] || legacyTab || "dashboard";
  return LEAVE_TABS.has(candidate) ? candidate : "dashboard";
}

function getInitialPage() {
  const path = window.location.pathname.replace(/\/+$/, "") || "/";
  if (["/employees/details", "/team-member-details"].includes(path)) {
    const params = new URLSearchParams(window.location.search);
    const legacyEmployeeId = params.get("employee_id");
    if (legacyEmployeeId) {
      sessionStorage.setItem("hrms_selected_employee_user_id", legacyEmployeeId);
      params.delete("employee_id");
      const cleanUrl = `${path}${params.toString() ? `?${params}` : ""}`;
      window.history.replaceState({ ...(window.history.state || {}), itemId: legacyEmployeeId }, "", cleanUrl);
    }
  }
  if (ATTENDANCE_ROUTE_PAGES.has(PATH_PAGES[path])) return PATH_PAGES[path];
  if (ATTENDANCE_LEGACY_PATHS[path]) {
    const page = ATTENDANCE_LEGACY_PATHS[path];
    window.history.replaceState({ ...(window.history.state || {}), page }, "", PAGE_PATHS[page]);
    return page;
  }
  if (/\/leave(?:\/[^/]+)?$/i.test(path)) {
    const tab = getLeaveTabFromLocation();
    const canonical = `/leave/${LEAVE_TAB_PATHS[tab]}`;
    if (window.location.pathname !== canonical || window.location.search) {
      window.history.replaceState({ ...(window.history.state || {}), page: "leave", tab }, "", canonical);
    }
    return "leave";
  }
  if (window.location.hash) {
    const legacy = window.location.hash.slice(1).split("?")[0];
    if (PAGE_PATHS[legacy]) {
      window.history.replaceState(window.history.state, "", `${PAGE_PATHS[legacy]}${window.location.search}`);
      return legacy;
    }
  }
  if (path === "/") return "dashboard";
  if (path === "/employees/details") return "employee-details";
  return PATH_PAGES[path] || "dashboard";
}

/*
 * =========================================================
 * MAIN LAYOUT
 * =========================================================
 */

function MainLayout({ session, onLogout }) {
  const currentUser = session?.user || {};

  const currentUserRole = String(
    currentUser.role || ""
  )
    .trim()
    .toLowerCase();

  /*
   * =======================================================
   * PERMISSIONS
   * =======================================================
   */

  const canManageUsersForSession =
    canManageUsers(currentUser);

  // Organization Setup is restricted to HR Admin and Administrator.
  const canManageOrganization = new Set([
    "hr admin",
    "administrator",
  ]).has(currentUserRole);

  const canManageAttendance = new Set([
    "hr admin",
    "administrator",
  ]).has(currentUserRole);
  const canAccessAttendance =
    canManageAttendance ||
    currentUserRole === "employee" ||
    currentUserRole === "hr manager";

  const canAccessEmployeeMaster =
    currentUserRole === "hr admin";

  const canManageEmployeeMaster =
    currentUserRole === "hr admin";

  const canManageUserManagement =
    currentUserRole === "hr admin";

  const canAccessLeave = new Set([
    "hr admin",
    "administrator",
    "hr manager",
    "employee",
  ]).has(currentUserRole);

  /*
   * =======================================================
   * PAGE STATE
   * =======================================================
   */

  const [isMobileSidebarOpen, setIsMobileSidebarOpen] = useState(false);
  const [approvalIndicators, setApprovalIndicators] = useState({});
  const [leaveTab, setLeaveTab] = useState(() => getLeaveTabFromLocation());

  const [activePage, setActivePage] = useState(() => {
    const initialPage = getInitialPage();
    if (
      currentUserRole !== "hr admin" &&
      ["employee-salary-setup", "payroll-dashboard", "monthly-payroll"].includes(initialPage)
    ) {
      return "payslip-management";
    }
    return initialPage;
  });

  /*
   * Selected employee for:
   *
   * Employee Details
   * Team Member Details
   */
  const [
    selectedEmployeeUserId,
    setSelectedEmployeeUserId,
  ] = useState(() => sessionStorage.getItem("hrms_selected_employee_user_id") || null);

  /*
   * -------------------------------------------------------
   * Employee Details mode
   * -------------------------------------------------------
   *
   * true:
   *   Profile -> Employee Details
   *   Read Only
   *
   * false:
   *   Employee Master -> Employee Details
   *   Editable
   */
  const [
    employeeDetailsReadOnly,
    setEmployeeDetailsReadOnly,
  ] = useState(true);

  /*
   * -------------------------------------------------------
   * Employee Details source
   * -------------------------------------------------------
   *
   * profile
   * employee-master
   *
   * This is kept separately because edit permission
   * and navigation source are two different things.
   */
  const [
    employeeDetailsSource,
    setEmployeeDetailsSource,
  ] = useState("profile");

  /*
   * =======================================================
   * REPORTING MANAGER STATE
   * =======================================================
   */

  const [
    isReportingManager,
    setIsReportingManager,
  ] = useState(false);

  const [
    reportingManagerStatusLoading,
    setReportingManagerStatusLoading,
  ] = useState(true);

  const [
    reportingManagerStatusError,
    setReportingManagerStatusError,
  ] = useState(false);

  /*
   * =======================================================
   * HASH HELPER
   * =======================================================
   */

  const updateHash = (page, itemId = null, replace = false) => {
    const path = PAGE_PATHS[page] || PAGE_PATHS.dashboard;
    if (itemId) sessionStorage.setItem("hrms_selected_employee_user_id", String(itemId));
    else if (page !== "employee-details" && page !== "team-member-details") sessionStorage.removeItem("hrms_selected_employee_user_id");
    const params = new URLSearchParams(window.location.search);
    params.delete("employee_id");
    const query = params.toString();
    const url = `${path}${query ? `?${query}` : ""}`;
    const method = replace ? "replaceState" : "pushState";
    if (`${window.location.pathname}${window.location.search}` !== url) {
      window.history[method]({ page, itemId: itemId || null }, "", url);
    }
  };

  /*
   * =======================================================
   * PERFORMANCE PLANS (PIP) MENU VISIBILITY
   * =======================================================
   */

  const [showPerformancePlans, setShowPerformancePlans] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const token = getStoredSession()?.token;
    if (!token) return undefined;
    fetch(`${API_BASE_URL}/api/pip/context`, {
      headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
    })
      .then((response) => (response.ok ? response.json() : null))
      .then((context) => {
        if (!cancelled && context) {
          setShowPerformancePlans(Boolean(
            context.has_own_pip || context.can_initiate || context.manages_pips || context.is_hr_reviewer,
          ));
        }
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [currentUser?.id, currentUser?._id]);

  /*
   * =======================================================
   * REPORTING MANAGER STATUS
   * =======================================================
   */

  useEffect(() => {
    let cancelled = false;

    async function loadReportingManagerStatus() {
      setReportingManagerStatusLoading(true);
      setReportingManagerStatusError(false);

      try {
        const storedSession = getStoredSession();

        const token =
          session?.token ||
          storedSession?.token;

        if (!token) {
          if (!cancelled) {
            setIsReportingManager(false);
            setReportingManagerStatusLoading(
              false
            );
          }

          return;
        }

        const response = await fetch(
          `${API_BASE_URL}/api/reporting-manager/me`,
          {
            method: "GET",
            headers: {
              Authorization: `Bearer ${token}`,
              Accept: "application/json",
            },
          }
        );

        if (!response.ok) {
          if (!cancelled) {
            setIsReportingManager(false);

            /*
             * 401 / 403 means the user is not allowed
             * to be treated as Reporting Manager.
             */
            if (
              response.status !== 401 &&
              response.status !== 403
            ) {
              setReportingManagerStatusError(
                true
              );
            }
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
          "Failed to load Reporting Manager status:",
          error
        );

        if (!cancelled) {
          setIsReportingManager(false);
          setReportingManagerStatusError(
            true
          );
        }
      } finally {
        if (!cancelled) {
          setReportingManagerStatusLoading(
            false
          );
        }
      }
    }

    loadReportingManagerStatus();

    return () => {
      cancelled = true;
    };
  }, [
    session?.token,
    currentUser?.id,
    currentUser?._id,
  ]);

  /*
   * =======================================================
   * HASH CHANGE
   * =======================================================
   */

  useEffect(() => {
    const handleHistoryChange = () => {
      const page = getInitialPage();
      const urlEmployeeId = window.history.state?.itemId || sessionStorage.getItem("hrms_selected_employee_user_id");
      if (urlEmployeeId) setSelectedEmployeeUserId(urlEmployeeId);

      /*
       * If browser goes directly to:
       *
       * #employee-details
       *
       * without a selected employee,
       * do not show Access Denied.
       *
       * Go safely to Profile.
       */
      const effectiveEmployeeId = urlEmployeeId || selectedEmployeeUserId;
      if (
        page === "employee-details" &&
        !effectiveEmployeeId
      ) {
        setEmployeeDetailsSource("profile");
        setEmployeeDetailsReadOnly(true);

        updateHash("profile");
        setActivePage("profile");

        return;
      }

      /*
       * Team Member Details also requires
       * a selected user.
       */
      if (
        page === "team-member-details" &&
        !effectiveEmployeeId
      ) {
        updateHash("team-members");
        setActivePage("team-members");

        return;
      }

      setActivePage(page);
      if (page === "leave") setLeaveTab(getLeaveTabFromLocation());
    };

    window.addEventListener("popstate", handleHistoryChange);
    return () => window.removeEventListener("popstate", handleHistoryChange);
  }, [selectedEmployeeUserId]);

  /*
   * =======================================================
   * CENTRAL NAVIGATION
   * =======================================================
   */

  const handleNavigate = (
    page,
    itemId = null
  ) => {
    if (typeof page === "string" && page.startsWith("leave-")) {
      if (!canAccessLeave) {
        updateHash("403");
        setActivePage("403");
        return;
      }
      const nextTab = page.slice("leave-".length);
      const safeTab = LEAVE_TABS.has(nextTab) ? nextTab : "dashboard";
      const url = `/leave/${LEAVE_TAB_PATHS[safeTab]}`;
      setLeaveTab(safeTab);
      if (`${window.location.pathname}${window.location.search}` !== url) {
        window.history.pushState({ page: "leave", tab: safeTab }, "", url);
      }
      setActivePage("leave");
      return;
    }
    /*
     * =====================================================
     * TEAM MEMBERS
     * =====================================================
     */

    if (page === "team-members") {
      if (reportingManagerStatusLoading) {
        return;
      }

      if (!isReportingManager) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      /*
       * Clear employee selection because this is
       * a different navigation context.
       */
      setSelectedEmployeeUserId(null);

      updateHash("team-members");
      setActivePage("team-members");

      return;
    }

    /*
     * =====================================================
     * TEAM MEMBER DETAILS
     * =====================================================
     */

    if (page === "team-member-details") {
      if (reportingManagerStatusLoading) {
        return;
      }

      if (
        !isReportingManager ||
        !itemId
      ) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      setSelectedEmployeeUserId(itemId);

      updateHash("team-member-details", itemId);
      setActivePage("team-member-details");

      return;
    }

    /*
     * =====================================================
     * EMPLOYEE DETAILS
     * =====================================================
     *
     * Generic navigation to Employee Details is treated
     * as Profile / Read Only navigation.
     *
     * Employee Master uses openEmployeeDetails()
     * separately and explicitly enables edit mode.
     * =====================================================
     */

    if (page === "employee-details") {
      /*
       * No employee ID means there is no employee
       * to display.
       *
       * Do NOT redirect to Employee Master because that
       * caused Profile navigation to behave incorrectly.
       */
      if (!itemId) {
        setSelectedEmployeeUserId(null);

        setEmployeeDetailsSource("profile");
        setEmployeeDetailsReadOnly(true);

        updateHash("profile");
        setActivePage("profile");

        return;
      }

      /*
       * Generic employee-details navigation:
       *
       * READ ONLY
       */
      setSelectedEmployeeUserId(itemId);

      setEmployeeDetailsSource("profile");
      setEmployeeDetailsReadOnly(true);

      updateHash("employee-details", itemId);
      setActivePage("employee-details");

      return;
    }

    /*
     * =====================================================
     * EMPLOYEE MASTER
     * =====================================================
     */

    if (page === "employees") {
      if (!canAccessEmployeeMaster) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      setSelectedEmployeeUserId(null);

      updateHash("employees");
      setActivePage("employees");

      return;
    }
    /*
     * =====================================================
     * EMPLOYEE SALARY SETUP / PAYROLL
     * =====================================================
     */

    if (page === "employee-salary-setup") {
      if (!canManageEmployeeMaster) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      updateHash("employee-salary-setup");
      setActivePage("employee-salary-setup");
      return;
    }

    if (page === "payslip-management") {
      // HR Admin sees the payroll-wide payslip register; all other roles see
      // only the self-service payslip page, whose API is employee-scoped.
      updateHash(page);
      setActivePage(page);
      return;
    }

    if (["payroll-dashboard", "monthly-payroll"].includes(page)) {
      if (currentUserRole !== "hr admin") { updateHash("403"); setActivePage("403"); return; }
      updateHash(page); setActivePage(page); return;
    }

    /*
     * =====================================================
     * ATTENDANCE
     * =====================================================
     */

    if (page === "attendance-requests") {
      if (!(isReportingManager || currentUserRole === "hr manager" || ["hr admin", "administrator", "line manager", "hod", "head of department"].includes(currentUserRole))) {
        updateHash("403");
        setActivePage("403");
        return;
      }
      updateHash(page);
      setActivePage(page);
      return;
    }

    if (page === "attendance") {
      if (!canAccessAttendance) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      updateHash("attendance");
      setActivePage("attendance");

      return;
    }

    if (page === "my-attendance") {
      if (!new Set(["hr admin", "administrator"]).has(currentUserRole)) {
        updateHash("403");
        setActivePage("403");
        return;
      }
      updateHash("my-attendance");
      setActivePage("my-attendance");
      return;
    }

    if (page === "wfh-attendance") {
      if (!new Set(["employee", "hr admin", "administrator", "hr manager", "manager", "admin", "hr_admin"]).has(currentUserRole)) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      updateHash("wfh-attendance");
      setActivePage("wfh-attendance");
      return;
    }

    if (page === "wfh-settings") {
      if (!canManageAttendance) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      updateHash("wfh-settings");
      setActivePage("wfh-settings");
      return;
    }

    if (page === "user-attendance" || page === "essl-setup") {
      if (!canManageAttendance) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      updateHash(page);
      setActivePage(page);
      return;
    }

    /*
     * =====================================================
     * USER MANAGEMENT
     * =====================================================
     */

    if (page === "users") {
      if (!canManageUserManagement) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      updateHash("users");
      setActivePage("users");

      return;
    }

    /*
     * =====================================================
     * LEAVE
     * =====================================================
     */

    if (page === "leave") {
      if (!canAccessLeave) {
        updateHash("403");
        setActivePage("403");
        return;
      }

      setLeaveTab("dashboard");
      window.history.pushState({ page: "leave", tab: "dashboard" }, "", PAGE_PATHS.leave);
      setActivePage("leave");

      return;
    }

    /*
     * =====================================================
     * PROFILE
     * =====================================================
     */

    if (page === "profile") {
      /*
       * Leaving Employee Details should clear
       * selected employee.
       */
      setSelectedEmployeeUserId(null);

      setEmployeeDetailsSource("profile");
      setEmployeeDetailsReadOnly(true);

      updateHash("profile");
      setActivePage("profile");

      return;
    }

    /*
     * =====================================================
     * CHANGE PASSWORD
     * =====================================================
     */

    if (page === "change-password") {
      updateHash("change-password");
      setActivePage("change-password");

      return;
    }

    /*
     * =====================================================
     * GENERIC / PROTECTED PAGES
     * =====================================================
     */

    const protectedPages = {
      "company-setup": true,
      "holiday-calendar": true,
      "notifications": true,
      "dashboard": true,
      "performance-plans": true,
      "documents": true,
      "403": true,
    };

    if (protectedPages[page]) {
      updateHash(page);
      setActivePage(page);

      return;
    }

    /*
     * =====================================================
     * UNKNOWN PAGE
     * =====================================================
     */

    updateHash("dashboard");
    setActivePage("dashboard");
  };

  /*
   * =======================================================
   * EMPLOYEE MASTER -> EMPLOYEE DETAILS
   * =======================================================
   *
   * This function is intentionally different from
   * handleNavigate("employee-details").
   *
   * Employee Master:
   *     HR Admin
   *     Editable
   *
   * Profile:
   *     Read Only
   * =======================================================
   */

  const openEmployeeDetails = (userId) => {
    if (!userId) {
      console.warn(
        "Employee Details: userId is missing."
      );

      return;
    }

    /*
     * Store selected employee.
     */
    setSelectedEmployeeUserId(userId);

    /*
     * Remember source.
     */
    setEmployeeDetailsSource(
      "employee-master"
    );

    /*
     * IMPORTANT:
     *
     * Employee Master opened this page.
     * Since Employee Master is already protected
     * for HR Admin, make details editable.
     */
    setEmployeeDetailsReadOnly(false);

    updateHash("employee-details", userId);
    setActivePage("employee-details");
  };

  /*
   * =======================================================
   * PROFILE -> EMPLOYEE DETAILS
   * =======================================================
   *
   * This function is provided to Profile.jsx so the
   * Profile page can explicitly open the user's own
   * complete information in READ ONLY mode.
   * =======================================================
   */

  const openProfileEmployeeDetails = (
    userId
  ) => {
    const profileUserId =
      userId ||
      getUserId(currentUser);

    if (!profileUserId) {
      console.warn(
        "Profile Employee Details: userId is missing."
      );

      return;
    }

    setSelectedEmployeeUserId(
      profileUserId
    );

    setEmployeeDetailsSource("profile");

    /*
     * Profile is always read-only.
     *
     * Even if current user is HR Admin,
     * Profile -> Show Full Information should
     * not automatically grant Employee Master edit mode.
     */
    setEmployeeDetailsReadOnly(true);

    updateHash("employee-details", profileUserId);
    setActivePage("employee-details");
  };

  /*
   * =======================================================
   * REPORTING MANAGER DIRECT URL PROTECTION
   * =======================================================
   */

  useEffect(() => {
    if (reportingManagerStatusLoading) {
      return;
    }

    if (
      activePage === "team-members" ||
      activePage ===
        "team-member-details"
    ) {
      if (!isReportingManager) {
        updateHash("403");
        setActivePage("403");
        setSelectedEmployeeUserId(null);
      }
    }
  }, [
    reportingManagerStatusLoading,
    isReportingManager,
    activePage,
  ]);

  /*
   * =======================================================
   * REPORTING MANAGER API ERROR PROTECTION
   * =======================================================
   */

  useEffect(() => {
    if (
      reportingManagerStatusError &&
      (
        activePage === "team-members" ||
        activePage ===
          "team-member-details"
      )
    ) {
      updateHash("403");
      setActivePage("403");
      setSelectedEmployeeUserId(null);
    }
  }, [
    reportingManagerStatusError,
    activePage,
  ]);

  /*
   * =======================================================
   * RENDER PAGE
   * =======================================================
   */

  const renderPage = () => {
    /*
     * =====================================================
     * ACCESS DENIED
     * =====================================================
     */

    if (activePage === "403") {
      return (
        <AccessDenied
          onNavigate={handleNavigate}
        />
      );
    }

    /*
     * =====================================================
     * DASHBOARD
     * =====================================================
     */

    if (activePage === "dashboard") {
      return <Dashboard session={session} user={currentUser} onNavigate={handleNavigate} />;
    }

    /*
     * =====================================================
     * COMPANY SETUP
     * =====================================================
     */

    if (activePage === "company-setup") {
      if (!canManageOrganization) return <AccessDenied onNavigate={handleNavigate} />;
      return <CompanySetup currentUser={currentUser} />;
    }

    /*
     * =====================================================
     * ORGANIZATION SETUP
     * =====================================================
     */

    /*
     * =====================================================
     * HOLIDAY CALENDAR
     * =====================================================
     */

    if (
      activePage ===
      "holiday-calendar"
    ) {
      if (!canManageOrganization) return <AccessDenied onNavigate={handleNavigate} />;
      return (
        <HolidayCalendarSetup currentUser={currentUser} />
      );
    }

    /*
     * =====================================================
     * LEAVE
     * =====================================================
     */

    if (activePage === "leave") {
      if (!canAccessLeave) {
        return (
          <AccessDenied
            onNavigate={handleNavigate}
          />
        );
      }

      return (
        <Leave
          user={currentUser}
          session={session}
          onNavigate={handleNavigate}
          initialTab={leaveTab}
        />
      );
    }

    /*
     * =====================================================
     * NOTIFICATIONS
     * =====================================================
     */

    if (
      activePage ===
      "notifications"
    ) {
      return (
        <NotificationManagement
          user={currentUser}
          session={session}
          onNavigate={handleNavigate}
        />
      );
    }

    /*
     * =====================================================
     * EMPLOYEE MASTER
     * =====================================================
     */

    if (
      activePage ===
      "employees"
    ) {
      if (!canAccessEmployeeMaster) {
        return (
          <AccessDenied
            onNavigate={handleNavigate}
          />
        );
      }

      return (
        <EmployeeMaster
          user={currentUser}
          session={session}
          onNavigate={handleNavigate}

          /*
           * IMPORTANT FIX
           *
           * EmployeeMaster.jsx expects:
           *
           *     onOpenEmployee
           *
           * NOT:
           *
           *     onOpenEmployeeDetails
           */
          onOpenEmployee={
            openEmployeeDetails
          }
        />
      );
    }

    if (activePage === "employee-salary-setup") {
      if (!canManageEmployeeMaster) {
        return <AccessDenied onNavigate={handleNavigate} />;
      }
      return <EmployeeSalarySetup />;
    }

    if (activePage === "payslip-management") {
      if (currentUserRole === "hr admin") {
        return <PayrollWorkspace mode="payslips" onNavigate={handleNavigate} />;
      }
      return <EmployeePayslips session={session} />;
    }

    if (["payroll-dashboard", "monthly-payroll"].includes(activePage)) {
      if (currentUserRole !== "hr admin") return <AccessDenied onNavigate={handleNavigate} />;
      const mode = activePage === "payroll-dashboard" ? "dashboard" : "monthly";
      return <PayrollWorkspace mode={mode} onNavigate={handleNavigate} />;
    }

    /*
     * =====================================================
     * EMPLOYEE DETAILS
     * =====================================================
     */

    if (
      activePage ===
      "employee-details"
    ) {
      /*
       * Employee Details needs a selected employee.
       *
       * Without this ID, do not show a false Access Denied.
       * Redirect to Profile.
       */
      if (!selectedEmployeeUserId) {
        return (
          <AccessDenied
            onNavigate={handleNavigate}
          />
        );
      }

      return (
        <EmployeeDetails
          user={currentUser}
          session={session}

          /*
           * Selected employee
           */
          userId={
            selectedEmployeeUserId
          }

          employeeUserId={
            selectedEmployeeUserId
          }

          /*
           * Profile:
           *     true
           *
           * Employee Master:
           *     false
           */
          readOnly={
            employeeDetailsReadOnly
          }

          /*
           * IMPORTANT FIX
           *
           * EmployeeDetails.jsx has:
           *
           *     canEdit = false
           *
           * as default.
           *
           * Therefore MainLayout MUST explicitly pass
           * canEdit.
           */
          canEdit={
            canManageEmployeeMaster
          }

          /*
           * IMPORTANT:
           *
           * Back button behaviour:
           *
           * Employee Master -> Employees
           * Profile -> Profile
           */
          openedFromEmployeeMaster={
            employeeDetailsSource ===
            "employee-master"
          }

          onNavigate={
            handleNavigate
          }
        />
      );
    }

    /*
     * =====================================================
     * USER MANAGEMENT
     * =====================================================
     */

    if (activePage === "users") {
      if (
        !canManageUserManagement
      ) {
        return (
          <AccessDenied
            onNavigate={handleNavigate}
          />
        );
      }

      return (
        <UserManagement
          user={currentUser}
          session={session}
          onNavigate={handleNavigate}
        />
      );
    }

    /*
     * =====================================================
     * ATTENDANCE
     * =====================================================
     */

    if (activePage === "attendance-requests") {
      if (!(isReportingManager || currentUserRole === "hr manager" || ["hr admin", "administrator", "line manager", "hod", "head of department"].includes(currentUserRole))) return <AccessDenied onNavigate={handleNavigate} />;
      return <div className="container-fluid py-3"><AttendanceRequestsPage /></div>;
    }

    if (
      activePage ===
      "attendance"
    ) {
      if (!canAccessAttendance) {
        return (
          <AccessDenied
            onNavigate={handleNavigate}
          />
        );
      }

      return canManageAttendance ? (
        <Attendance
          user={currentUser}
          session={session}
          onNavigate={handleNavigate}
        />
      ) : (
        <EmployeeAttendance
          session={session}
          onNavigate={handleNavigate}
          isReportingManager={isReportingManager}
        />
      );
    }

    if (activePage === "my-attendance") {
      if (!new Set(["hr admin", "administrator"]).has(currentUserRole)) {
        return <AccessDenied onNavigate={handleNavigate} />;
      }
      return <EmployeeAttendance session={session} onNavigate={handleNavigate} />;
    }

    if (activePage === "wfh-attendance") {
      if (!new Set(["employee", "hr admin", "administrator", "hr manager", "manager", "admin", "hr_admin"]).has(currentUserRole)) {
        return <AccessDenied onNavigate={handleNavigate} />;
      }
      return <WfhAttendance session={session} />;
    }

    if (activePage === "wfh-settings") {
      if (!canManageAttendance) {
        return <AccessDenied onNavigate={handleNavigate} />;
      }
      return <WfhAdminSettings session={session} />;
    }

    if (activePage === "user-attendance") {
      if (!canManageAttendance) {
        return <AccessDenied onNavigate={handleNavigate} />;
      }
      return <UserAttendance session={session} />;
    }

    if (activePage === "essl-setup") {
      if (!canManageAttendance) {
        return <AccessDenied onNavigate={handleNavigate} />;
      }
      return <EsslSetup session={session} />;
    }

    /*
     * =====================================================
     * PROFILE
     * =====================================================
     */

    if (
      activePage ===
      "profile"
    ) {
      return (
        <Profile
          user={currentUser}
          session={session}
          onNavigate={
            handleNavigate
          }

          /*
           * Dedicated Profile -> Employee Details
           * callback.
           *
           * If your Profile.jsx supports this prop,
           * Show Full Information can use it directly.
           */
          onOpenEmployeeDetails={
            openProfileEmployeeDetails
          }
        />
      );
    }

    /*
     * =====================================================
     * CHANGE PASSWORD
     * =====================================================
     */

    if (
      activePage ===
      "change-password"
    ) {
      return (
        <ChangePassword
          user={currentUser}
          session={session}
          onNavigate={
            handleNavigate
          }
        />
      );
    }

    /*
     * =====================================================
     * TEAM MEMBERS
     * =====================================================
     */

    if (
      activePage ===
      "team-members"
    ) {
      if (
        reportingManagerStatusLoading
      ) {
        return (
          <div
            style={{
              minHeight: "300px",
              display: "flex",
              alignItems:
                "center",
              justifyContent:
                "center",
              flexDirection:
                "column",
              gap: "12px",
            }}
          >
            <div
              className="spinner-border"
              role="status"
              aria-hidden="true"
            />

            <div>
              Checking team access...
            </div>
          </div>
        );
      }

      if (
        reportingManagerStatusError ||
        !isReportingManager
      ) {
        return (
          <AccessDenied
            onNavigate={
              handleNavigate
            }
          />
        );
      }

      return (
        <TeamMembers
          user={currentUser}
          session={session}
          onNavigate={
            handleNavigate
          }
        />
      );
    }

    /*
     * =====================================================
     * TEAM MEMBER DETAILS
     * =====================================================
     */

    if (
      activePage ===
      "team-member-details"
    ) {
      if (
        reportingManagerStatusLoading
      ) {
        return (
          <div
            style={{
              minHeight: "300px",
              display: "flex",
              alignItems:
                "center",
              justifyContent:
                "center",
              flexDirection:
                "column",
              gap: "12px",
            }}
          >
            <div
              className="spinner-border"
              role="status"
              aria-hidden="true"
            />

            <div>
              Checking team access...
            </div>
          </div>
        );
      }

      if (
        reportingManagerStatusError ||
        !isReportingManager ||
        !selectedEmployeeUserId
      ) {
        return (
          <AccessDenied
            onNavigate={
              handleNavigate
            }
          />
        );
      }

      return (
        <TeamMemberDetails
          user={currentUser}
          session={session}

          /*
           * Use selected employee ID as
           * Team Member ID.
           */
          memberId={
            selectedEmployeeUserId
          }

          onNavigate={
            handleNavigate
          }
        />
      );
    }

    if (activePage === "performance-plans") {
      return <PerformancePlans />;
    }

    if (activePage === "documents") {
      return <MyDocuments onOpenEmployee={canManageEmployeeMaster ? openEmployeeDetails : undefined} />;
    }

    /*
     * =====================================================
     * FALLBACK
     * =====================================================
     */

    return (
      <div className="dashboard-page">
        <h4>Dashboard</h4>

        <p>
          Welcome{" "}
          <strong>
            {currentUser.name ||
              "User"}
          </strong>
        </p>
      </div>
    );
  };

  /*
   * =======================================================
   * MAIN LAYOUT UI
   * =======================================================
   */

  return (
    <div className={`hrms-layout${isMobileSidebarOpen ? " mobile-sidebar-open" : ""}`}>
      {isMobileSidebarOpen && (
        <button
          type="button"
          className="mobile-sidebar-backdrop"
          aria-label="Close navigation menu"
          onClick={() => setIsMobileSidebarOpen(false)}
        />
      )}
      <Sidebar
        activePage={activePage}
        activeLeaveTab={leaveTab}
        isMobileOpen={isMobileSidebarOpen}
        onNavigate={(page, itemId) => {
          handleNavigate(page, itemId);
          setIsMobileSidebarOpen(false);
        }}
        role={currentUserRole}
        showPerformancePlans={showPerformancePlans || activePage === "performance-plans"}
        canManageUsers={
          canManageUsersForSession
        }
        canManageAttendance={
          canManageAttendance
        }
        canAccessAttendance={canAccessAttendance}
        canAccessAttendanceApprovals={isReportingManager || currentUserRole === "hr manager" || ["line manager", "hod", "head of department"].includes(currentUserRole)}
        canAccessLeave={
          canAccessLeave
        }
        canAccessLeaveApprovals={isReportingManager || currentUserRole === "hr manager" || ["line manager", "hod", "head of department", "hr admin", "administrator"].includes(currentUserRole)}
        canManageEmployeeMaster={
          canManageEmployeeMaster
        }
        approvalIndicators={approvalIndicators}
      />

      <div className="main-area">
        <Header
          activePage={activePage}
          activeLeaveTab={leaveTab}
          user={currentUser}
          session={session}
          onLogout={onLogout}
          onNavigate={handleNavigate}
          onToggleSidebar={() => setIsMobileSidebarOpen((open) => !open)}
          isMobileSidebarOpen={isMobileSidebarOpen}
          onApprovalIndicatorsChange={setApprovalIndicators}
        />

        <main className="main-content">
          <Suspense
            fallback={
              <div
                className="d-flex align-items-center justify-content-center"
                role="status"
                aria-live="polite"
                style={{ minHeight: "240px" }}
              >
                <span className="spinner-border" aria-hidden="true" />
                <span className="visually-hidden">Loading page...</span>
              </div>
            }
          >
            {renderPage()}
          </Suspense>
        </main>
      </div>
    </div>
  );
}

export default MainLayout;

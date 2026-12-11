import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";

const ROLE_GUIDES = {
  employee: {
    title: "Employee User Guide",
    intro: "Use the pages available in your HRMS menu to review attendance, request leave or time changes, and view your own employment information.",
    sections: [
      ["Dashboard", "The Dashboard is your starting page. Use its cards and links to open the corresponding HRMS area. The header shows your current page, notifications, organization date and time, and your profile menu."],
      ["My Attendance", "Open Attendance → My Attendance to review the selected month, attendance totals, daily check-in and check-out details, attendance source, and day status. Use the calendar to select a date and open its detailed breakdown. If an attendance entry is incorrect, use the attendance-request form shown on the page, select the eligible date, explain the correction, and submit it for review. The Status control shows the request and its approval history."],
      ["Check-In / Check-Out Time Adjustment", "Choose an attendance date in the allowed date range and review the original and effective schedule before entering Preferred Check-In, Preferred Check-Out, and a reason of at least five characters. The requested duration must be at least 75% of the effective scheduled duration. If the requested time is shorter, choose whether to work the shortage later or use available saved compensatory time. If it is longer, choose OT, saved compensatory time, or an available adjustment for previously taken compensatory time; a reason is required for additional time. The server validates the schedule and balance when you submit. Review the approver and history using Status."],
      ["Cancellation deadline", "For an approved time adjustment, the deadline is exactly one hour before the approved preferred check-in. My Time Adjustment Requests displays the deadline and explains that it is in IST. The cancellation action is enabled only through that deadline; a submitted cancellation is sent to the original final approver. A pending or approved cancellation cannot be submitted again. The server rechecks the cutoff when the request is sent."],
      ["OT and Compensatory Time", "Open OT/Compensate Time Details to review the current and previous month, OT requested and approved/pending, compensatory time earned or due, available balance, pending verification, settlements, and request statuses. Approved extra time saved as compensatory time remains pending until completed attendance can verify it. Use the completed-work date and Apply Verified Extra Time action to settle eligible time; the result and settlement history show what was applied and what was added to the balance."],
      ["Leave, Permission, and Weekly Off", "Use the Leave menu to review your leave balance and requests, select the leave dates and day part offered by the form, and provide any required reason or supporting information. Permission requests use the displayed date, time range, and reason fields. Weekly Off requests use the available selection and submission controls. Check the request status and approval history before submitting a duplicate. The form and server enforce the applicable balance, date, and policy rules."],
      ["WFH Attendance", "Open WFH Attendance when it is available to your account. Complete the face and location registration required by the page, select an approved WFH preference date when prompted, then use Check In, break, and Check Out controls as they become available. The page explains disabled actions such as a missing preference, an unavailable day, a check-in window that has not opened, or a required late check-in approval. Location, time-window, and attendance checks are validated by the server."],
      ["Payslips, Notifications, and Profile", "My Payslips displays the payslips available to your account. Open Notifications from the bell to review request updates and HR announcements; use the available read, star, delete, or request-review actions. Use the profile menu to open Profile or change your password. A missing page or disabled action means it is not available to your assigned role or current request status."],
      ["Common validation messages", "Check that the date is eligible, required text is present, times are in a valid order, and all required treatment options are selected. Do not retry a submission while it is still processing. If the server reports that a request is no longer eligible, refresh the page and review the current status and policy before submitting again."]
    ]
  },
  "reporting manager": {
    title: "Reporting Manager User Guide",
    intro: "Use the approval pages and employee information available to your account. The application displays only modules assigned to your role and reporting scope.",
    sections: [
      ["Opening assigned work", "Open Attendance Requests & Approvals from the Attendance menu to review requests assigned to you. Use the Status, Department, Employee / ID, and Attendance date filters, then Apply or Reset. Refresh reloads the current results. Request cards show the employee, date, requested and scheduled times, duration difference, treatment, reason, and current status."],
      ["Reviewing an attendance or time adjustment request", "Open Status before deciding to read the full request, prior approvals, remarks, and any OT or compensatory-time details. The employee's preferred check-in and check-out are view-only; approvers must not change them. Approve only after reviewing the request and policy. To reject, enter a clear rejection reason in the required reason field, then choose Reject and confirm. A decision is sent to the next configured approver when one exists."],
      ["OT and compensatory-time review", "Check the employee's selected shortage/additional-time treatment, supporting reason, duration calculation, saved balance or time due, and OT status. Saved extra time is not a completed credit until eligible attendance verifies the work. The detail/status views show planned amounts separately from recorded outcomes."],
      ["Cancellation requests", "Review cancellation requests in the cancellation section, including the original preferred timing, the employee's reason, submission time in IST, and cancellation approval history. The cancellation follows the original request's approval chain and only its original final approver can complete the final decision. Enter a reason when rejecting and confirm the action."],
      ["Team information and notifications", "If Team Members is present in your profile menu, it lists employees in your assigned reporting scope; open an employee to review only the details permitted to your account. The notification bell opens notifications and approval updates. Use the page's Status controls rather than relying only on a notification preview."],
      ["Personal pages and errors", "The header profile menu contains your personal profile options, and My Payslips is available only if it appears in your navigation. If a request is not assigned to you, is already processed, or has stale data, refresh the queue; the server enforces assignment and decision permissions. Leave, WFH, and payroll administration pages are available only when explicitly shown for your account."]
    ]
  },
  "line manager": {
    title: "Line Manager User Guide",
    intro: "Review requests routed to your approval stage and use the on-screen history to make decisions within your assigned scope.",
    sections: [
      ["Attendance Requests & Approvals", "Open the Attendance approval queue to review the requests assigned to you. Filter by status, department, employee / ID, or attendance date. Each request shows the employee, schedule, preferred timings, duration calculation, treatment, reasons, and decision status. Use Refresh after another approver has acted."],
      ["Time adjustment decisions", "Open Status to inspect the complete approval chain and recorded responses. Verify preferred times and reasons against the displayed schedule and policy. The preferred check-in and check-out are view-only and cannot be edited by an approver. Approve or reject only when the request is currently assigned to you; a rejection requires a reason. The server applies the approved adjustment after the configured final approval."],
      ["OT and compensatory time", "Review whether additional time is requested as OT, saved compensatory time, or applied against previous compensatory time. Check planned and recorded durations separately. A saved compensatory credit remains pending until attendance verifies completion; the request status shows the decision and any resulting amounts."],
      ["Cancellation decisions", "A cancellation request is linked to its approved original time adjustment. Review the original timing, the employee's cancellation reason, and prior cancellation responses. The request returns to the original approval chain, and the original final approver makes the final cancellation decision. Enter a reason when rejecting and confirm your response."],
      ["Filters, status, and notifications", "Use Status for the approval history and filters to narrow the queue; Reset clears the filters. Notifications identify updates but do not replace the assigned approval queue. If an item disappears or is no longer actionable, refresh because a prior decision may have changed its status."],
      ["Role access and common errors", "Use only the pages present in your navigation. Team, leave, WFH, and payroll administration options are not implied by an approval role and appear only when separately authorized. An assignment, status, or validation error means the server rejected an action that is no longer available; reload the queue and review the latest history."]
    ]
  },
  hod: {
    title: "HOD User Guide",
    intro: "Review department-related requests that have reached your approval stage. The available pages and employee scope follow your assigned HRMS permissions.",
    sections: [
      ["Attendance approval queue", "Open Attendance Requests & Approvals to review the requests routed to you. Use the available status, department, employee / ID, and attendance-date filters. The queue shows the employee, request date, schedule, preferred times, duration difference, reasons, and current decision state."],
      ["Time adjustment status and decision", "Open Status to read the full approval chain, earlier responses, remarks, and any OT or compensatory-time amounts. Confirm the request is assigned to your stage before responding. Employee-preferred times are view-only. Approve when the request meets policy; rejection requires a reason. A decision does not bypass any remaining approval stage."],
      ["OT, compensatory time, and cancellations", "Review the selected treatment and its duration before deciding. Planned extra time and completed/verified time are distinct statuses. Cancellation requests show the original approval history and the cancellation history. Respond only when the item is assigned to you; the original final approver completes the final cancellation decision."],
      ["Notifications and history", "Use the notification bell to see request updates, then open the approval queue and Status view for the authoritative current state. Refresh a queue if an item has changed or the displayed action is no longer available."],
      ["Role access and common errors", "Use only the modules displayed in your navigation. Employee records, leave, WFH, payroll, and organization settings are not automatically included in HOD access. If an action is rejected as unassigned, already processed, or invalid, refresh and check the approval history; the server enforces your role and workflow stage."]
    ]
  },
  "hr admin": {
    title: "HR Admin User Guide",
    intro: "Manage HR operations using the administrative pages available to your HR Admin account. Employee-impacting actions remain subject to company policy and server-side validation.",
    sections: [
      ["Organization Setup", "Use Company / Legal Entity to maintain the organization records available to HR. Use Holiday Calendar to review and maintain the configured holiday dates. Follow the form's required fields and validation messages; verify the saved list after changes."],
      ["Employees and User Management", "Employees opens the employee master and permitted employee details. User Management is for account access and role administration. Confirm the employee identity and assigned role before saving changes. Only assign access approved by your organization; the application and backend restrict available actions."],
      ["Attendance administration", "Daily Attendance and Employee Attendance provide attendance review for the permitted dates and employees. My Attendance shows your own attendance. Use the available filters, date controls, summaries, and detailed breakdowns to investigate an issue. Attendance correction requests retain their request and approval history; do not overwrite a request decision through an unrelated attendance action."],
      ["Attendance requests and time adjustments", "Open Attendance Requests & Approvals to review assigned attendance and time-adjustment work. Status shows requested and scheduled times, duration calculations, rejection reason, OT/compensatory handling, and approval history. Employee preferred times are view-only in approval actions. The configured approval chain and server determine who may decide."],
      ["OT, compensatory time, and cancellation", "Check the treatment, planned values, approval state, and completed attendance verification separately. For approved time-adjustment cancellations, the employee may request cancellation only until exactly one hour before preferred check-in; the deadline is displayed in IST. The cancellation follows the original approver chain and is not an administrative shortcut around the final approver."],
      ["WFH and ESSL", "WFH Attendance lets permitted administrators review WFH records. WFH Settings maintains the configured options and permissions presented by the page. ESSL Attendance Setup manages the configured attendance integration. Verify device, employee, date, and integration status before saving; review any import or validation error rather than assuming a failed operation succeeded."],
      ["Leave and weekly-off operations", "Leave Management provides the tabs available to HR Admin, including leave requests, permission, weekly-off, approval queue/history, reports, and setup. Review request dates, day parts, available balances, supporting reasons, and prior responses before deciding. Rejections require the on-screen reason where requested. Leave cancellation and balance calculations are controlled by the server and current policy."],
      ["Payroll", "Payroll Dashboard summarizes payroll records. Employee Salary Setup maintains effective-dated salary information. Monthly Payroll lets you select eligible employees, review paid days, loss-of-pay days, and OT amount, then review and calculate payroll. Inspect attendance and salary eligibility before calculation. Monthly payroll records provide the configured approval, processing, and payment-reference actions; verify the final status after each action. Payslip Management provides the available payslip records."],
      ["Notifications, profile, and access errors", "The notification bell shows request updates; open the relevant module to review the complete record and approval history. Use the profile menu for your profile and account actions. If a page or action is unavailable, confirm the signed-in role and current workflow assignment. Server errors and validation messages are authoritative; refresh before retrying to avoid duplicate operations."]
    ]
  },
  administrator: {
    title: "Administrator User Guide",
    intro: "Your Administrator account has a different access scope from HR Admin. Use the application navigation as the source of truth for available administrative pages.",
    sections: [
      ["Organization and attendance", "Use Organization Setup and the attendance pages shown in your navigation to review configured organization records, holidays, daily attendance, and permitted employee attendance details. Each page's filters and form messages describe the scope and required fields."],
      ["Approval queue", "Attendance Requests & Approvals shows requests assigned to your approval scope. Review Status and the approval history before deciding. Preferred employee check-in and check-out times are view-only, and rejection requires the reason requested by the form. Server-side role and assignment checks determine whether a decision can be recorded."],
      ["Leave and notifications", "Use the Leave menu and tabs displayed to your Administrator account to review applicable leave requests, approvals, history, reports, and setup. The notification bell shows updates; review the associated request for its complete status and history."],
      ["Personal payroll and profile", "My Payslips displays only payslips available to your account. Use the profile menu for profile and account options. HR Admin payroll processing, user management, and employee master editing are separate permissions and are not implied by the Administrator label."],
      ["Time adjustment and common errors", "Review OT and compensatory-time amounts in the request Status view. Cancellation deadlines are one hour before preferred check-in and are displayed in IST; only the original final approver completes cancellation. If a request is no longer assigned or actionable, refresh and follow the current approval history."]
    ]
  }
};

const normalizeRole = (role) => String(role || "employee").trim().toLowerCase();
const roleGuide = (role) => {
  const normalized = normalizeRole(role);
  if (["hod", "head of department"].includes(normalized)) return ROLE_GUIDES.hod;
  if (normalized === "hr admin") return ROLE_GUIDES["hr admin"];
  if (normalized === "administrator") return ROLE_GUIDES.administrator;
  return ROLE_GUIDES[normalized] || ROLE_GUIDES.employee;
};

const PAGE_DESCRIPTIONS = {
  "Dashboard": "This is the starting page for the information and shortcuts available to your account.",
  "Company / Legal Entity": "Review or maintain organization records using the fields and validation shown on this page.",
  "Holiday Calendar": "Review the configured holidays and the available calendar management controls.",
  "Employees": "Find employee records and open the employee details permitted to your role.",
  "User Management": "Manage HRMS user accounts and role access within your administrative permissions.",
  "Daily Attendance": "Review daily attendance records and use the available date and employee filters.",
  "My Attendance": "Review your attendance calendar, daily records, correction requests, and time adjustment status.",
  "Employee Attendance": "Review employee attendance and its detailed daily breakdown within your access scope.",
  "Attendance Requests & Approvals": "Review assigned attendance and time-adjustment requests, open Status for the full approval history, and respond only when the request is assigned to you.",
  "WFH Attendance": "Review or record work-from-home attendance using the schedule, face/location, and check-in controls available to you.",
  "WFH Settings": "Review the configured WFH rules and settings available to your administrator role.",
  "ESSL Attendance Setup": "Review the attendance device integration controls and current configuration.",
  "Leave Management": "Review leave information and use the actions available on the selected Leave tab.",
  "My Leave": "Review your leave requests and the available balance, status, and cancellation information.",
  "Permission": "Review permission requests, their date and time range, and any approval controls assigned to you.",
  "Weekly Off": "Review weekly-off selections or requests and their current status.",
  "Approval Queue": "Review requests awaiting your assigned approval and use the required decision controls.",
  "Approval History": "Review previously processed requests and their recorded decisions and remarks.",
  "Reports": "Review the leave reports available to your role and use the provided filters.",
  "Leave Setup": "Review leave configuration controls available to HR administration.",
  "Payroll Dashboard": "Review the payroll summary and shortcuts available to HR Admin.",
  "Employee Salary Setup": "Review effective salary setup and employee eligibility information.",
  "Monthly Payroll": "Review payroll period inputs, eligible employees, calculation, and processing actions.",
  "Payslip Management": "Review the payslip management tools available to HR Admin.",
  "My Payslips": "Open the payslips made available to your own account.",
  "Notifications": "Review request updates and announcements, then open the relevant page for full status and history."
};

function describePage(title, role) {
  const description = PAGE_DESCRIPTIONS[title];
  if (description) return description;
  if (title === "Team Members") return "Review employees in the reporting scope available to your account.";
  if (title === "Profile") return "Open personal profile and account options. Reporting managers may also see Team Members here.";
  if (title === "Organization date and time") return "Open the organization clock to see the current date, time, and configured time zone.";
  if (title === "Open Notifications") return "Open notifications and review updates relevant to your role.";
  return `Open ${title} to review the features and actions available to your ${role || "HRMS"} account.`;
}

export default function ProjectGuidance({ role = "employee", onNavigate }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [tourItems, setTourItems] = useState([]);
  const [tourIndex, setTourIndex] = useState(0);
  const [tourRun, setTourRun] = useState(0);
  const [positionedTourItem, setPositionedTourItem] = useState(null);
  const [tourPosition, setTourPosition] = useState({ top: 16, left: 16 });
  const [guideOpen, setGuideOpen] = useState(false);
  const guide = useMemo(() => roleGuide(role), [role]);
  const activeTourItem = tourItems[tourIndex];
  const navigateRef = useRef(onNavigate);

  const finishTour = () => setTourItems([]);
  const printGuide = () => {
    const previousTitle = document.title;
    document.title = `${normalizeRole(role)} HRMS User Guide`;
    window.print();
    window.setTimeout(() => { document.title = previousTitle; }, 1000);
  };

  const startTour = () => {
    setMenuOpen(false);
    document.querySelectorAll(".sidebar .sidebar-parent[aria-expanded='false']").forEach((button) => button.click());
    const profileTrigger = document.querySelector(".header-right .user-info");
    const wasProfileOpen = profileTrigger?.getAttribute("aria-expanded") === "true";
    if (profileTrigger && !wasProfileOpen) profileTrigger.click();
    window.setTimeout(() => {
      const links = [...document.querySelectorAll(".sidebar a[href]")];
      const uniqueLinks = [...new Map(links.map((element) => [element.getAttribute("href"), element])).values()];
      const pages = uniqueLinks.map((element) => {
        const title = element.innerText?.trim() || element.getAttribute("aria-label") || "Application page";
        return {
          title,
          description: describePage(title, normalizeRole(role)),
          element,
          href: element.getAttribute("href"),
          page: true
        };
      });
      const profilePages = [...document.querySelectorAll(".profile-dropdown [role='menuitem']")]
        .filter((element) => element.innerText?.trim() !== "Logout")
        .map((element) => {
          const title = element.innerText?.trim() || "Profile";
          const navPage = title === "Team Members" ? "team-members" : "profile";
          return {
            title,
            description: describePage(title, normalizeRole(role)),
            element: profileTrigger,
            page: true,
            navPage
          };
        });
      if (profileTrigger && !wasProfileOpen) profileTrigger.click();
      const headerActions = [
        ...document.querySelectorAll(".header-right .notification-btn, .header-right .organization-clock-trigger, .header-right .user-info")
      ].map((element) => {
        const title = element.classList.contains("user-info")
          ? "Profile Menu"
          : element.getAttribute("aria-label") || "Profile";
        const labels = {
          "Open Notifications": "Open notifications and follow request updates for the modules available to your role.",
          "View current organization date and time": "View the organization's current date, time, and configured time zone.",
          "Profile Menu": "Open your personal profile menu. The menu shows only the account actions and team links available to you."
        };
        return {
          title: title === "Open Notifications" ? "Notifications" : title,
          description: labels[title] || describePage(title, normalizeRole(role)),
          element,
          page: title === "Open Notifications",
          navPage: title === "Open Notifications" ? "notifications" : undefined
        };
      });
      const items = [...pages, ...profilePages, ...headerActions];
      if (items.length === 0) {
        window.alert("No navigation pages are available for the current account.");
        return;
      }
      setTourItems(items);
      setTourIndex(0);
      setTourRun((run) => run + 1);
    }, 0);
  };

  useEffect(() => {
    navigateRef.current = onNavigate;
  }, [onNavigate]);

  useEffect(() => {
    if (!activeTourItem) return undefined;
    let disposed = false;
    let currentTarget = null;
    let previousOutline = "";
    let previousOffset = "";
    let attempts = 0;
    let retryTimer;
    let positionTimer;

    const updatePosition = () => {
      if (disposed || !currentTarget?.isConnected) return;
      const rect = currentTarget.getBoundingClientRect();
      const width = Math.min(360, window.innerWidth - 24);
      const estimatedHeight = Math.min(350, Math.max(220, window.innerHeight * 0.48));
      let left = rect.right + 12;
      if (left + width > window.innerWidth - 12) left = rect.left - width - 12;
      let stacked = false;
      if (left < 12 || rect.width + width + 24 > window.innerWidth) {
        left = Math.max(12, Math.min(window.innerWidth - width - 12, rect.left + rect.width / 2 - width / 2));
        stacked = true;
      }
      let top = stacked ? rect.bottom + 12 : rect.top;
      if (top + estimatedHeight > window.innerHeight - 12) {
        top = stacked ? rect.top - estimatedHeight - 12 : rect.bottom - estimatedHeight;
      }
      top = Math.max(12, Math.min(window.innerHeight - estimatedHeight - 12, top));
      setTourPosition({ top, left });
      setPositionedTourItem(activeTourItem);
    };

    const highlight = () => {
      if (disposed) return;
      const pageTarget = activeTourItem.page
        ? document.querySelector(".main-content h1, .main-content h2, .main-content h3, .main-content .card-header")
        : activeTourItem.element;
      if ((!pageTarget || pageTarget.getClientRects().length === 0) && attempts < 20) {
        attempts += 1;
        retryTimer = window.setTimeout(highlight, 100);
        return;
      }
      currentTarget = pageTarget?.getClientRects().length ? pageTarget : activeTourItem.element;
      if (!currentTarget?.isConnected) return;
      previousOutline = currentTarget.style.outline;
      previousOffset = currentTarget.style.outlineOffset;
      currentTarget.style.outline = "3px solid #2563eb";
      currentTarget.style.outlineOffset = "4px";
      currentTarget.scrollIntoView?.({ behavior: "smooth", block: "center", inline: "nearest" });
      updatePosition();
      positionTimer = window.setTimeout(updatePosition, 350);
    };

    if (activeTourItem.page && activeTourItem.navPage) navigateRef.current?.(activeTourItem.navPage);
    else if (activeTourItem.page && activeTourItem.element?.isConnected) activeTourItem.element.click();
    retryTimer = window.setTimeout(highlight, activeTourItem.page ? 120 : 0);
    window.addEventListener("resize", updatePosition);
    window.addEventListener("scroll", updatePosition, true);

    return () => {
      disposed = true;
      window.clearTimeout(retryTimer);
      window.clearTimeout(positionTimer);
      window.removeEventListener("resize", updatePosition);
      window.removeEventListener("scroll", updatePosition, true);
      if (currentTarget?.isConnected) {
        currentTarget.style.outline = previousOutline;
        currentTarget.style.outlineOffset = previousOffset;
      }
    };
  }, [activeTourItem, tourRun]);

  useEffect(() => {
    const onKeyDown = (event) => {
      if (event.key === "Escape") {
        finishTour();
        setGuideOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  return <>
    <div className="position-relative project-guidance">
      <button type="button" className="btn btn-outline-secondary btn-sm" title="Project guidance" aria-label="Project guidance" aria-expanded={menuOpen} onClick={() => setMenuOpen((value) => !value)}>
        <i className="bi bi-compass" aria-hidden="true" />
      </button>
      {menuOpen && <div className="position-absolute end-0 mt-2 bg-white border rounded-3 shadow p-2" style={{ zIndex: 1200, width: 230 }}>
        <button className="btn btn-light text-start w-100 mb-1" type="button" onClick={startTour}><i className="bi bi-signpost-split me-2" />Project Tour</button>
        <button className="btn btn-light text-start w-100" type="button" onClick={() => { setGuideOpen(true); setMenuOpen(false); }}><i className="bi bi-book me-2" />Project User Guide</button>
      </div>}
    </div>
    {activeTourItem && positionedTourItem === activeTourItem && createPortal(<div className="hrms-project-tour" style={{ top: tourPosition.top, left: tourPosition.left, zIndex: 1400 }} role="dialog" aria-modal="false" aria-label="Project tour">
      <div className="d-flex justify-content-between align-items-center gap-2 mb-2"><strong>Project Tour · {tourIndex + 1} of {tourItems.length}</strong><button className="btn btn-sm btn-outline-secondary" onClick={finishTour} type="button" aria-label="Close tour">×</button></div>
      <h6>{activeTourItem.title}</h6><p className="small mb-3">{activeTourItem.description}</p>
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
        <div className="d-flex gap-2"><button className="btn btn-sm btn-outline-secondary" type="button" disabled={tourIndex === 0} onClick={() => setTourIndex((index) => index - 1)}>Previous</button><button className="btn btn-sm btn-primary" type="button" onClick={() => tourIndex + 1 >= tourItems.length ? finishTour() : setTourIndex((index) => index + 1)}>{tourIndex + 1 >= tourItems.length ? "Finish" : "Next"}</button></div>
        <div className="d-flex gap-2"><button className="btn btn-sm btn-outline-secondary" type="button" onClick={() => { setPositionedTourItem(null); setTourIndex(0); setTourRun((run) => run + 1); }}>Restart</button><button className="btn btn-sm btn-link" type="button" onClick={finishTour}>Skip Tour</button></div>
      </div>
    </div>, document.body)}
    {guideOpen && createPortal(<div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4" style={{ zIndex: 1250, background: "rgba(15,23,42,.65)" }} role="dialog" aria-modal="true" aria-label={guide.title}>
      <div className="bg-white rounded-3 shadow-lg w-100 d-flex flex-column" style={{ maxWidth: 850, maxHeight: "94dvh", minHeight: 0 }}>
        <div className="d-flex justify-content-between align-items-center border-bottom p-3 gap-2"><div><h5 className="mb-0">{guide.title}</h5><small className="text-muted">Role-based HRMS guidance</small></div><button className="btn btn-sm btn-outline-secondary" type="button" onClick={() => setGuideOpen(false)}>Close</button></div>
        <div className="p-3 p-md-4 overflow-auto" style={{ minHeight: 0 }}>
          <div className="border-bottom pb-3 mb-3"><div className="small text-primary fw-semibold">HRMS USER MANUAL</div><h2>{guide.title}</h2><p>{guide.intro}</p></div>
          <h6>Table of Contents</h6><ol>{guide.sections.map(([title]) => <li key={title}>{title}</li>)}</ol>
          {guide.sections.map(([title, body], index) => <section className="mb-4" key={title}><h6 className="text-primary">{index + 1}. {title}</h6><p className="mb-0">{body}</p></section>)}
          <p className="small text-muted border-top pt-3">Only the pages and actions permitted by your signed-in role are available. Company policy and server-side validation govern each workflow.</p>
        </div>
        <div className="border-top p-3 d-flex flex-wrap justify-content-end gap-2"><button className="btn btn-outline-secondary" type="button" onClick={printGuide}><i className="bi bi-printer me-1" />Print / Save as PDF</button><button className="btn btn-primary" type="button" onClick={printGuide}><i className="bi bi-download me-1" />Download PDF</button></div>
      </div>
    </div>, document.body)}
    {guideOpen && createPortal(<article className="hrms-guide-print" aria-label={`${guide.title} printable document`}>
      <header className="hrms-guide-cover"><div className="hrms-guide-eyebrow">HRMS · ROLE-BASED USER MANUAL</div><h1>{guide.title}</h1><p>{guide.intro}</p><div className="hrms-guide-role">Role: {normalizeRole(role).toUpperCase()}<br />Prepared for the HRMS pages available to this role</div></header>
      <nav className="hrms-guide-toc" aria-label="Table of contents"><h2>Table of Contents</h2><ol>{guide.sections.map(([title]) => <li key={title}>{title}</li>)}</ol></nav>
      {guide.sections.map(([title, body], index) => <section className="hrms-guide-section" key={title}><h2>{index + 1}. {title}</h2><p>{body}</p></section>)}
      <footer className="hrms-guide-print-footer">Use the pages and actions available to your signed-in account. Company policy and server-side validation govern final decisions.</footer>
    </article>, document.body)}
  </>;
}

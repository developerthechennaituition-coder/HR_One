// Data for the HRMS Map (components/HrmsMap.jsx) and the map sections of the
// HRMS Project Guide. Page keys are the navigation keys used by MainLayout.

export const MAP_PAGE_TITLES = {
  dashboard: "Dashboard", "approval-inbox": "Approval Inbox", notifications: "Notifications",
  "company-setup": "Company / Legal Entity", "holiday-calendar": "Holiday Calendar",
  employees: "Employees", users: "User Management", "team-members": "Team Members", profile: "Profile", "change-password": "Change Password",
  attendance: "Daily Attendance / My Attendance", "my-attendance": "My Attendance", "attendance-requests": "Attendance Requests & Approvals",
  "user-attendance": "Employee Attendance", "essl-setup": "ESSL Attendance Setup",
  "wfh-attendance": "WFH Attendance", "wfh-live-tracking": "WFH Live Tracking", "wfh-settings": "WFH Settings",
  "leave-dashboard": "Leave Management", "leave-my-leave": "My Leave", "leave-permissions": "Permission", "leave-weekly-off": "Weekly Off",
  "leave-approvals": "Approval Queue", "leave-history": "Approval History", "leave-reports": "Leave Reports", "leave-setup": "Leave Setup",
  "performance-plans": "Performance Plans", documents: "Documents / My Documents",
  "recruitment-dashboard": "Recruitment – Today", "recruitment-jobs": "Jobs & Pipeline", "recruitment-interviews": "Interviews",
  "recruitment-candidates": "Candidates", "recruitment-followups": "Follow-ups", "recruitment-requisitions": "Manpower Requests",
  "manpower-requests": "Manpower Requests", "recruitment-reports": "Recruitment Reports", "my-interviews": "My Interviews", referrals: "Refer a Candidate",
  "payroll-dashboard": "Payroll Dashboard", "employee-salary-setup": "Employee Salary Setup", "monthly-payroll": "Monthly Payroll",
  "payslip-management": "Payslip Management / My Payslips",
  "mobile-releases": "Mobile App Releases", "mobile-app-download": "Mobile App Download",
};

export const MAP_MODULES = [
  { key: "home", title: "Home & Approvals", icon: "house-door", tone: "#2563eb", summary: "Start page, one inbox for every approval waiting for you, and notifications.", pages: ["dashboard", "approval-inbox", "notifications"] },
  { key: "organization", title: "Organization Setup", icon: "diagram-3", tone: "#7c3aed", summary: "Company, legal entity and holiday calendar used by attendance, leave and payroll.", pages: ["company-setup", "holiday-calendar"] },
  { key: "people", title: "People & Accounts", icon: "people", tone: "#0891b2", summary: "Employee master, user accounts and roles, your team and your own profile.", pages: ["employees", "users", "team-members", "profile", "change-password"] },
  { key: "attendance", title: "Attendance", icon: "calendar-check", tone: "#059669", summary: "Daily attendance from ESSL devices and WFH, corrections and check-in/check-out time adjustments.", pages: ["attendance", "my-attendance", "attendance-requests", "user-attendance", "essl-setup"] },
  { key: "wfh", title: "Work From Home", icon: "house-check", tone: "#0d9488", summary: "Face + GPS verified WFH check-in/out, live GPS tracking, location incidents and WFH rules.", pages: ["wfh-attendance", "wfh-live-tracking", "wfh-settings"] },
  { key: "leave", title: "Leave", icon: "calendar2-check", tone: "#d97706", summary: "Leave, Permission and Weekly Off requests, approvals, history, reports and policy setup.", pages: ["leave-dashboard", "leave-my-leave", "leave-permissions", "leave-weekly-off", "leave-approvals", "leave-history", "leave-reports", "leave-setup"] },
  { key: "performance", title: "Performance & Documents", icon: "graph-up-arrow", tone: "#db2777", summary: "Performance Improvement Plans and the verified employee document vault.", pages: ["performance-plans", "documents"] },
  { key: "recruitment", title: "Recruitment", icon: "person-badge", tone: "#4f46e5", summary: "Manpower requests, jobs, candidates, interviews, offers and conversion to employee.", pages: ["recruitment-dashboard", "recruitment-jobs", "recruitment-interviews", "recruitment-candidates", "recruitment-followups", "recruitment-requisitions", "manpower-requests", "recruitment-reports", "my-interviews", "referrals"] },
  { key: "payroll", title: "Payroll", icon: "cash-stack", tone: "#16a34a", summary: "Salary setup, monthly payroll calculation and payment, and payslips.", pages: ["payroll-dashboard", "employee-salary-setup", "monthly-payroll", "payslip-management"] },
  { key: "mobile", title: "Mobile App", icon: "phone", tone: "#475569", summary: "Android app download (WFH with background GPS) and app release management.", pages: ["mobile-app-download", "mobile-releases"] },
];

// How work moves between modules. A step with `pages` links to the first page
// the user can open; steps without pages describe what HRMS does by itself.
export const MAP_WORKFLOWS = [
  {
    title: "Leave, Permission and Weekly Off",
    icon: "calendar2-check",
    steps: [
      { label: "Employee applies", detail: "My Leave, Permission or Weekly Off", pages: ["leave-my-leave", "leave-permissions", "leave-weekly-off"] },
      { label: "Reporting Manager", detail: "First approval", pages: ["approval-inbox", "leave-approvals"] },
      { label: "Line Manager / HOD", detail: "Next approver; a missing approver is skipped to the next", pages: ["approval-inbox", "leave-approvals"] },
      { label: "HR Admin", detail: "When no HOD, or as the last step where the policy requires it", pages: ["leave-approvals"] },
      { label: "Attendance & payroll", detail: "Approved time adjusts the schedule and paid days", pages: ["my-attendance", "attendance", "monthly-payroll"] },
    ],
  },
  {
    title: "Attendance correction and time adjustment",
    icon: "clock-history",
    steps: [
      { label: "Employee requests", detail: "Correction or preferred check-in/out on My Attendance", pages: ["my-attendance", "attendance"] },
      { label: "Approvers decide", detail: "Reporting Manager, then Line Manager (final)", pages: ["approval-inbox", "attendance-requests"] },
      { label: "Attendance updated", detail: "Schedule, OT and compensatory time recorded", pages: ["my-attendance", "user-attendance"] },
      { label: "Payroll", detail: "Paid days, LOP and OT feed the monthly run", pages: ["monthly-payroll"] },
    ],
  },
  {
    title: "Work From Home day",
    icon: "house-check",
    steps: [
      { label: "HR Admin enables WFH", detail: "Rules, radius and employees", pages: ["wfh-settings"] },
      { label: "Employee registers", detail: "Face and WFH location, once", pages: ["wfh-attendance"] },
      { label: "Check in / out", detail: "Live face + GPS; breaks as extra sessions", pages: ["wfh-attendance"] },
      { label: "Live tracking", detail: "Managers see GPS status; incidents recorded", pages: ["wfh-live-tracking"] },
      { label: "HR Admin reviews incidents", detail: "Justified / unjustified; attendance never changed automatically", pages: ["wfh-live-tracking"] },
      { label: "Attendance", detail: "WFH sessions appear in attendance", pages: ["my-attendance", "attendance", "user-attendance"] },
    ],
  },
  {
    title: "Monthly payroll",
    icon: "cash-stack",
    steps: [
      { label: "Attendance sources", detail: "ESSL devices, WFH and approved requests", pages: ["essl-setup", "attendance"] },
      { label: "Salary setup", detail: "Effective-dated salary per employee", pages: ["employee-salary-setup"] },
      { label: "Monthly payroll", detail: "Review, calculate, approve, pay", pages: ["monthly-payroll", "payroll-dashboard"] },
      { label: "Payslips", detail: "Employees view and download", pages: ["payslip-management"] },
    ],
  },
  {
    title: "Hiring to onboarding",
    icon: "person-badge",
    steps: [
      { label: "Manpower request", detail: "Optional; HOD then HR", pages: ["recruitment-requisitions", "manpower-requests"] },
      { label: "Job & candidates", detail: "Pipeline, calls, follow-ups, referrals", pages: ["recruitment-jobs", "recruitment-candidates", "referrals"] },
      { label: "Interviews", detail: "Panel gives scorecard feedback", pages: ["recruitment-interviews", "my-interviews"] },
      { label: "HOD final selection", detail: "Only the job's HOD selects", pages: ["recruitment-jobs"] },
      { label: "Offer & pre-boarding", detail: "Offer letter and documents via candidate portal", pages: ["recruitment-candidates"] },
      { label: "Convert to employee", detail: "Creates the user, employee details and salary", pages: ["employees", "documents"] },
    ],
  },
  {
    title: "Performance Improvement Plan",
    icon: "graph-up-arrow",
    steps: [
      { label: "Plan drafted", detail: "30, 60 or 90 days", pages: ["performance-plans"] },
      { label: "HR Admin approves", detail: "The employee's assigned HR Admin", pages: ["performance-plans"] },
      { label: "Employee acknowledges", detail: "Marked not acknowledged after 3 days", pages: ["performance-plans"] },
      { label: "Check-ins & final review", detail: "Close, or extend once", pages: ["performance-plans"] },
    ],
  },
  {
    title: "Employee documents",
    icon: "folder2-open",
    steps: [
      { label: "Upload", detail: "Employee or HR uploads ID, education, bank proof", pages: ["documents"] },
      { label: "HR Admin verifies", detail: "Every upload; not your own", pages: ["documents"] },
      { label: "Verified vault", detail: "Old versions archived, never deleted", pages: ["documents"] },
    ],
  },
];

/** Text version of the map, added to the HRMS Project Guide and its PDF. */
export function buildMapGuideSections(pageOptions) {
  const available = new Map(pageOptions.map((item) => [item.page, item.title]));
  const moduleLines = MAP_MODULES
    .map((module) => {
      const pages = module.pages.filter((page) => available.has(page)).map((page) => available.get(page));
      return pages.length ? `- ${module.title}: ${pages.join(", ")}. ${module.summary}` : null;
    })
    .filter(Boolean);
  if (!moduleLines.length) return [];
  const flows = MAP_WORKFLOWS
    .filter((flow) => flow.steps.some((step) => (step.pages || []).some((page) => available.has(page))))
    .map((flow) => `${flow.title}: ${flow.steps.map((step) => step.label).join(" → ")}.`);
  const sections = [[
    "HRMS Map – modules and pages available to you",
    `The HRMS is organised into modules. These are the modules and pages in your navigation:\n${moduleLines.join("\n")}\n\nOpen the HRMS Map from the compass button in the header to see this map and jump to any page.`,
  ]];
  if (flows.length) {
    sections.push([
      "HRMS Map – how the modules connect",
      `Work moves between modules in these steps. Approvers act only when a request reaches their stage.\n\n${flows.join("\n\n")}`,
    ]);
  }
  return sections;
}

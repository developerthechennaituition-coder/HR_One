import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import HrmsMap from "./HrmsMap.jsx";
import { buildMapGuideSections } from "../services/hrmsMapData.js";
import PdfDocumentViewer from "./PdfDocumentViewer.jsx";
import { getProjectGuidePdf } from "../services/userGuideApi.js";
import WfhGuidanceViewer from "./WfhGuidanceViewer.jsx";
import { savePdfBlob } from "../services/pdfFiles.js";
import { roleLabel as displayRoleLabel } from "../services/roleLabels.js";

const ROLE_GUIDES = {
  employee: {
    title: "Employee – HRMS Project Guide",
    intro: "Use the pages available in your HRMS menu to review attendance, request leave or time changes, and view your own employment information.",
    sections: [
      ["Dashboard", "The Dashboard is your starting page. Use its cards and links to open the corresponding HRMS area. The header shows your current page, notifications, organization date and time, and your profile menu."],
      ["My Attendance", "Open Attendance → My Attendance to review the selected month, attendance totals, daily check-in and check-out details, attendance source, and day status. Use the calendar to select a date and open its detailed breakdown. If an attendance entry is incorrect, use the attendance-request form shown on the page, select the eligible date, explain the correction, and submit it for review. The Status control shows the request and its approval history."],
      ["Check-In / Check-Out Time Adjustment", "Choose an attendance date in the allowed date range and review the original and effective schedule before entering Preferred Check-In, Preferred Check-Out, and a reason of at least five characters. The requested duration must be at least 75% of the effective scheduled duration. If the requested time is shorter, choose whether to work the shortage later or use available saved compensatory time. If it is longer, choose OT, saved compensatory time, or an available adjustment for previously taken compensatory time; a reason is required for additional time. The server validates the schedule and balance when you submit. Review the approver and history using Status."],
      ["Cancellation deadline", "For an approved time adjustment, the deadline is exactly one hour before the approved preferred check-in. My Time Adjustment Requests displays the deadline and explains that it is in IST. The cancellation action is enabled only through that deadline; a submitted cancellation is sent to the original final approver. A pending or approved cancellation cannot be submitted again. The server rechecks the cutoff when the request is sent."],
      ["OT and Compensatory Time", "Open OT/Compensate Time Details to review the current and previous month, OT requested and approved/pending, compensatory time earned or due, available balance, pending verification, settlements, and request statuses. Approved extra time saved as compensatory time remains pending until completed attendance can verify it. Use the completed-work date and Apply Verified Extra Time action to settle eligible time; the result and settlement history show what was applied and what was added to the balance."],
      ["Leave, Permission, and Weekly Off", "Use the Leave menu to review your leave balance and requests, select the leave dates and day part offered by the form, and provide any required reason or supporting information. Permission requests use the displayed date, time range, and reason fields. Weekly Off requests use the available selection and submission controls. Check the request status and approval history before submitting a duplicate. The form and server enforce the applicable balance, date, and policy rules."],
      ["WFH Attendance", "Open WFH Attendance when it is available to your account. Register your face and WFH location once, select a WFH preference date if you are a Hybrid employee who chooses dates, then use Check In and Check Out inside today's window. To take a break, select Check Out and choose Cancel when asked whether you are finishing the day; select Check In again to resume. After the check-in window closes, Check In opens a late check-in permission request. Select Guidance on the page for the complete WFH guide, which you can view and download on the web and in the Android app."],
      ["Payslips, Notifications, and Profile", "My Payslips displays the payslips available to your account. Open Notifications from the bell to review request updates and HR announcements; use the available read, star, delete, or request-review actions. Use the profile menu to open Profile or change your password. A missing page or disabled action means it is not available to your assigned role or current request status."],
      ["Common validation messages", "Check that the date is eligible, required text is present, times are in a valid order, and all required treatment options are selected. Do not retry a submission while it is still processing. If the server reports that a request is no longer eligible, refresh the page and review the current status and policy before submitting again."]
    ]
  },
  "reporting manager": {
    title: "Reporting Manager – HRMS Project Guide",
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
    title: "Line Manager – HRMS Project Guide",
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
    title: "HOD – HRMS Project Guide",
    intro: "Review department-related requests that have reached your approval stage. The available pages and employee scope follow your assigned HRMS permissions.",
    sections: [
      ["Attendance approval queue", "Open Attendance Requests & Approvals to review the requests routed to you. Use the available status, department, employee / ID, and attendance-date filters. The queue shows the employee, request date, schedule, preferred times, duration difference, reasons, and current decision state."],
      ["Time adjustment status and decision", "Open Status to read the full approval chain, earlier responses, remarks, and any OT or compensatory-time amounts. Confirm the request is assigned to your stage before responding. Employee-preferred times are view-only. Approve when the request meets policy; rejection requires a reason. A decision does not bypass any remaining approval stage."],
      ["OT, compensatory time, and cancellations", "Review the selected treatment and its duration before deciding. Planned extra time and completed/verified time are distinct statuses. Cancellation requests show the original approval history and the cancellation history. Respond only when the item is assigned to you; the original final approver completes the final cancellation decision."],
      ["Notifications and history", "Use the notification bell to see request updates, then open the approval queue and Status view for the authoritative current state. Refresh a queue if an item has changed or the displayed action is no longer available."],
      ["Department oversight", "Employee Attendance shows attendance for employees in your scope as read-only; exports stay with HR Admin. WFH Live Tracking shows your team's WFH GPS status and location incidents, where you can view and comment while HR Admin decides. In Recruitment, only the job's HOD makes the final selection. Performance Improvement Plans for your department can be viewed; the assigned HR Admin approves them."],
      ["Role access and common errors", "Use only the modules displayed in your navigation. Employee master records, payroll processing, and organization settings remain with HR Admin. If an action is rejected as unassigned, already processed, or invalid, refresh and check the approval history; the server enforces your role and workflow stage."]
    ]
  },
  "hr admin": {
    title: "HR Admin – HRMS Project Guide",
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
    title: "Administrator – HRMS Project Guide",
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


// Shown first for every role: what the HRMS is and how it is organised.
const PROJECT_OVERVIEW = [
  ["About this HRMS", "This HRMS runs the employee lifecycle in one place: organization setup, employee records and accounts, attendance (ESSL biometric devices and Work From Home), leave, Permission and weekly off, approvals, performance improvement plans, employee documents, recruitment, payroll and payslips. It is available on the web and as an Android app.\n\nEach person sees only the modules allowed for their role and reporting scope. Open the HRMS Map from the compass button in the header to see every module available to you and how they connect."],
  ["Roles in the HRMS", "Employee: records attendance, requests leave, Permission, weekly off and time adjustments, sees own payslips and documents.\n\nReporting Manager and Line Manager: an employee who has team members. Approval items appear in the Approval Inbox and the module queues when a team member's request reaches that stage, including manual WFH check-ins and check-outs.\n\nHOD (Head of Department): approves at the HOD stage, views employee attendance for the department (read-only, no export), and makes the final selection for the department's job candidates.\n\nHR Admin: configures the organization, employees, users, WFH, leave policy and payroll, verifies documents, approves Performance Improvement Plans, decides WFH location incidents, approves WFH face registrations for an employee's second device, and chooses the WFH liveness check (head turn or blink)."],
  ["How approvals work", "Requests move through an approval chain: the Reporting Manager first, then the Line Manager (the Reporting Manager's manager), with the HOD and then the assigned HR Admin taking the step when an approver is missing. A request is never held because an approver is missing; it moves to the next valid approver.\n\nOnly the person assigned to the current stage can approve or reject, and rejection needs a reason. Open Status on any request to see the chain, decisions and remarks. Notifications tell you about changes; the request's Status is the authoritative record."],
  ["Web and mobile app", "Use the HRMS website on a computer or phone browser, or install the HRMS Android app from Mobile App Download. The app is recommended for WFH because it uses the phone's GPS and can keep WFH GPS tracking running in the background. When a new app version is published, a banner asks you to update.\n\nGuide PDFs can be viewed inside the app, downloaded to Documents/HRMS on the phone, or opened in another app with Open / Share. Payslip downloads go to the same folder."],
];

// Added for employees who also approve requests for their team.
const TEAM_APPROVER_SECTIONS = [
  ["If you approve requests for your team", "When you are someone's Reporting Manager or Line Manager, their requests appear in the Approval Inbox and in Attendance Requests & Approvals or the Leave Approval Queue. Open Status to read the request, the schedule or balance, the reason and earlier decisions. Approve, or reject with a reason, only while the request is assigned to your stage. The employee's preferred check-in and check-out times are view-only for approvers."],
];

const TIME_ADJUSTMENT_GUIDE = [
  "Purpose and where to find it: Open My Attendance and locate the card titled Request Check-In / Check-Out Time Adjustment. This request asks to use preferred working times for a future attendance date. It does not let an approver edit the employee's preferred times.",
  "Choose an eligible date: The date field allows today through the next 7 calendar days. A date earlier than today or later than that range is rejected. A month whose payroll status is approved, processed or paid is locked. An approved full-day leave prevents a request. Approved first-half or second-half leave changes the effective working boundary; approved Permission intervals can also change the effective schedule.",
  "Review the schedule fields: Original Scheduled Check-In and Original Scheduled Check-Out show the base schedule. Effective Check-In and Effective Check-Out show the schedule after applicable approved leave and Permission adjustments. Effective working duration is the duration used for validation. Do not assume the elapsed clock interval equals payable working duration; use the duration displayed by HRMS.",
  "Enter preferred times: Fill Preferred Check-In and Preferred Check-Out. Preferred Check-Out must be later than Preferred Check-In on the same day. The preferred check-in may move no more than 25% of the effective scheduled duration earlier or later, subject to approved leave boundaries. The requested working duration must be at least 75% of the effective scheduled duration. For today's date, both preferred times must still be in the future when submitted.",
  "Understand the duration comparison: HRMS compares Preferred Working Duration with Effective Working Duration. A negative difference is a shortfall; a positive difference is additional working time; zero means the durations match and no time-treatment option is needed. The 75% minimum is calculated using the effective scheduled duration and rounded up to a whole minute.",
  "If there is a shortfall: Choose one of the options shown by the form. 'Compensate the shortfall through Permission time' records the shortfall as outstanding Permission time, which can be cleared through a future approved additional-work adjustment. 'Adjust using previously earned extra working time' deducts the available earned compensatory balance; any amount not covered is recorded as Permission time due. The form disables the saved-time option when no compensatory balance is available.",
  "If there is additional working time: Choose 'Request Overtime (OT)' to send the full additional duration for OT processing; 'Adjust Against Previously Taken Permission' to apply eligible previously taken Permission time oldest-first; or 'Save as Compensatory Permission Credit' to hold the additional time pending completed-attendance verification. If a Permission adjustment does not cover the full additional duration, select exactly one overflow option: OT for the remainder or save the remainder as Compensatory Permission Credit. Provide the separate explanation requested for additional working time.",
  "Reason fields: Reason for Time Adjustment is required and must contain at least 5 characters. When additional working time is requested, Why is this additional time required? is also required and must contain at least 5 characters. The backend limits each reason to 1,000 characters.",
  "Submit and approval sequence: Select Submit Request and confirm the submission. HRMS routes the request first to the employee's assigned Reporting Manager and then to that Reporting Manager's distinct Line Manager. Both approvals are required. The Reporting Manager's approval advances the request; it does not by itself apply the schedule. The Line Manager is the final approver. A rejection stops the chain and records the rejection decision and reason.",
  "Approver responsibilities: Approvers should open Status, compare the original/effective schedule with the preferred times, review the duration difference and selected treatment, and read the employee's reason. Preferred times are read-only to approvers. They may approve or reject only when the request is assigned to their current approval stage; rejection requires a reason. The backend verifies the assignment and current request status.",
  "Status and request history: My Time Adjustment Requests lists submitted requests, requested times, duration and current status. Open the request's Status/history view to review the approval chain, the decisions already recorded, approver details, remarks, treatment and resulting balances. Pending means a decision is still due; approved means both required approval stages have completed; rejected means an approver declined the request. Always use the latest server status rather than relying only on a notification.",
  "OT and compensatory-time details: The OT/Compensate Time Details view summarizes current and previous month information, OT requested and approved/pending, compensatory time earned or due, available balances, pending verification and settlements. A saved additional-work credit is not immediately available: the system waits for completed attendance and verifies the extra work. Eligible verified extra time can be applied using the completed-work date and Apply Verified Extra Time action. The system prevents applying the same work date twice and checks payroll locks.",
  "Cancellation of an approved adjustment: The employee may request cancellation of an approved adjustment only until the displayed cutoff, which is exactly one hour before the approved preferred check-in and is shown in company time (IST in this project). A cancellation request is routed to the original final approver. It is a separate request and decision, not a reversal performed merely by closing the original request. A pending or already approved cancellation cannot be submitted again. The backend rechecks the cutoff when the cancellation is submitted.",
  "Common validation messages: If the form says the schedule is missing, ask HR to configure the employee's effective working schedule. If a date is outside the allowed range, choose today or one of the next 7 calendar days. If a payroll lock exists, use the permitted HR payroll correction process rather than this request. If the requested duration is below 75%, adjust the preferred times. If a leave boundary is crossed, respect the remaining working half. If a balance changed or a request is no longer pending, refresh and review the latest status before trying again."
];

const normalizeRole = (role) => String(role || "employee").trim().toLowerCase();
const roleGuide = (role) => {
  const normalized = normalizeRole(role);
  // "HR Manager" is the stored value for the HOD role (see services/roleLabels.js).
  if (["hod", "head of department", "hr manager", "hr_manager", "manager"].includes(normalized)) return ROLE_GUIDES.hod;
  if (["hr admin", "hr_admin", "super admin", "admin"].includes(normalized)) return ROLE_GUIDES["hr admin"];
  if (normalized === "administrator") return ROLE_GUIDES.administrator;
  if (ROLE_GUIDES[normalized]) return ROLE_GUIDES[normalized];
  const roleTitle = normalized.replace(/\b\w/g, (character) => character.toUpperCase());
  return {
    title: `${roleTitle || "HRMS"} – HRMS Project Guide`,
    intro: `This guide covers the HRMS pages and actions available to your ${roleTitle || "signed-in"} account. Use the page-by-page instructions below and follow the permissions shown in the application.`,
    sections: []
  };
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


const PAGE_TOUR_DETAILS = {
  dashboard: "Use the dashboard as your starting point. Review the summary cards and shortcuts available to your role, then open the related module to see the underlying records. Notifications and profile options remain available from the application header.",
  "company-setup": "Use Company / Legal Entity to review and maintain organization records available to HR administration. Open the relevant record, check required details and validation messages, save the change, then confirm the updated information is displayed.",
  "holiday-calendar": "Use Holiday Calendar to review configured holidays and the calendar year. Authorized users can maintain the available holiday entries; check the selected year and saved calendar after making a change.",
  employees: "Use Employees to find employee master records and open the employee details permitted to your role. Search or filter the list, select the correct employee, review the details, and use only the edit actions enabled for your access.",
  users: "Use User Management to review HRMS user accounts and their assigned access. Confirm the person's identity and role before changing account information; saved access changes affect which pages and actions the user can access.",
  attendance: "Use Daily Attendance to review attendance records for the selected date or period. Apply the available employee, department, date, or status filters, inspect the daily results and details, and use authorized correction or export actions only where provided.",
  "attendance-requests": "Use Attendance Requests & Approvals to review work assigned to your approval stage. Filter the queue, open Status to inspect the request and earlier decisions, then approve or reject only when the item is currently assigned to you. A decision updates the approval history and may move the request to the next approver.",
  "my-attendance": "Use My Attendance to review your attendance calendar, daily check-in/check-out details, summaries, and submitted requests. Select a date to inspect its breakdown. Use the available attendance correction or Check-In / Check-Out Time Adjustment form when a request is needed, then follow Status and request history for the result.",
  "user-attendance": "Use Employee Attendance to review employee attendance within your permitted scope. Select the reporting period and available employee or department filters, inspect daily attendance and working/break intervals, and use the export action to download the displayed report.",
  "wfh-attendance": "Use WFH Attendance to record work-from-home attendance. Register your face and WFH location once, then check in and out inside today's window with a live face and GPS check. Breaks are taken by checking out and checking in again. Select Guidance for the full WFH guide as a PDF you can view or download.",
  "wfh-settings": "Use WFH Settings to review the configured work-from-home rules, permission duration, and guidance available to administrators. Check the setting values before saving and verify the saved configuration and confirmation message.",
  "wfh-live-tracking": "Use WFH Live Tracking to see the GPS status of WFH employees in your scope: inside or outside the approved location, GPS unavailable or tracking stopped, with battery and last contact. The Incidents tab lists location incidents (HR Admin decides; managers can view and comment) and the Compliance tab shows daily inside/outside figures for information only.",
  "approval-inbox": "Use Approval Inbox to see every request waiting for your decision in one list: attendance, leave, Permission, time adjustment and weekly off. Filter by type, open a request to review it, and approve or reject it while it is assigned to your stage.",
  "performance-plans": "Use Performance Plans to manage Performance Improvement Plans of 30, 60 or 90 days. Plans go to the employee's assigned HR Admin for approval; the employee acknowledges, check-ins are recorded, and HR Admin closes or extends the plan once at the final review.",
  documents: "Use Documents to keep ID proofs, education and experience certificates and bank proof. Every upload is verified by HR Admin; verified documents are never deleted and ID numbers are stored masked.",
  "recruitment-dashboard": "Recruitment Today shows the calls, follow-ups and interviews that need attention today across your jobs.",
  "recruitment-jobs": "Use Jobs & Pipeline to open jobs and move candidates through the hiring stages. The job's HOD makes the final selection; offer, acceptance and joining are set by the offer workflow.",
  "recruitment-interviews": "Use Interviews to schedule interview rounds and panels for each job and review scorecard feedback. Passing the last round sends the candidate to the HR round and then to the HOD's decision.",
  "recruitment-candidates": "Use Candidates to manage the candidate database: add or import candidates, offers and pre-boarding documents, and convert a joined candidate into an employee.",
  "recruitment-followups": "Use Follow-ups to see candidate calls and reminders that are due, and record the outcome of each follow-up.",
  "recruitment-requisitions": "Use Manpower Requests to ask for a new position. Requests go to the HOD and then HR, and HR can convert an approved request into a job. A request is optional for opening a job.",
  "manpower-requests": "Use Manpower Requests to ask for a new position. Requests go to the HOD and then HR, and HR can convert an approved request into a job.",
  "recruitment-reports": "Use Recruitment Reports to review hiring funnel figures for applications created in the selected date range.",
  "my-interviews": "Use My Interviews to see interviews where you are on the panel: Upcoming, Feedback due and Past. Open Give feedback to score the round against its scorecard criteria.",
  referrals: "Use Refer a Candidate to refer someone for an open position and follow your referrals under My referrals.",
  "mobile-releases": "Use Mobile App Releases to publish a new Android app version and choose the current release. Each new upload must have a higher Android version code so installed apps can update.",
  "mobile-app-download": "Use Mobile App Download to install the HRMS Android app. The app is recommended for WFH because it uses the phone's GPS and keeps tracking in the background.",
  "essl-setup": "Use ESSL Attendance Setup to review the attendance-device integration configuration. Check the device details and connection or download settings shown by the page, save only verified configuration, and review the displayed status or error after the action.",
  "leave-dashboard": "Use Leave Management to open the leave module's dashboard and navigate its available leave, permission, weekly-off, approval, history, report, and setup areas. Choose the relevant section and confirm the selected tab before taking an action.",
  "leave-my-leave": "Use My Leave to review your leave balance and requests. Start a new request using the available date and day-part controls, provide the required reason or supporting details, submit it, and track the approval status and history before making another request.",
  "leave-permissions": "Use Permission to review or submit permission-time requests. Select the date and permitted time range, enter the reason requested by the form, submit the request, and follow its status and approval history for the decision.",
  "leave-weekly-off": "Use Weekly Off to review or submit weekly-off selections or requests shown for your account. Follow the available selection and date controls, submit the request, and check its current status and approval history.",
  "leave-approvals": "Use Approval Queue to review leave, permission, and weekly-off items assigned to your approval stage. Open each request, check dates, balances or time range, reason, and prior decisions, then record the available approve/reject decision. The next approver and notifications follow the configured workflow.",
  "leave-history": "Use Approval History to review previously processed leave-related requests. Search or filter the available records, open the request details, and read the recorded decisions, approver information, timestamps, and remarks.",
  "leave-reports": "Use Leave Reports to review leave information for the reporting scope available to your role. Select the required reporting period and filters, review the resulting records, and export only when the page provides that action.",
  "leave-setup": "Use Leave Setup to review the leave configuration controls available to HR administration. Check the policy or setup values before saving, and verify the resulting configuration using the page's displayed records and messages.",
  "payroll-dashboard": "Use Payroll Dashboard to review payroll-period summaries and the available payroll shortcuts. Select the relevant period or summary item and open the related salary setup or payroll workspace for detailed processing.",
  "employee-salary-setup": "Use Employee Salary Setup to review or maintain effective-dated salary information. Select the employee, inspect the applicable salary components and effective dates, validate the values, save the setup, and confirm the updated record.",
  "monthly-payroll": "Use Monthly Payroll to work with the selected payroll period. Review eligible employees, attendance or paid-day inputs, loss-of-pay and overtime information, then follow the page's review and calculation actions. Verify the resulting payroll status before proceeding to later processing steps.",
  "payslip-management": "Use Payslip Management or My Payslips to review the payslip records available to your role. Select the relevant period or employee where permitted, open the correct payslip, and use the provided view or download action.",
  "team-members": "Use Team Members to review employees in the reporting scope assigned to your account. Use the available Reporting Manager or Line Manager view where present, select the correct team member, and open only the employee details permitted to your role.",
  notifications: "Use Notifications to review alerts, request updates, and announcements relevant to your account. Open a notification to understand the related action, then visit the associated module and check its current status rather than relying only on the notification preview.",
  profile: "Use Profile to review your personal account or employee information. Check the displayed details and use only the profile actions enabled for your role; save changes only after reviewing the entered information.",
  "change-password": "Use Change Password to update your account credentials. Follow the current-password and new-password requirements shown by the form, submit the change, and use the confirmation message to verify the result.",
  "employee-details": "Use Employee Details to review the employee record opened from the employee list. Confirm the employee identity and review the sections available to your role; editing controls appear only when your permissions allow changes.",
  "team-member-details": "Use Team Member Details to review the selected team member's information within your reporting scope. Confirm the employee identity and use the available navigation to return to the team list; sensitive or editable details remain permission-controlled."
};

const PAGE_GUIDE_DETAILS = {
  dashboard: {
    purpose: "The Dashboard is the entry point to the HRMS pages and summary information available to your account.",
    features: "Review the dashboard cards, summary figures, shortcuts, and header notifications. The cards and navigation options depend on your role.",
    steps: "1. Open Dashboard after signing in.\n2. Review the available summary cards and any alerts.\n3. Select a relevant shortcut or use the sidebar to open the full module.\n4. Use the header notification and profile controls when you need updates or account options.",
    outcome: "A dashboard card or shortcut takes you to the related module. For the latest record-level status, open the relevant module rather than relying only on a summary figure.",
    related: "Dashboard shortcuts connect to the modules visible in your role's navigation."
  },
  "company-setup": {
    purpose: "Company / Legal Entity is used to maintain organization information used by the HRMS.",
    features: "The page provides the organization details and save or update controls available to authorized administration users.",
    steps: "1. Open Organization Setup → Company / Legal Entity.\n2. Review the existing organization record.\n3. Enter or update the required information shown by the form.\n4. Check validation messages and save.\n5. Recheck the displayed record after saving.",
    outcome: "A successful save updates the organization information. A validation message identifies information that must be corrected before saving.",
    related: "Organization information may be used by other HRMS modules and reports."
  },
  "holiday-calendar": {
    purpose: "Holiday Calendar displays the configured company holidays.",
    features: "Review the calendar and year-specific holiday entries. Authorized users can use the available controls to maintain holiday information.",
    steps: "1. Open Organization Setup → Holiday Calendar.\n2. Select or review the required calendar year.\n3. Inspect the listed holiday dates and descriptions.\n4. If maintenance controls are available, add or update the required entry and save.\n5. Confirm the holiday appears on the calendar.",
    outcome: "The calendar reflects the saved holiday configuration. Follow the form's validation messages if a date or entry cannot be saved.",
    related: "Holiday configuration is relevant to attendance and leave planning."
  },
  employees: {
    purpose: "Employees provides access to employee master records and the employee details permitted to your account.",
    features: "Use the employee list, search or filters, and employee detail navigation. Editing actions are shown only to roles with employee-master permission.",
    steps: "1. Open Employees.\n2. Search or filter for the employee.\n3. Confirm the employee name and ID.\n4. Open the employee record to review details.\n5. If edit controls are enabled, update only the authorized fields and save.",
    outcome: "Opening a record displays its employee details. A successful authorized update is reflected in the saved record.",
    related: "Employee master information is used by attendance, leave, and payroll workflows."
  },
  users: {
    purpose: "User Management controls HRMS user accounts and role access.",
    features: "Review user accounts and the role or access information shown in the user list and account form.",
    steps: "1. Open User Management.\n2. Search for the correct user account.\n3. Verify the employee identity before making a change.\n4. Review the assigned role and available account controls.\n5. Make only an approved access change and save.",
    outcome: "Saved account or role changes affect the pages and actions available after the user's permissions are refreshed or the user signs in again.",
    related: "Access is enforced by the application and backend permissions; assigning a role must follow company authorization."
  },
  attendance: {
    purpose: "Daily Attendance is used by authorized users to review daily attendance records.",
    features: "The page provides attendance date and employee-related filters, daily record summaries, and the available detail or export actions.",
    steps: "1. Open Attendance → Daily Attendance.\n2. Select the required date or reporting period.\n3. Apply the available employee, department, or status filters.\n4. Review the attendance results and open details when needed.\n5. Use correction or export actions only when they are displayed and permitted.",
    outcome: "Filters narrow the records shown. Detail views provide the information needed to investigate a record; submitted corrections follow their configured approval workflow.",
    related: "Attendance records are used by employee attendance views, reports, and payroll calculations."
  },
  "attendance-requests": {
    purpose: "Attendance Requests & Approvals is the work queue for attendance-related requests assigned to an approver.",
    features: "Review the queue and its filters, request details, Status or history view, and the approve/reject controls enabled for the current approval stage.",
    steps: "1. Open Attendance → Attendance Requests & Approvals.\n2. Filter by the available status, department, employee, or attendance date.\n3. Open Status to review the request, current stage, prior decisions, and remarks.\n4. Check the employee's reason and supporting details.\n5. Approve or reject only if the request is currently assigned to you. Provide a rejection reason when required.\n6. Refresh the queue to see the latest status.",
    outcome: "The decision is recorded in approval history. Approval may route the request to another approver; rejection ends the approval chain for that request. The server checks assignment and current status.",
    related: "This queue connects to My Attendance requests and their approval history. Notifications announce changes but do not replace the queue's current status."
  },
  "my-attendance": {
    purpose: "My Attendance lets the signed-in employee review their own attendance and submit the supported attendance requests. Where the page provides a manager view, additional team information is limited to the assigned reporting scope.",
    features: "Review the month summary, attendance calendar, daily check-in/check-out details, attendance breakdown, attendance correction request, and Request Check-In / Check-Out Time Adjustment section when available.",
    steps: "1. Open Attendance → My Attendance.\n2. Select the month and review the attendance summary.\n3. Select a calendar date to inspect the daily breakdown and punch details.\n4. If a record needs correction, use the relevant attendance request form and follow its required fields.\n5. For a preferred future working-time change, use Request Check-In / Check-Out Time Adjustment, review the effective schedule, enter the preferred times and reasons, select the required time treatment, and submit.\n6. Track submitted items in the request list and open Status for approval history.",
    outcome: "The calendar and request list show the latest saved attendance and request status. A submitted time adjustment remains pending until all required approval stages finish.",
    related: "Attendance request decisions are handled in Attendance Requests & Approvals. The complete time-adjustment rules are described in the dedicated guide section."
  },
  "user-attendance": {
    purpose: "Employee Attendance provides authorized users with employee attendance details and reporting.",
    features: "Use the date or month selection, available employee or department filters, daily attendance information, working and break interval details, and Excel export.",
    steps: "1. Open Attendance → Employee Attendance.\n2. Select the reporting period.\n3. Apply the employee, department, or other available filters.\n4. Review the attendance summary and daily breakdown.\n5. Open the export option and confirm the reporting period before downloading.",
    outcome: "The page displays records within your access scope. The exported file reflects the selected period and filters.",
    related: "The attendance report supports HR review and payroll preparation; it does not itself change attendance calculations."
  },
  "wfh-attendance": {
    purpose: "WFH Attendance is used to record or review work-from-home attendance where the account is eligible.",
    features: "Section 1 WFH Permission shows today's check-in and check-out window, adjusted for approved leave and Permission. Section 1A lets Hybrid employees choose WFH preference dates. Section 2 registers your face and WFH location. Section 3 has Check In, Check Out and the working session history. When GPS tracking is enabled, the page also shows tracking status, punch locations and My location incidents. The Guidance button opens the complete WFH guide as a PDF.",
    steps: "1. Open Attendance → WFH Attendance and check today's window.\n2. Register your face (follow the oval guide and turn your head to each side) and your WFH location, once.\n3. Select Check In, read the instructions, allow Location and Camera, and follow the instruction on the camera picture (a short head turn or a blink).\n4. To take a break, select Check Out and choose Cancel on the 'finishing your workday?' question; select Check In to resume.\n5. At the end of the day, select Check Out and choose OK.\n6. If the check-in window has closed, Check In opens the late check-in permission form; check in after final approval.\n7. If the face check fails, select Try again. After 3 unsuccessful tries you can check in or out manually (your manager approves it, 3 per month). If it fails on only your phone or only your laptop, register your face on that device too (HR Admin approves it).\n8. Select Guidance to view or download the full WFH guide.",
    outcome: "Each check-in and check-out is confirmed by a success message and listed in Working session history. If an action is unavailable, the page shows why; the server validates registration, location, face, schedule and time window.",
    related: "WFH preferences and policy values are managed through WFH Settings by authorized users."
  },
  "wfh-settings": {
    purpose: "WFH Settings contains the WFH rules and settings maintained by authorized users.",
    features: "Review the WFH permission duration and other configuration fields and guidance shown by the page.",
    steps: "1. Open Attendance → WFH Settings.\n2. Review the current configuration.\n3. Change only the required setting values.\n4. Save and read the confirmation or validation message.\n5. Reopen or refresh the settings to confirm the saved values.",
    outcome: "Saved settings control the relevant WFH eligibility or permission behavior. A failed save displays a validation or error message.",
    related: "Employees use WFH Attendance according to the configured settings and their approved WFH permissions."
  },
  "essl-setup": {
    purpose: "ESSL Attendance Setup contains the attendance-device integration configuration.",
    features: "Review the device setup and integration fields exposed by the page, together with any connection, synchronization, or status information.",
    steps: "1. Open Attendance → ESSL Attendance Setup.\n2. Review the configured device and connection details.\n3. Confirm the correct device and integration values before changing them.\n4. Save or run the available device action.\n5. Review the resulting status or error and verify the expected logs or records.",
    outcome: "The page reports whether the configuration or available integration action succeeded. A successful device action should be verified against the attendance logs before relying on the imported data.",
    related: "Imported device punches feed attendance records; payroll uses the attendance data after the applicable HRMS processing."
  },
  "leave-dashboard": {
    purpose: "Leave Management is the main entry point to the Leave module.",
    features: "Use the Leave navigation tabs available to your role, such as dashboard, My Leave, Permission, Weekly Off, Approval Queue, Approval History, Reports, and Leave Setup.",
    steps: "1. Open Leave → Leave Management.\n2. Review the dashboard information.\n3. Select the relevant Leave tab from the module navigation.\n4. Complete the task on that page and use its status or history view to confirm the result.",
    outcome: "The selected tab opens the corresponding leave workflow. Access to individual tabs depends on the signed-in role.",
    related: "Leave, Permission, Weekly Off, approvals, history, reports, and setup are connected within the Leave module."
  },
  "leave-my-leave": {
    purpose: "My Leave lets employees review leave balances and manage their own leave requests.",
    features: "Review available balance, submitted requests, request dates or day parts, status, and any available cancellation or history controls.",
    steps: "1. Open Leave → My Leave.\n2. Review the available balance and existing requests.\n3. Start a new request and select the date range and day part offered by the form.\n4. Enter the required reason and supporting details.\n5. Submit and read the confirmation.\n6. Return to the request list or history to track the decision.",
    outcome: "The request is routed through the configured approval workflow. The list shows its current status and recorded decision.",
    related: "Approved leave may affect attendance schedule calculations and payroll eligibility according to existing HRMS rules."
  },
  "leave-permissions": {
    purpose: "Permission is used to submit or review requests for permission time.",
    features: "The page displays the available date, time range, reason, request status, and role-dependent approval controls.",
    steps: "1. Open Leave → Permission.\n2. Review existing permission records.\n3. Start a request and select the required date and time range.\n4. Enter the reason and any other required information.\n5. Submit and track the status or approval history.",
    outcome: "A submitted request follows the configured approval stages. Its saved status and history show the current decision.",
    related: "Approved permission may affect an employee's effective working schedule or attendance calculations where the existing business rules apply."
  },
  "leave-weekly-off": {
    purpose: "Weekly Off is used to review or submit weekly-off requests or selections supported by the HRMS.",
    features: "Use the available date or weekly-off selection controls, request details, and status or approval information.",
    steps: "1. Open Leave → Weekly Off.\n2. Review existing weekly-off details or requests.\n3. Select the option or date range offered by the page.\n4. Complete required details and submit.\n5. Check the request status and approval history.",
    outcome: "The saved request follows the configured approval workflow. The page displays the latest status and any recorded decision.",
    related: "Weekly-off information may be relevant to attendance and leave planning."
  },
  "leave-approvals": {
    purpose: "Approval Queue displays leave-related requests that are awaiting a decision in your assigned approval stage.",
    features: "Review leave, Permission, and Weekly Off requests, their details, current status, and the approval actions available to you.",
    steps: "1. Open Leave → Approval Queue.\n2. Filter or select the pending request.\n3. Review the employee, date or time range, request reason, and earlier approval status.\n4. Approve or reject only when the request is assigned to your stage.\n5. Provide a rejection reason when the form requires one.\n6. Refresh and confirm the updated stage or final status.",
    outcome: "The decision is recorded and the request proceeds through the configured approval route. Notifications are sent to relevant participants by the existing workflow.",
    related: "Use Approval History to review completed decisions and remarks."
  },
  "leave-history": {
    purpose: "Approval History provides a record of processed leave-related approval decisions.",
    features: "Review completed requests, their decision status, approver information, timestamps, and remarks shown by the page.",
    steps: "1. Open Leave → Approval History.\n2. Apply the available filters.\n3. Select a request to inspect its details.\n4. Review the recorded approval sequence and remarks.",
    outcome: "The history provides an audit view of decisions already recorded; it is not a queue for changing a completed decision.",
    related: "Pending work belongs in Approval Queue."
  },
  "leave-reports": {
    purpose: "Reports provides leave-related summaries for the reporting scope authorized to your account.",
    features: "Use the available reporting period and filters, review the resulting records, and use export only if the page provides it.",
    steps: "1. Open Leave → Reports.\n2. Select the reporting period and available filters.\n3. Apply the filters and review the displayed information.\n4. Export the report if an export action is available.",
    outcome: "The report reflects the selected filters and the records available to your role.",
    related: "Reports summarize leave records; individual request details remain available in My Leave or Approval History."
  },
  "leave-setup": {
    purpose: "Leave Setup contains the leave configuration controls available to authorized HR administrators.",
    features: "Review the policy and configuration sections and the fields or save actions displayed by the page.",
    steps: "1. Open Leave → Leave Setup.\n2. Review the current configuration.\n3. Change only approved policy or setup values.\n4. Save and check the validation or success message.\n5. Verify the saved configuration.",
    outcome: "Saved configuration affects the relevant leave workflows according to the existing backend rules.",
    related: "Employees and approvers use My Leave, Permission, Weekly Off, and Approval Queue according to these configured rules."
  },
  "payroll-dashboard": {
    purpose: "Payroll Dashboard summarizes payroll activity and provides navigation to payroll tasks.",
    features: "Review the summary cards and available payroll shortcuts for the selected period.",
    steps: "1. Open Payroll Dashboard.\n2. Select or review the payroll period.\n3. Check the displayed summary.\n4. Open Employee Salary Setup or Monthly Payroll for the relevant task.",
    outcome: "The dashboard provides an overview; detailed payroll values and processing status are shown in the relevant payroll page.",
    related: "Payroll depends on employee salary setup and approved attendance and leave data."
  },
  "employee-salary-setup": {
    purpose: "Employee Salary Setup maintains the salary information used for payroll.",
    features: "Review the employee selection, effective dates, salary components, and save or update controls displayed by the page.",
    steps: "1. Open Employee Salary Setup.\n2. Select the correct employee.\n3. Review the existing effective-dated salary information.\n4. Enter or update approved salary components and effective dates.\n5. Save and verify the updated record.",
    outcome: "The saved salary setup becomes available to the applicable payroll calculation based on its effective date.",
    related: "Monthly Payroll uses the salary setup together with attendance and other payroll inputs."
  },
  "monthly-payroll": {
    purpose: "Monthly Payroll is used by authorized payroll users to review and calculate a payroll period.",
    features: "Review the selected month, eligible employees, paid days, loss-of-pay days, overtime amount, calculation and processing controls available on the page.",
    steps: "1. Open Monthly Payroll and select the intended payroll month.\n2. Review the employee eligibility and salary inputs.\n3. Check attendance, paid-day, loss-of-pay, and overtime information.\n4. Use the available review or calculate action.\n5. Inspect the calculated results and resolve validation issues before proceeding with any processing or payment action.\n6. Confirm the final payroll status.",
    outcome: "Calculation produces payroll results for the selected period. Later processing or payment actions are available only when the record meets the application's status and permission rules.",
    related: "Payroll uses salary setup and attendance/leave information; payroll approval or lock status can restrict later attendance changes."
  },
  "payslip-management": {
    purpose: "Payslip Management or My Payslips displays payslip records available to the signed-in role.",
    features: "Review the available employee or period selection, payslip list, and view or download controls.",
    steps: "1. Open Payslip Management or My Payslips from the navigation.\n2. Select the relevant employee or payroll period if those filters are available.\n3. Open the correct payslip record.\n4. Use the displayed view or download action.",
    outcome: "The selected payslip is displayed or downloaded. Employee access is limited to payslips made available to that account.",
    related: "Payslips are generated from the processed payroll period."
  },
  "team-members": {
    purpose: "Team Members displays employees within the reporting scope assigned to the current user.",
    features: "Use the available team view or Reporting Manager / Line Manager switch where shown, review employee details, and open a permitted team-member record.",
    steps: "1. Open Team Members from the profile menu when available.\n2. Select the reporting view offered by the page.\n3. Review the listed team members and confirm the reporting scope.\n4. Select an employee to open the details permitted to your role.\n5. Return to the team list to review another employee.",
    outcome: "The list and employee detail view are limited to the reporting relationships and permissions assigned to your account.",
    related: "Team information supports manager review and assigned approval workflows."
  },
  notifications: {
    purpose: "Notifications displays updates and announcements relevant to your HRMS account.",
    features: "Review notification messages and the read, star, delete, or open-related-record actions that are available in the current interface.",
    steps: "1. Open Notifications from the header or navigation.\n2. Review the notification title and message.\n3. Open the related module or request for complete details.\n4. Use the available read, star, or delete action if needed.",
    outcome: "Notification actions update the notification state. The related module remains the authoritative source for the current request status and approval history.",
    related: "Notifications may relate to attendance, leave, weekly off, WFH, or other enabled HRMS workflows."
  },
  profile: {
    purpose: "Profile displays personal account or employee information available to the signed-in user.",
    features: "Review the profile sections and account actions shown for your role.",
    steps: "1. Open the profile menu in the application header.\n2. Select Profile.\n3. Review the displayed personal information.\n4. Use an edit or save control only if it is available and permitted.\n5. Return to the profile menu for other account options.",
    outcome: "The page displays the profile information available to your account. Changes are saved only through the authorized controls shown.",
    related: "Change Password and, for some roles, Team Members may also be available from the profile menu."
  },
  "change-password": {
    purpose: "Change Password allows a signed-in user to update their account password.",
    features: "The page displays the password fields and password requirements used by the current application.",
    steps: "1. Open Change Password from the profile menu.\n2. Enter the current password and the new password as requested.\n3. Confirm the new password if the form asks for it.\n4. Submit the change.\n5. Read the confirmation or validation message.",
    outcome: "A successful change updates the account password. If validation fails, follow the message and correct the fields before retrying.",
    related: "Use a unique password and keep account credentials private."
  },
  "employee-details": {
    purpose: "Employee Details displays the employee record selected from an employee list.",
    features: "Review the employee information sections and the view or edit controls available to your account.",
    steps: "1. Open the employee details from Employees or the permitted profile flow.\n2. Confirm the employee name and ID.\n3. Review the displayed information.\n4. Use edit or save actions only when enabled for your role.",
    outcome: "The page displays the selected employee's saved details. Authorized edits update the employee record after a successful save.",
    related: "Employee details connect to employee master, attendance, leave, and payroll information."
  },
  "wfh-live-tracking": {
    purpose: "WFH Live Tracking shows managers, HOD and HR Admin the live WFH GPS status of employees in their scope.",
    features: "Employee Live Location Map, WFH Employee Details with status filters (Inside / Outside Approved Location, GPS Unavailable, GPS accuracy insufficient, Tracking stopped), battery and last contact, the Incidents register and the Compliance tab.",
    steps: "1. Open Attendance → WFH Live Tracking.\n2. Filter by status, department or employee.\n3. Select an employee to see the map, sessions and punch locations.\n4. Open Incidents to read location incidents and employee explanations; add a comment.\n5. HR Admin: mark each incident Justified or Unjustified, and export the register to Excel (up to 31 days).\n6. Open Compliance for daily inside / outside / no-GPS figures.",
    outcome: "Incident decisions are recorded and the employee is notified. Incidents and compliance figures are information only: they never change attendance or payroll automatically.",
    related: "Employees explain incidents from My location incidents on WFH Attendance. WFH rules are set in WFH Settings."
  },
  "approval-inbox": {
    purpose: "Approval Inbox lists every request currently waiting for your decision, across modules.",
    features: "Type filters (All, Attendance, Leave, Permission, Time Adjustment, Weekly Off), request details and status, a waiting-count badge in the sidebar, and bulk approval where offered.",
    steps: "1. Open Approval Inbox from the sidebar.\n2. Choose a type filter or keep All.\n3. Open a request and review its details, reason and earlier decisions.\n4. Approve, or reject with a reason.\n5. Use bulk approval only for requests you have reviewed.",
    outcome: "The decision is recorded in the request's history and the request moves to the next approver or is completed. The badge count updates.",
    related: "The same requests also appear in Attendance Requests & Approvals and the Leave Approval Queue."
  },
  "performance-plans": {
    purpose: "Performance Plans manages Performance Improvement Plans (PIPs).",
    features: "Plans with goals and a 30, 60 or 90 day duration, approval by the employee's assigned HR Admin, employee acknowledgement, check-ins and replies, final review with Close plan or Extend plan, attendance evidence and PDF export.",
    steps: "1. Open Performance Plans.\n2. Create a plan with goals and duration, then Send to HR Admin.\n3. HR Admin approves, rejects or requests changes.\n4. The employee selects Acknowledge. After 3 days without it the plan shows Issued, not acknowledged; a late acknowledgement is still accepted.\n5. Record check-ins during the plan.\n6. At the final review, HR Admin closes the plan or extends it once (up to 30 days).",
    outcome: "Each step is recorded on the plan. A plan is never created automatically from attendance figures.",
    related: "The HOD can view plans for the department but does not approve them."
  },
  "documents": {
    purpose: "Documents (My Documents for employees) is the verified document vault for ID proofs, education and experience certificates and bank proof.",
    features: "Upload, status (pending verification, verified, rejected), the mandatory pre-boarding set (photo, Aadhaar, PAN, an education certificate, bank proof), and for HR Admin the review queue.",
    steps: "1. Open Documents / My Documents.\n2. Choose the document type and upload the file.\n3. Wait for HR Admin verification; a rejected document shows the reason so you can upload again.\n4. HR Admin: open the review queue, check the document and Verify or Reject it.",
    outcome: "Verified documents are never deleted; a newer version archives the old one once it is verified. ID numbers are stored masked (last 4 digits).",
    related: "Only the employee and HR Admin can see documents. An HR Admin cannot verify their own upload. Pre-boarding documents from Recruitment are imported when a candidate becomes an employee."
  },
  "recruitment-dashboard": {
    purpose: "Recruitment Today is the daily start page for hiring work.",
    features: "Calls, follow-ups and interviews due today, and shortcuts to the jobs and candidates involved.",
    steps: "1. Open Recruitment → Today.\n2. Work through the items due today.\n3. Open a job or candidate to record the outcome.",
    outcome: "Completed items drop off the list once their outcome is recorded.",
    related: "Jobs & Pipeline, Interviews and Follow-ups hold the full records."
  },
  "recruitment-jobs": {
    purpose: "Jobs & Pipeline manages open positions and moves candidates through the hiring stages.",
    features: "Job list, pipeline stages per job, candidate cards, calls and notes, and publishing a job on the careers page.",
    steps: "1. Open Recruitment → Jobs & Pipeline.\n2. Open or create a job.\n3. Move candidates between stages as they progress.\n4. After the HR round, the job's HOD makes the final selection.\n5. Offer, offer accepted and joined are set by the offer workflow, not by moving cards.",
    outcome: "The pipeline shows every candidate's current stage and history.",
    related: "Only the job's HOD can move a candidate to Selected; HR Admin cannot."
  },
  "recruitment-interviews": {
    purpose: "Interviews schedules and tracks interview rounds for each job.",
    features: "Ordered interview rounds, panels of employees, scorecards and the round results.",
    steps: "1. Open Recruitment → Interviews.\n2. Schedule the round and choose the panel.\n3. Panel members give feedback from My Interviews.\n4. Review the result: passing the last round moves the candidate to the HR round and then to the HOD's decision; a failed round rejects the candidate.",
    outcome: "Each round's feedback and result are recorded on the candidate.",
    related: "Calendar sync can be switched on by HR Admin when it is configured."
  },
  "recruitment-candidates": {
    purpose: "Candidates is HR Admin's candidate database.",
    features: "Candidate profiles and resumes, bulk import, offers (over-budget offers need the job's HOD approval), the candidate portal for offer acceptance and pre-boarding documents, and Convert to Employee.",
    steps: "1. Open Recruitment → Candidates.\n2. Add or import candidates and link them to jobs.\n3. Prepare and send the offer.\n4. Track acceptance and pre-boarding documents from the candidate portal.\n5. Select Convert to Employee when the candidate joins.",
    outcome: "Conversion creates the user account, employee details and salary profile; it can be resumed if a step fails.",
    related: "Converted employees appear in Employees and their documents in Documents."
  },
  "recruitment-followups": {
    purpose: "Follow-ups lists candidate calls and reminders that are due.",
    features: "Due and overdue follow-ups with the candidate and job.",
    steps: "1. Open Recruitment → Follow-ups.\n2. Call or contact the candidate.\n3. Record the outcome and set the next follow-up if needed.",
    outcome: "Recorded follow-ups update the candidate's history.",
    related: "Today shows the follow-ups due today."
  },
  "recruitment-requisitions": {
    purpose: "Manpower Requests is where a new position is requested.",
    features: "Request form, approval chain (HOD then HR) and conversion to a job.",
    steps: "1. Open Manpower Requests.\n2. Fill in the position, count and reason, and submit.\n3. Follow the status as the HOD and then HR decide.\n4. HR converts an approved request into a job.",
    outcome: "The request shows each decision. A request is optional: HR can also open a job directly.",
    related: "Managers with team members, HODs and HR can raise requests."
  },
  "manpower-requests": {
    purpose: "Manpower Requests is where a new position is requested.",
    features: "Request form, approval chain (HOD then HR) and status.",
    steps: "1. Open Manpower Requests.\n2. Fill in the position, count and reason, and submit.\n3. Follow the status as the HOD and then HR decide.",
    outcome: "HR converts an approved request into a job.",
    related: "Managers with team members and HODs can raise requests."
  },
  "recruitment-reports": {
    purpose: "Recruitment Reports summarises hiring activity.",
    features: "Funnel and stage figures for applications created in the selected date range.",
    steps: "1. Open Recruitment → Reports.\n2. Choose the date range and filters.\n3. Review the figures.",
    outcome: "The report covers applications created in the range (a cohort view).",
    related: "Detailed records stay in Jobs & Pipeline and Candidates."
  },
  "my-interviews": {
    purpose: "My Interviews lists the interviews where you are a panel member.",
    features: "Upcoming, Feedback due and Past tabs, candidate details and resume, and the scorecard feedback form.",
    steps: "1. Open My Interviews.\n2. Review the candidate's Details and Resume before the interview.\n3. After the interview, select Give feedback, score each criterion and submit.",
    outcome: "Your feedback is recorded for the round. Feedback is blind, so panel members score independently.",
    related: "Any active employee can be added to an interview panel."
  },
  "referrals": {
    purpose: "Refer a Candidate lets any employee refer someone for an open position.",
    features: "Open positions, the Refer form and My referrals with their status.",
    steps: "1. Open Refer a Candidate.\n2. Choose an open position and select Refer.\n3. Enter the candidate's details and resume and submit.\n4. Track the referral under My referrals.",
    outcome: "The referred candidate joins the job's pipeline.",
    related: "Jobs published on the public careers page can also receive direct applications."
  },
  "mobile-releases": {
    purpose: "Mobile App Releases lets HR Admin publish Android app versions.",
    features: "Publish Android release form, Published releases list and Make current.",
    steps: "1. Open Mobile Applications → Mobile App Releases.\n2. Upload the new APK with its version name and a higher version code.\n3. Select Make current to offer it to users.",
    outcome: "Users see an update banner and the new version on Mobile App Download. Installed apps can update only when the version code increases.",
    related: "Employees install the app from Mobile App Download."
  },
  "mobile-app-download": {
    purpose: "Mobile App Download provides the HRMS Android app.",
    features: "The current app version, download link and install guidance.",
    steps: "1. Open Mobile App Download on your Android phone.\n2. Download and install the app; allow installation from this source if asked.\n3. Sign in, and allow Location (All the time) and notifications for WFH tracking.",
    outcome: "The app offers the same HRMS pages, with background GPS for WFH. A banner appears when an update is available.",
    related: "Use WFH Attendance in the app for the most accurate location."
  },
  "team-member-details": {
    purpose: "Team Member Details displays information for a team member selected from the manager's team list.",
    features: "Review the employee information available within your reporting scope and the navigation back to Team Members.",
    steps: "1. Select an employee from Team Members.\n2. Confirm the employee identity.\n3. Review the permitted information sections.\n4. Return to Team Members when finished.",
    outcome: "The page shows only details allowed by the current reporting relationship and role permissions.",
    related: "Team member information supports team oversight and assigned approval responsibilities."
  }
};

function describeTourPage(option, role) {
  if (option.page === "attendance" && !["hr admin", "administrator"].includes(role)) {
    return "This is your My Attendance page. Review your attendance calendar, month summary, daily punch details, and the Request Check-In / Check-Out Time Adjustment panel. Select a date to inspect its breakdown; use the request form when a supported correction or preferred working-time change is needed, then follow the request Status and approval history.";
  }
  const detail = PAGE_TOUR_DETAILS[option.page];
  return detail || `${describePage(option.title, role)} Review the main page sections, use the actions enabled for your role, and confirm the result in the page's status or history view.`;
}

function buildPageGuideText(option, role) {
  const isEmployeeAttendanceView = option.page === "attendance" && !["hr admin", "administrator"].includes(role);
  const detail = isEmployeeAttendanceView ? PAGE_GUIDE_DETAILS["my-attendance"] : PAGE_GUIDE_DETAILS[option.page];
  const roleLabel = String(role || "user").replace(/\b\w/g, (character) => character.toUpperCase());
  if (!detail) {
    return `Purpose: ${describePage(option.title, roleLabel)}\n\nHow to use this page:\n1. Open ${option.title} from the navigation.\n2. Review the visible sections and instructions.\n3. Use only the fields and actions enabled for your account.\n4. Read the confirmation or validation message after an action.\n5. Check the page's status or history to confirm the saved result.\n\nAccess: This page appears in your role's navigation. The server enforces your current permissions and the status of each record.`;
  }
  return `Purpose: ${detail.purpose}\n\nMain features: ${detail.features}\n\nHow to work:\n${detail.steps}\n\nActions and results: ${detail.outcome}\n\nRelated workflows: ${detail.related}\n\nAccess: This page is available in the navigation for your ${roleLabel} account. The exact records and actions are limited by your assigned role, reporting scope, current request status, and server-side permissions.`;
}

function describePage(title, role) {
  const description = PAGE_DESCRIPTIONS[title];
  if (description) return description;
  if (title === "Team Members") return "Review employees in the reporting scope available to your account.";
  if (title === "Profile") return "Open personal profile and account options. Reporting managers may also see Team Members here.";
  if (title === "Organization date and time") return "Open the organization clock to see the current date, time, and configured time zone.";
  if (title === "Open Notifications") return "Open notifications and review updates relevant to your role.";
  return `Open ${title} to review the features and actions available to your ${role || "HRMS"} account.`;
}


const ROUTE_TO_PAGE = {
  "/dashboard": "dashboard", "/company-setup": "company-setup", "/holiday-calendar": "holiday-calendar",
  "/employees": "employees", "/users": "users", "/attendance/daily-attendance": "attendance",
  "/attendance/attendance-requests": "attendance-requests", "/attendance/my-attendance": "my-attendance",
  "/attendance/wfh-attendance": "wfh-attendance", "/attendance/wfh-settings": "wfh-settings",
  "/attendance/employee-attendance": "user-attendance", "/attendance/essl-setup": "essl-setup",
  "/leave": "leave-dashboard", "/leave/dashboard": "leave-dashboard", "/leave/my-leave": "leave-my-leave",
  "/leave/permissions": "leave-permissions", "/leave/weekly-off": "leave-weekly-off", "/leave/approvals": "leave-approvals",
  "/leave/history": "leave-history", "/leave/reports": "leave-reports", "/leave/setup": "leave-setup",
  "/payroll-dashboard": "payroll-dashboard", "/employee-salary-setup": "employee-salary-setup",
  "/monthly-payroll": "monthly-payroll", "/payslips": "payslip-management",
  "/notifications": "notifications", "/profile": "profile", "/change-password": "change-password",
  "/team-members": "team-members", "/employees/details": "employee-details",
  "/team-member-details": "team-member-details",
  "/attendance/wfh-live-tracking": "wfh-live-tracking", "/approvals": "approval-inbox",
  "/performance-plans": "performance-plans", "/documents": "documents",
  "/recruitment/dashboard": "recruitment-dashboard", "/recruitment/jobs": "recruitment-jobs",
  "/recruitment/candidates": "recruitment-candidates", "/recruitment/follow-ups": "recruitment-followups",
  "/recruitment/interviews": "recruitment-interviews", "/recruitment/requests": "recruitment-requisitions",
  "/recruitment/reports": "recruitment-reports", "/my-interviews": "my-interviews", "/refer": "referrals",
  "/manpower-requests": "manpower-requests", "/mobile-releases": "mobile-releases", "/mobile-app-download": "mobile-app-download"
};

const PAGE_SEARCH_TERMS = {
  dashboard: "home overview summary shortcuts",
  attendance: "daily attendance attendance records filters calendar",
  "my-attendance": "attendance calendar time adjustment check-in check-out attendance history compensatory time",
  "attendance-requests": "approval queue attendance correction check-in check-out time adjustment status approval history",
  "wfh-attendance": "work from home check-in break check-out location face attendance",
  "wfh-settings": "work from home settings permission duration guidance",
  "user-attendance": "employee attendance report export working intervals",
  "leave-dashboard": "leave management dashboard leave balance",
  "leave-my-leave": "leave request apply leave status history",
  "leave-permissions": "permission request time permission",
  "leave-weekly-off": "weekly off request selection",
  "leave-approvals": "leave permission weekly off approval queue",
  "leave-history": "leave approval history decisions",
  "payroll-dashboard": "payroll salary processing",
  "employee-salary-setup": "salary components employee salary",
  "monthly-payroll": "payroll calculation payslip salary",
  "payslip-management": "payslips salary statement",
  "team-members": "reporting manager line manager employee team",
  notifications: "notification alerts messages updates",
  profile: "my profile employee details",
  "change-password": "password account security",
  "wfh-live-tracking": "gps live tracking map incidents compliance location",
  "approval-inbox": "approvals pending requests bulk approve inbox",
  "performance-plans": "pip performance improvement plan acknowledge check-in",
  documents: "documents upload verify aadhaar pan certificate",
  "recruitment-dashboard": "recruitment today hiring",
  "recruitment-jobs": "jobs pipeline candidates hiring selection",
  "recruitment-interviews": "interview rounds panel scorecard",
  "recruitment-candidates": "candidates offer pre-boarding convert employee",
  "my-interviews": "interview feedback panel scorecard",
  referrals: "refer candidate referral",
  "mobile-app-download": "android app install apk mobile",
};

const UNIQUE_PAGE_TITLES = {
  "leave-reports": "Leave Reports",
  "recruitment-reports": "Recruitment Reports",
  "recruitment-dashboard": "Recruitment – Today",
  "recruitment-interviews": "Recruitment Interviews",
};

async function getPageOptions() {
  const collapsedGroups = [...document.querySelectorAll(".sidebar .sidebar-parent[aria-expanded='false']")];
  collapsedGroups.forEach((button) => button.click());
  if (collapsedGroups.length) await sleep(80);
  const links = [...document.querySelectorAll(".sidebar a[href]")];
  const byRoute = new Map();
  links.forEach((link) => {
    const url = new URL(link.getAttribute("href"), window.location.origin);
    const route = url.pathname.replace(/\/+$/, "") || "/";
    const page = ROUTE_TO_PAGE[route];
    // Some sidebar labels repeat across modules ("Reports") or are vague ("Today");
    // the guide and tour key sections by title, so give those pages a unique name.
    const title = UNIQUE_PAGE_TITLES[page] || link.innerText?.trim();
    if (page && title && !byRoute.has(`${page}|${route}`)) {
      byRoute.set(`${page}|${route}`, { page, route, title, href: link.getAttribute("href") });
    }
  });
  [
    { page: "notifications", route: "/notifications", title: "Notifications", href: "/notifications" },
    { page: "change-password", route: "/change-password", title: "Change Password", href: "/change-password" },
  ].forEach((item) => {
    if (!byRoute.has(`${item.page}|${item.route}`)) byRoute.set(`${item.page}|${item.route}`, item);
  });
  const profileTrigger = document.querySelector(".header-right .user-info");
  const profileWasOpen = Boolean(document.querySelector(".profile-dropdown"));
  if (profileTrigger && !profileWasOpen) {
    profileTrigger.click();
    await sleep(80);
  }
  document.querySelectorAll(".profile-dropdown [role='menuitem']").forEach((item) => {
    const title = item.innerText?.trim();
    const page = title === "Team Members" ? "team-members" : title === "Profile" ? "profile" : null;
    const route = page === "team-members" ? "/team-members" : page === "profile" ? "/profile" : "";
    if (page && !byRoute.has(`${page}|${route}`)) byRoute.set(`${page}|${route}`, { page, route, title, href: route });
  });
  if (profileTrigger && !profileWasOpen) profileTrigger.click();
  collapsedGroups.forEach((button) => {
    if (button.isConnected && button.getAttribute("aria-expanded") === "true") button.click();
  });
  return [...byRoute.values()];
}

function pageKeyFor(option) {
  return option?.page || ROUTE_TO_PAGE[option?.route] || "dashboard";
}

function sleep(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

export default function ProjectGuidance({ role = "employee", onNavigate }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [tourSetupOpen, setTourSetupOpen] = useState(false);
  const [guideOpen, setGuideOpen] = useState(false);
  const [mapOpen, setMapOpen] = useState(false);
  const [pdfViewer, setPdfViewer] = useState(null);
  const [wfhGuidanceOpen, setWfhGuidanceOpen] = useState(false);
  const [pageOptionsLoading, setPageOptionsLoading] = useState(false);
  const [pdfDownloading, setPdfDownloading] = useState(false);
  const [pdfMessage, setPdfMessage] = useState("");
  const [pdfMessageOk, setPdfMessageOk] = useState(false);
  const [pageOptions, setPageOptions] = useState([]);
  const [pageSearch, setPageSearch] = useState("");
  const [selectedPageKey, setSelectedPageKey] = useState("all");
  const [selectedPages, setSelectedPages] = useState([]);
  const [allPages, setAllPages] = useState(true);
  const [tourItems, setTourItems] = useState([]);
  const [tourIndex, setTourIndex] = useState(0);
  const [tourRun, setTourRun] = useState(0);
  const [positionedTourItem, setPositionedTourItem] = useState(null);
  const [tourPosition, setTourPosition] = useState({ top: 16, left: 16 });
  const [guideSearch, setGuideSearch] = useState("");
  const [guideSectionOpen, setGuideSectionOpen] = useState({});
  const [guidePageOptions, setGuidePageOptions] = useState([]);
  const [buildingTour, setBuildingTour] = useState(false);
  const guide = useMemo(() => roleGuide(role), [role]);
  const activeTourItem = tourItems[tourIndex];
  const navigateRef = useRef(onNavigate);
  const roleName = normalizeRole(role);

  const closeMap = useCallback(() => setMapOpen(false), []);
  const closePdfViewer = useCallback(() => setPdfViewer(null), []);
  const closeWfhGuidance = useCallback(() => setWfhGuidanceOpen(false), []);

  const finishTour = () => {
    setTourItems([]);
    setPositionedTourItem(null);
    setBuildingTour(false);
  };

  const guidePdfPayload = () => ({
    title: guide.title,
    intro: guide.intro,
    role: displayRoleLabel(role) || roleName,
    sections: allGuideSections.map(([title, body]) => ({ title, body })),
  });

  const downloadGuidePdf = async () => {
    if (pdfDownloading) return;
    setPdfDownloading(true);
    setPdfMessage("");
    try {
      const blob = await getProjectGuidePdf(guidePdfPayload());
      setPdfMessage(await savePdfBlob(blob, "HRMS_Project_Guide.pdf"));
      setPdfMessageOk(true);
    } catch (error) {
      setPdfMessage(error?.message || "PDF download failed. Please try again.");
      setPdfMessageOk(false);
    } finally {
      setPdfDownloading(false);
    }
  };

  const viewGuidePdf = () => {
    const payload = guidePdfPayload();
    setPdfMessage("");
    setPdfViewer({ title: "HRMS Project Guide", subtitle: guide.title, fileName: "HRMS_Project_Guide.pdf", loadPdf: () => getProjectGuidePdf(payload) });
  };

  const viewWfhGuidance = () => setWfhGuidanceOpen(true);

  useEffect(() => {
    navigateRef.current = onNavigate;
  }, [onNavigate]);

  useEffect(() => {
    if (!menuOpen && !tourSetupOpen && !guideOpen && !mapOpen) return;
    let cancelled = false;
    const timer = window.setTimeout(async () => {
      setPageOptionsLoading(true);
      const options = await getPageOptions();
      if (cancelled) { setPageOptionsLoading(false); return; }
      setPageOptions(options);
      setGuidePageOptions(options);
      setSelectedPages((current) => current.length ? current.filter((key) => options.some((item) => item.page === key)) : options.map((item) => item.page));
      setPageOptionsLoading(false);
    }, 80);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [menuOpen, tourSetupOpen, guideOpen, mapOpen, role]);


  const buildTour = async () => {
    if (buildingTour) return;
    setBuildingTour(true);
    setTourSetupOpen(false);
    setMenuOpen(false);
    const options = pageOptions.length ? pageOptions : await getPageOptions();
    const chosen = allPages
      ? options
      : selectedPageKey !== "all"
        ? options.filter((item) => item.page === selectedPageKey)
        : options.filter((item) => selectedPages.includes(item.page));
    if (!chosen.length) {
      setBuildingTour(false);
      window.alert("Select at least one page available to your role.");
      return;
    }

    // One meaningful overview step per accessible page; no field-level tour stops.
    const plan = [];
    for (const option of chosen.slice(0, 30)) {
      navigateRef.current?.(pageKeyFor(option));
      await sleep(260);
      plan.push({
        title: option.title,
        description: describeTourPage(option, roleName),
        page: true,
        pageKey: option.page,
        route: option.route,
        selector: ".main-content h1, .main-content h2, .main-content .card-header, .main-content h3"
      });
    }
    setTourItems(plan);
    setTourIndex(0);
    setTourRun((run) => run + 1);
    setBuildingTour(false);
  };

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
      const width = Math.min(370, window.innerWidth - 24);
      const estimatedHeight = Math.min(330, Math.max(190, window.innerHeight * 0.42));
      let left = rect.right + 12;
      if (left + width > window.innerWidth - 12) left = rect.left - width - 12;
      if (left < 12 || rect.width + width + 24 > window.innerWidth) {
        left = Math.max(12, Math.min(window.innerWidth - width - 12, rect.left + rect.width / 2 - width / 2));
      }
      let top = rect.top;
      if (top + estimatedHeight > window.innerHeight - 12) top = rect.bottom - estimatedHeight;
      top = Math.max(12, Math.min(window.innerHeight - estimatedHeight - 12, top));
      setTourPosition({ top, left });
      setPositionedTourItem(activeTourItem);
    };
    const highlight = () => {
      if (disposed) return;
      const target = activeTourItem.selector
        ? document.querySelector(activeTourItem.selector)
        : document.querySelector(".main-content h1, .main-content h2, .main-content h3, .main-content .card-header");
      if ((!target || !target.getClientRects().length) && attempts < 25) {
        attempts += 1;
        retryTimer = window.setTimeout(highlight, 100);
        return;
      }
      currentTarget = target?.getClientRects().length ? target : null;
      if (!currentTarget) {
        setPositionedTourItem(activeTourItem);
        setTourPosition({ top: 16, left: 16 });
        return;
      }
      previousOutline = currentTarget.style.outline;
      previousOffset = currentTarget.style.outlineOffset;
      currentTarget.style.outline = "3px solid #2563eb";
      currentTarget.style.outlineOffset = "4px";
      currentTarget.scrollIntoView?.({ behavior: "smooth", block: "center", inline: "nearest" });
      updatePosition();
      positionTimer = window.setTimeout(updatePosition, 350);
    };
    if (activeTourItem.pageKey) navigateRef.current?.(activeTourItem.pageKey);
    retryTimer = window.setTimeout(highlight, 220);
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
        setTourSetupOpen(false);
        setMapOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const filteredPageOptions = pageOptions.filter((item) =>
    `${item.title} ${item.route} ${describePage(item.title, roleName)} ${PAGE_SEARCH_TERMS[item.page] || ""}`.toLowerCase().includes(pageSearch.toLowerCase())
  );
  const pageGuideSections = guidePageOptions.map((item) => [
    `${item.title} – How to Use This Page`,
    buildPageGuideText(item, roleName)
  ]);
  const canSeeTimeAdjustmentGuide = guidePageOptions.some((item) =>
    ["attendance", "my-attendance", "attendance-requests"].includes(item.page)
  );
  const approvesForTeam = roleName === "employee" && guidePageOptions.some((item) =>
    ["approval-inbox", "attendance-requests", "leave-approvals"].includes(item.page)
  );
  const allGuideSections = [
    ...PROJECT_OVERVIEW,
    ...buildMapGuideSections(guidePageOptions),
    ...guide.sections,
    ...(approvesForTeam ? TEAM_APPROVER_SECTIONS : []),
    ...pageGuideSections,
    ...(canSeeTimeAdjustmentGuide
      ? [["Request Check-In / Check-Out Time Adjustment – Complete User Guide", TIME_ADJUSTMENT_GUIDE.join("\n\n")]]
      : [])
  ];
  const visibleGuideSections = allGuideSections.filter(([title, body]) =>
    `${title} ${body}`.toLowerCase().includes(guideSearch.toLowerCase())
  );

  return <>
    <div className="position-relative project-guidance">
      <button type="button" className="btn btn-outline-secondary btn-sm" title="HRMS Map, Tour and Project Guide" aria-label="HRMS Map, Tour and Project Guide" aria-expanded={menuOpen} onClick={() => setMenuOpen((value) => !value)}>
        <i className="bi bi-compass" aria-hidden="true" />
      </button>
      {menuOpen && <div className="position-absolute end-0 mt-2 bg-white border rounded-3 shadow p-2 hrms-guidance-menu" style={{ zIndex: 1200, width: 245 }}>
        <button className="btn btn-light text-start w-100 mb-1" type="button" onClick={() => { setMenuOpen(false); setMapOpen(true); }}><i className="bi bi-map me-2" />HRMS Map</button>
        <button className="btn btn-light text-start w-100 mb-1" type="button" onClick={() => { setMenuOpen(false); setTourSetupOpen(true); }}><i className="bi bi-signpost-split me-2" />HRMS Tour</button>
        <button className="btn btn-light text-start w-100" type="button" onClick={() => { setPdfMessage(""); setGuideOpen(true); setMenuOpen(false); }}><i className="bi bi-book me-2" />HRMS Project Guide</button>
      </div>}
    </div>

    {tourSetupOpen && createPortal(<div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4 hrms-guidance-backdrop" style={{ zIndex: 1260, background: "rgba(15,23,42,.62)" }} role="dialog" aria-modal="true" aria-label="HRMS Tour setup">
      <div className="bg-white rounded-3 shadow-lg w-100 d-flex flex-column" style={{ maxWidth: 760, maxHeight: "94dvh", minHeight: 0 }}>
        <div className="d-flex justify-content-between align-items-center border-bottom p-3 gap-2">
          <div><h5 className="mb-0">HRMS Tour</h5><small className="text-muted">Choose the pages you want to understand. Each page is explained in one overview step.</small></div>
          <button className="btn btn-sm btn-outline-secondary" type="button" onClick={() => setTourSetupOpen(false)}>Close</button>
        </div>
        <div className="p-3 p-md-4 overflow-auto">
          <label className="form-label fw-semibold" htmlFor="hrms-tour-page-search">Search and select a page</label>
          <input id="hrms-tour-page-search" className="form-control mb-2" value={pageSearch} onChange={(event) => setPageSearch(event.target.value)} placeholder="Search page name..." />
          <select className="form-select" value={selectedPageKey} onChange={(event) => { setSelectedPageKey(event.target.value); setAllPages(event.target.value === "all"); setPageSearch(""); }} aria-label="Select a page">
            <option value="all">All Pages (all pages available to my role)</option>
            {filteredPageOptions.map((item) => <option key={`${item.page}|${item.route}`} value={item.page}>{item.title}</option>)}
          </select>
          {selectedPageKey === "all" ? <div className="mt-3">
            <div className="form-check">
              <input className="form-check-input" type="checkbox" id="hrms-tour-all-pages" checked={allPages} onChange={(event) => setAllPages(event.target.checked)} />
              <label className="form-check-label fw-semibold" htmlFor="hrms-tour-all-pages">Include all pages accessible to my role</label>
            </div>
            {!allPages && <div className="border rounded-3 p-2 mt-2 hrms-tour-selection-list">
              {filteredPageOptions.map((item) => <label className="d-flex align-items-center gap-2 py-1" key={`${item.page}|${item.route}`}>
                <input type="checkbox" checked={selectedPages.includes(item.page)} onChange={() => setSelectedPages((current) => current.includes(item.page) ? current.filter((key) => key !== item.page) : [...current, item.page])} />
                <span>{item.title}</span>
              </label>)}
            </div>}
          </div> : <div className="mt-3 border rounded-3 p-3 bg-light-subtle">
            <strong className="d-block mb-1">Page overview tour</strong>
            <p className="small text-muted mb-0">This tour explains the page purpose, major sections, available actions, expected results, and related workflows in one clear step. It does not walk through every individual field, button, or table column.</p>
          </div>}
        </div>
        <div className="border-top p-3 d-flex flex-wrap justify-content-between align-items-center gap-2">
          <small className="text-muted">Available pages are taken from your signed-in role's navigation. The tour contains a maximum of 30 page-level steps.</small>
          <button className="btn btn-primary" type="button" disabled={buildingTour || (selectedPageKey === "all" && !allPages && selectedPages.length === 0)} onClick={buildTour}>{buildingTour ? "Preparing tour..." : "Start HRMS Tour"}</button>
        </div>
      </div>
    </div>, document.body)}

    {activeTourItem && positionedTourItem === activeTourItem && createPortal(<div className="hrms-project-tour" style={{ top: tourPosition.top, left: tourPosition.left, zIndex: 1400 }} role="dialog" aria-modal="false" aria-label="HRMS Tour">
      <div className="d-flex justify-content-between align-items-center gap-2 mb-2"><strong>HRMS Tour · {tourIndex + 1} of {tourItems.length}</strong><button className="btn btn-sm btn-outline-secondary" onClick={finishTour} type="button" aria-label="Close tour">×</button></div>
      <div className="progress mb-2" style={{ height: 5 }}><div className="progress-bar" role="progressbar" style={{ width: `${((tourIndex + 1) / tourItems.length) * 100}%` }} /></div>
      <h6>{activeTourItem.title}</h6><p className="small mb-3">{activeTourItem.description}</p>
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
        <div className="d-flex gap-2"><button className="btn btn-sm btn-outline-secondary" type="button" disabled={tourIndex === 0} onClick={() => setTourIndex((index) => index - 1)}>Previous</button><button className="btn btn-sm btn-primary" type="button" onClick={() => tourIndex + 1 >= tourItems.length ? finishTour() : setTourIndex((index) => index + 1)}>{tourIndex + 1 >= tourItems.length ? "Finish Tour" : "Next"}</button></div>
        <div className="d-flex gap-2"><button className="btn btn-sm btn-outline-secondary" type="button" onClick={() => { setPositionedTourItem(null); setTourIndex(0); setTourRun((run) => run + 1); }}>Restart</button><button className="btn btn-sm btn-link" type="button" onClick={finishTour}>Skip Tour</button></div>
      </div>
    </div>, document.body)}

    {guideOpen && createPortal(<div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4" style={{ zIndex: 1250, background: "rgba(15,23,42,.65)" }} role="dialog" aria-modal="true" aria-label={guide.title}>
      <div className="bg-white rounded-3 shadow-lg w-100 d-flex flex-column" style={{ maxWidth: 1000, maxHeight: "94dvh", minHeight: 0 }}>
        <div className="d-flex justify-content-between align-items-center border-bottom p-3 gap-2"><div><h5 className="mb-0">HRMS Project Guide</h5><small className="text-muted">{guide.title} · role-based instructions</small></div><button className="btn btn-sm btn-outline-secondary" type="button" onClick={() => setGuideOpen(false)}>Close</button></div>
        <div className="p-3 p-md-4 overflow-auto" style={{ minHeight: 0 }}>
          <div className="border-bottom pb-3 mb-3"><div className="small text-primary fw-semibold">HRMS PROJECT GUIDE</div><h2>{guide.title}</h2><p>{guide.intro}</p><p className="small text-muted mb-2">This guide is limited to pages visible to your signed-in role. Follow the actual field labels and validation messages shown by each page.</p>
            <div className="d-flex flex-wrap gap-2">
              <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => { setGuideOpen(false); setMapOpen(true); }}><i className="bi bi-map me-1" />Open HRMS Map</button>
              {guidePageOptions.some((item) => item.page === "wfh-attendance") && <button type="button" className="btn btn-sm btn-outline-primary" onClick={viewWfhGuidance}><i className="bi bi-journal-text me-1" />WFH Attendance Guidance</button>}
            </div></div>
          <label className="form-label fw-semibold" htmlFor="hrms-guide-search">Search the user guide</label>
          <input id="hrms-guide-search" className="form-control mb-3" value={guideSearch} onChange={(event) => setGuideSearch(event.target.value)} placeholder="Search module, page, feature or topic..." />
          <h6>Table of Contents</h6>
          <div className="row g-2 mb-4">{visibleGuideSections.map(([title], index) => <div className="col-12 col-md-6" key={title}><button type="button" className="btn btn-outline-secondary text-start w-100" onClick={() => { setGuideSectionOpen((current) => ({ ...current, [title]: true })); document.getElementById(`hrms-guide-section-${index}`)?.scrollIntoView({ behavior: "smooth", block: "start" }); }}>{index + 1}. {title}</button></div>)}</div>
          {visibleGuideSections.map(([title, body], index) => <section className="mb-4 border-bottom pb-3" key={title} id={`hrms-guide-section-${index}`}>
            <button className="btn btn-link text-decoration-none text-start fw-semibold p-0 mb-2" type="button" aria-expanded={guideSectionOpen[title] !== false} onClick={() => setGuideSectionOpen((current) => ({ ...current, [title]: current[title] === false }))}>{index + 1}. {title} <i className={`bi ${guideSectionOpen[title] === false ? "bi-chevron-down" : "bi-chevron-up"} ms-1`} /></button>
            {guideSectionOpen[title] !== false && <p className="mb-0" style={{ whiteSpace: "pre-line" }}>{body}</p>}
          </section>)}
          {!visibleGuideSections.length && <p className="text-muted">No guide topics match your search.</p>}
          <p className="small text-muted border-top pt-3">For request outcomes, the saved record and its approval history are authoritative. Role permissions, company policy and server-side validation govern actions.</p>
        </div>
        <div className="border-top p-3 d-flex flex-wrap justify-content-between align-items-center gap-2">
          <div className="small" role="status" aria-live="polite">{pdfMessage && <span className={pdfMessageOk ? "text-success" : "text-danger"}>{pdfMessage}</span>}</div>
          <div className="d-flex flex-wrap gap-2">
            <button className="btn btn-outline-primary" type="button" onClick={viewGuidePdf} disabled={pdfDownloading || pageOptionsLoading || !guidePageOptions.length}>
              <i className="bi bi-eye me-1" />View PDF
            </button>
            <button className="btn btn-primary" type="button" onClick={downloadGuidePdf} disabled={pdfDownloading || pageOptionsLoading || !guidePageOptions.length}>
              <i className={`bi ${pdfDownloading ? "bi-hourglass-split" : "bi-file-earmark-pdf"} me-1`} />
              {pdfDownloading ? "Generating PDF..." : "Download PDF"}
            </button>
          </div>
        </div>
      </div>
    </div>, document.body)}

    {mapOpen && <HrmsMap
      roleLabel={displayRoleLabel(role)}
      pageOptions={pageOptions}
      routeToPage={ROUTE_TO_PAGE}
      loading={pageOptionsLoading}
      onNavigate={(page) => navigateRef.current?.(page)}
      onClose={closeMap}
    />}

    {pdfViewer && <PdfDocumentViewer {...pdfViewer} onClose={closePdfViewer} />}
    {wfhGuidanceOpen && <WfhGuidanceViewer onClose={closeWfhGuidance} />}
  </>;
}

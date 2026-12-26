import { HRONE_API_BASE } from "../config/api.js";
import { isNativeApp } from "./pdfFiles.js";
import { openFileInApp, responseFileName, saveFileInApp } from "./nativeFiles.js";

const BASE = `${HRONE_API_BASE}/api/recruitment`;

export class RecruitmentApiError extends Error {
  constructor(message, { status = 0, detail = null } = {}) {
    super(message);
    this.name = "RecruitmentApiError";
    this.status = status;
    this.detail = detail;
  }
}

function token() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return session?.token || session?.access_token || "";
  } catch {
    return "";
  }
}

function errorMessage(detail, fallback) {
  if (typeof detail === "string") return detail;
  if (detail && typeof detail.message === "string") return detail.message;
  if (Array.isArray(detail) && detail[0]?.msg) {
    return detail.map((item) => String(item.msg).replace(/^Value error, /, "")).join(" ");
  }
  return fallback;
}

async function call(path, { method = "GET", body, signal, raw = false } = {}) {
  const t = token();
  if (!t) throw new RecruitmentApiError("Your session has expired. Please login again.", { status: 401 });
  const isForm = body instanceof FormData;
  let response;
  try {
    response = await fetch(`${BASE}${path}`, {
      method,
      signal,
      cache: "no-store",
      headers: {
        Authorization: `Bearer ${t}`,
        Accept: "application/json",
        ...(body && !isForm ? { "Content-Type": "application/json" } : {}),
      },
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
    });
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new RecruitmentApiError("Network error. Please check your connection.");
  }
  if (response.status === 401) window.dispatchEvent(new CustomEvent("hrms-authentication-expired"));
  if (raw && response.ok) return response;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new RecruitmentApiError(errorMessage(data.detail, `Request failed (${response.status}).`), {
      status: response.status,
      detail: data.detail ?? null,
    });
  }
  return data;
}

const qs = (params = {}) => {
  const query = new URLSearchParams(
    Object.entries(params).filter(([, value]) => value !== undefined && value !== null && value !== ""),
  ).toString();
  return query ? `?${query}` : "";
};
const id = (value) => encodeURIComponent(value);

/**
 * Open a protected file in a new tab. The tab is opened synchronously (still
 * inside the click), so popup blockers such as Safari's allow it; if it is
 * blocked anyway the file is downloaded instead. The mobile app has no tabs
 * and shows the file in its own viewer.
 */
async function openProtectedFile(path, fallbackName = "document") {
  const native = isNativeApp();
  const tab = native ? null : window.open("", "_blank");
  try {
    const response = await call(path, { raw: true });
    const blob = await response.blob();
    if (native) {
      await openFileInApp(blob, responseFileName(response, fallbackName));
      return;
    }
    const url = URL.createObjectURL(blob);
    if (tab) {
      tab.opener = null;
      tab.location.href = url;
    } else {
      const link = document.createElement("a");
      link.href = url;
      link.download = fallbackName;
      document.body.appendChild(link);
      link.click();
      link.remove();
    }
    window.setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (error) {
    tab?.close();
    throw error;
  }
}

export const getLookups = (options) => call("/lookups", options);
export const getDashboard = (scope = "mine", options) => call(`/dashboard${qs({ scope })}`, options);

export const listJobs = (params, options) => call(`/jobs${qs(params)}`, options);
export const getJob = (jobId) => call(`/jobs/${id(jobId)}`);
export const createJob = (payload) => call("/jobs", { method: "POST", body: payload });
export const updateJob = (jobId, payload) => call(`/jobs/${id(jobId)}`, { method: "PUT", body: payload });
export const changeJobStatus = (jobId, payload) => call(`/jobs/${id(jobId)}/status`, { method: "POST", body: payload });
export const getPipeline = (jobId, includeClosed = false, options) =>
  call(`/jobs/${id(jobId)}/pipeline${qs({ include_closed: includeClosed || undefined })}`, options);

export const listCandidates = (params, options) => call(`/candidates${qs(params)}`, options);
export const checkDuplicates = (params, options) => call(`/candidates/duplicates${qs(params)}`, options);
export const getCandidate = (candidateId, options) => call(`/candidates/${id(candidateId)}`, options);
export const createCandidate = (payload) => call("/candidates", { method: "POST", body: payload });
export const updateCandidate = (candidateId, payload) => call(`/candidates/${id(candidateId)}`, { method: "PUT", body: payload });
export const uploadResume = (candidateId, file) => {
  const form = new FormData();
  form.append("file", file);
  return call(`/candidates/${id(candidateId)}/resume`, { method: "POST", body: form });
};
export const openResume = (candidateId) => openProtectedFile(`/candidates/${id(candidateId)}/resume`, "resume");

export const addToJob = (candidateId, jobId) => call("/applications", { method: "POST", body: { candidate_id: candidateId, job_id: jobId } });
export const moveApplication = (applicationId, payload) => call(`/applications/${id(applicationId)}/move`, { method: "POST", body: payload });
export const updateApplication = (applicationId, payload) => call(`/applications/${id(applicationId)}`, { method: "PATCH", body: payload });
export const addNote = (applicationId, note) => call(`/applications/${id(applicationId)}/notes`, { method: "POST", body: { note } });
export const logCall = (applicationId, payload) => call(`/applications/${id(applicationId)}/calls`, { method: "POST", body: payload });

export const listFollowups = (params, options) => call(`/followups${qs(params)}`, options);
export const createFollowup = (applicationId, payload) => call(`/applications/${id(applicationId)}/followups`, { method: "POST", body: payload });
export const completeFollowup = (followupId, note) => call(`/followups/${id(followupId)}/complete`, { method: "POST", body: { note } });
export const cancelFollowup = (followupId, note) => call(`/followups/${id(followupId)}/cancel`, { method: "POST", body: { note } });
export const rescheduleFollowup = (followupId, dueAt, note) =>
  call(`/followups/${id(followupId)}/reschedule`, { method: "POST", body: { due_at: dueAt, note } });

// ---- Interviews (Phase 2) ----
export const getApplicationInterviews = (applicationId, options) => call(`/applications/${id(applicationId)}/interviews`, options);
export const checkInterviewConflicts = (payload, options) => call("/interviews/conflicts", { method: "POST", body: payload, ...options });
export const scheduleInterview = (applicationId, payload) => call(`/applications/${id(applicationId)}/interviews`, { method: "POST", body: payload });
export const rescheduleInterview = (interviewId, payload) => call(`/interviews/${id(interviewId)}/reschedule`, { method: "POST", body: payload });
export const cancelInterview = (interviewId, payload) => call(`/interviews/${id(interviewId)}/cancel`, { method: "POST", body: payload });
export const markNoShow = (interviewId, payload) => call(`/interviews/${id(interviewId)}/no-show`, { method: "POST", body: payload });
export const recordInterviewResult = (interviewId, payload) => call(`/interviews/${id(interviewId)}/result`, { method: "POST", body: payload });
export const submitInterviewFeedback = (interviewId, payload) => call(`/interviews/${id(interviewId)}/feedback`, { method: "POST", body: payload });
export const getInterview = (interviewId, options) => call(`/interviews/${id(interviewId)}`, options);
export const listMyInterviews = (bucket = "upcoming", options) => call(`/interviews/mine${qs({ bucket })}`, options);
export const getMyInterviewSummary = (options) => call("/interviews/mine/summary", options);
export const listInterviews = (params, options) => call(`/interviews${qs(params)}`, options);
export const openInterviewResume = (interviewId) => openProtectedFile(`/interviews/${id(interviewId)}/resume`, "resume");

// ---- Offers, pre-boarding & conversion (Phase 3) ----
export const listOffers = (applicationId, options) => call(`/applications/${id(applicationId)}/offers`, options);
export const createOffer = (applicationId, payload) => call(`/applications/${id(applicationId)}/offers`, { method: "POST", body: payload });
export const decideOfferApproval = (offerId, payload) => call(`/offers/${id(offerId)}/approval`, { method: "POST", body: payload });
export const sendOffer = (offerId) => call(`/offers/${id(offerId)}/send`, { method: "POST" });
export const resendOfferLink = (offerId) => call(`/offers/${id(offerId)}/resend-link`, { method: "POST" });
export const withdrawOffer = (offerId, reason) => call(`/offers/${id(offerId)}/withdraw`, { method: "POST", body: { reason } });
export const openOfferPdf = (offerId) => openProtectedFile(`/offers/${id(offerId)}/pdf`, "offer-letter.pdf");
export const getPreboarding = (applicationId, options) => call(`/applications/${id(applicationId)}/preboarding`, options);
export const reviewPreboardingDocument = (preboardingId, key, payload) =>
  call(`/preboarding/${id(preboardingId)}/documents/${id(key)}/review`, { method: "POST", body: payload });
export const uploadPreboardingDocument = (preboardingId, key, file) => {
  const form = new FormData();
  form.append("file", file);
  return call(`/preboarding/${id(preboardingId)}/documents/${id(key)}`, { method: "POST", body: form });
};
export const reopenPreboarding = (preboardingId) => call(`/preboarding/${id(preboardingId)}/reopen`, { method: "POST" });
export const openPreboardingDocument = (preboardingId, key) => openProtectedFile(`/preboarding/${id(preboardingId)}/documents/${id(key)}`, key);
export const getConversion = (applicationId, options) => call(`/applications/${id(applicationId)}/conversion`, options);
export const convertToEmployee = (applicationId, payload) => call(`/applications/${id(applicationId)}/convert`, { method: "POST", body: payload });

// ---- Phase 4: requisitions, referrals, bulk import, reports ----
export const getRequisitionEligibility = (options) => call("/requisitions/eligibility", options);
export const getRequisitionLookups = (options) => call("/requisitions/lookups", options);
export const listRequisitions = (params, options) => call(`/requisitions${qs(params)}`, options);
export const createRequisition = (payload) => call("/requisitions", { method: "POST", body: payload });
export const decideRequisition = (requisitionId, payload) => call(`/requisitions/${id(requisitionId)}/decision`, { method: "POST", body: payload });
export const cancelRequisition = (requisitionId, reason) => call(`/requisitions/${id(requisitionId)}/cancel`, { method: "POST", body: { reason } });
export const convertRequisition = (requisitionId, payload) => call(`/requisitions/${id(requisitionId)}/convert`, { method: "POST", body: payload });

export const listReferralJobs = (options) => call("/referrals/jobs", options);
export const listMyReferrals = (options) => call("/referrals/mine", options);
export const submitReferral = (fields, resume) => {
  const form = new FormData();
  Object.entries(fields).forEach(([key, value]) => { if (value !== undefined && value !== null && value !== "") form.append(key, value); });
  if (resume) form.append("resume", resume);
  return call("/referrals", { method: "POST", body: form });
};

export const previewImport = (file, defaultSource) => {
  const form = new FormData();
  form.append("file", file);
  return call(`/candidates/import/preview${qs({ default_source: defaultSource })}`, { method: "POST", body: form });
};
export const commitImport = (payload) => call("/candidates/import/commit", { method: "POST", body: payload });

async function download(path, fallbackName) {
  const response = await call(path, { raw: true });
  const disposition = response.headers.get("Content-Disposition") || "";
  const name = /filename="?([^";]+)"?/.exec(disposition)?.[1] || fallbackName;
  const blob = await response.blob();
  if (isNativeApp()) {
    await saveFileInApp(blob, name);
    return;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 60000);
}
export const downloadImportTemplate = () => download("/candidates/import/template", "candidate-import-template.xlsx");
export const getReport = (params, options) => call(`/reports${qs(params)}`, options);
export const downloadReport = (params) => download(`/reports/export.xlsx${qs(params)}`, "recruitment-report.xlsx");

// ---- Review queue: careers applications / referrals matching an existing candidate ----
export const listSubmissions = (status = "pending", options) => call(`/submissions${qs({ status })}`, options);
export const addSubmissionToJob = (submissionId, note) => call(`/submissions/${id(submissionId)}/add`, { method: "POST", body: { note: note || null } });
export const dismissSubmission = (submissionId, note) => call(`/submissions/${id(submissionId)}/dismiss`, { method: "POST", body: { note: note || null } });
export const openSubmissionResume = (submissionId) => openProtectedFile(`/submissions/${id(submissionId)}/resume`, "resume");
export const confirmPreboarding = (preboardingId) => call(`/preboarding/${id(preboardingId)}/confirm`, { method: "POST" });

// ---- Phase 5: AI resume parsing & calendar sync ----
export const parseResume = (file) => {
  const form = new FormData();
  form.append("file", file);
  return call("/candidates/parse-resume", { method: "POST", body: form });
};
export const getIntegrationStatus = (options) => call("/integrations/status", options);
export const testCalendarConnection = () => call("/integrations/calendar/test", { method: "POST" });

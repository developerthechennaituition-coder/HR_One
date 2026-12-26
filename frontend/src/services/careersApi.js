// Public careers page: no login.
import { HRONE_API_BASE } from "../config/api.js";

const BASE = `${HRONE_API_BASE}/api/public/recruitment/careers`;

async function request(path, init = {}) {
  let response;
  try {
    response = await fetch(`${BASE}${path}`, { cache: "no-store", headers: { Accept: "application/json" }, ...init });
  } catch {
    throw new Error("Network error. Please check your connection and try again.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data.detail;
    const error = new Error(typeof detail === "string" ? detail
      : Array.isArray(detail) ? detail.map((item) => String(item.msg || "").replace(/^Value error, /, "")).join(" ")
        : `Something went wrong (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return data;
}

export const listCareerJobs = () => request("/jobs");
export const getCareerJob = (jobCode) => request(`/jobs/${encodeURIComponent(jobCode)}`);
export const applyForJob = (jobCode, fields, resume) => {
  const form = new FormData();
  Object.entries(fields).forEach(([key, value]) => { if (value !== undefined && value !== null && value !== "") form.append(key, String(value)); });
  form.append("resume", resume);
  return request(`/jobs/${encodeURIComponent(jobCode)}/apply`, { method: "POST", body: form });
};

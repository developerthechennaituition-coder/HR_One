// Candidate portal: no login. The private token from the offer email identifies the offer.
import { HRONE_API_BASE } from "../config/api.js";

const BASE = `${HRONE_API_BASE}/api/public/recruitment/portal`;

export class PortalError extends Error {
  constructor(message, { status = 0, detail = null } = {}) {
    super(message);
    this.status = status;
    this.detail = detail;
  }
}

async function request(token, path = "", { method = "GET", body } = {}) {
  const isForm = body instanceof FormData;
  let response;
  try {
    response = await fetch(`${BASE}/${encodeURIComponent(token)}${path}`, {
      method,
      cache: "no-store",
      headers: { Accept: "application/json", ...(body && !isForm ? { "Content-Type": "application/json" } : {}) },
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
    });
  } catch {
    throw new PortalError("Network error. Please check your connection and try again.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data.detail;
    const message = typeof detail === "string" ? detail
      : detail?.message ? detail.message
        : Array.isArray(detail) ? detail.map((item) => String(item.msg || "").replace(/^Value error, /, "")).join(" ")
          : `Something went wrong (${response.status}).`;
    throw new PortalError(message, { status: response.status, detail });
  }
  return data;
}

export const loadPortal = (token) => request(token);
export const respondToOffer = (token, payload) => request(token, "/respond", { method: "POST", body: payload });
export const savePortalDetails = (token, payload) => request(token, "/details", { method: "PUT", body: payload });
export const uploadPortalDocument = (token, key, file) => {
  const form = new FormData();
  form.append("file", file);
  return request(token, `/documents/${encodeURIComponent(key)}`, { method: "POST", body: form });
};
export const submitPortal = (token) => request(token, "/submit", { method: "POST" });
export const offerPdfUrl = (token) => `${BASE}/${encodeURIComponent(token)}/offer.pdf`;

// Employee Documents API: identity proofs, education certificates, experience letters.
import { HRONE_API_BASE } from "../config/api.js";
import { authenticatedFetch } from "./authenticatedFetch.js";
import { isNativeApp } from "./pdfFiles.js";
import { openFileInApp } from "./nativeFiles.js";

const API_URL = `${HRONE_API_BASE}/api/employee-documents`;

async function request(path, options = {}) {
  const response = await authenticatedFetch(`${API_URL}${path}`, {
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.json ? { "Content-Type": "application/json" } : {}),
    },
    body: options.json ? JSON.stringify(options.json) : options.body,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    throw new Error(
      Array.isArray(detail)
        ? detail.map((item) => item.msg).join("; ")
        : detail || `Request failed (${response.status})`,
    );
  }
  return data;
}

export const getDocumentCatalog = () => request("/catalog");
export const getMyDocuments = () => request("/me");
export const getEmployeeDocuments = (userId, includeArchived = false) =>
  request(`/employees/${encodeURIComponent(userId)}${includeArchived ? "?include_archived=true" : ""}`);
export const getPendingDocuments = () => request("/pending");
export const getDocumentAccessLog = (userId) => request(`/employees/${encodeURIComponent(userId)}/access-log`);
export const reviewDocument = (id, decision, remark) =>
  request(`/${id}/review`, { method: "POST", json: { decision, remark: remark || null } });
export const deleteDocument = (id) => request(`/${id}`, { method: "DELETE" });

/** Upload a file. `userId` empty = the signed-in employee's own documents. */
export function uploadDocument(userId, file, fields) {
  const form = new FormData();
  form.append("file", file);
  Object.entries(fields).forEach(([key, value]) => {
    if (value !== null && value !== undefined && String(value).trim() !== "") form.append(key, value);
  });
  return request(userId ? `/employees/${encodeURIComponent(userId)}` : "/me", { method: "POST", body: form });
}

/** Open a document in a new tab, or in the mobile app's viewer (the file is fetched with the session token). */
export async function openDocumentFile(doc) {
  // Open the tab first so the browser does not treat it as an unrequested pop-up.
  const native = isNativeApp();
  const tab = native ? null : window.open("", "_blank");
  try {
    const response = await authenticatedFetch(`${API_URL}/${doc.id}/file`);
    if (!response.ok) {
      const data = await response.json().catch(() => null);
      throw new Error(data?.detail || `Could not open the document (${response.status})`);
    }
    const blob = await response.blob();
    if (native) {
      await openFileInApp(blob, doc.file_name);
      return;
    }
    const url = URL.createObjectURL(blob);
    if (tab) {
      tab.location.href = url;
    } else {
      const link = document.createElement("a");
      link.href = url;
      link.download = doc.file_name || "document";
      document.body.appendChild(link);
      link.click();
      link.remove();
    }
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  } catch (error) {
    tab?.close();
    throw error;
  }
}

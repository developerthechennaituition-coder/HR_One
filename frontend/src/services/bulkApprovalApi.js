import { HRONE_API_BASE } from "../config/api.js";

// Bulk approve / reject endpoints. Each one runs the module's normal
// single-request checks for every selected id and returns
// { action, total, succeeded, failed, results: [{ id, ok, error }] }.
export const BULK_ENDPOINTS = {
  leave: "/api/leave/requests/bulk-decision",
  permission: "/api/leave/permissions/bulk-decision",
  weeklyOff: "/api/attendance-requests/weekly-offs/bulk-decision",
  timeAdjustment: "/api/time-adjustments/bulk-decision",
  attendanceRequest: "/api/attendance-requests/bulk-respond",
};

export const MAX_BULK_ITEMS = 100;

function token() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return session?.token || session?.access_token || "";
  } catch {
    return "";
  }
}

export function currentUserId() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return String(session?.user?.id || session?.user?._id || "");
  } catch {
    return "";
  }
}

function errorText(detail, fallback) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((item) => String(item?.msg || "").replace(/^Value error, /, "")).filter(Boolean).join(" ") || fallback;
  return fallback;
}

export async function submitBulkDecision(module, { ids, action, remarks }) {
  const path = BULK_ENDPOINTS[module];
  if (!path) throw new Error(`Unknown bulk approval module: ${module}`);
  const authToken = token();
  if (!authToken) throw new Error("Your session has expired. Please login again.");
  const response = await fetch(`${HRONE_API_BASE}${path}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${authToken}`, "Content-Type": "application/json" },
    body: JSON.stringify({ ids, action, remarks: remarks?.trim() || null }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401) throw new Error("Your session has expired. Please login again.");
    throw new Error(errorText(data?.detail, "Unable to complete the bulk action."));
  }
  return data;
}

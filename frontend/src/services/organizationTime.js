import { HRONE_API_BASE } from "../config/api.js";

let organizationTimezone = "Asia/Kolkata";
let loadPromise = null;
export const getOrganizationTimezone = () => organizationTimezone;
export async function loadOrganizationTimezone() {
  if (loadPromise) return loadPromise;
  loadPromise = (async () => {
    try {
      const response = await fetch(`${HRONE_API_BASE}/api/system/time`, { cache: "no-store", headers: { Accept: "application/json" }, signal: AbortSignal.timeout(3000) });
      if (response.ok) {
        const data = await response.json();
        if (typeof data?.timezone === "string" && data.timezone.trim()) organizationTimezone = data.timezone.trim();
      }
    } catch { /* Keep the documented Asia/Kolkata default until the API is reachable. */ }
    return organizationTimezone;
  })();
  return loadPromise;
}

export const getOrganizationTimezoneLabel = (date = new Date()) =>
  new Intl.DateTimeFormat("en-IN", { timeZone: organizationTimezone, timeZoneName: "short" })
    .formatToParts(date).find((part) => part.type === "timeZoneName")?.value || organizationTimezone;

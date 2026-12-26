import { getOrganizationTimezone } from "../../services/organizationTime.js";

export const STAGE_TONES = {
  applied: "secondary",
  screening: "info",
  shortlisted: "primary",
  interview: "primary",
  hr_round: "warning",
  selected: "success",
  offered: "success",
  offer_accepted: "success",
  joined: "dark",
};
export const STATUS_TONES = { active: "success", on_hold: "warning", rejected: "danger", withdrawn: "secondary" };
export const STAGE_ORDER = ["applied", "screening", "shortlisted", "interview", "hr_round", "selected", "offered", "offer_accepted", "joined"];
export const POST_SELECTION = new Set(["offered", "offer_accepted", "joined"]);

function tz() {
  return getOrganizationTimezone() || "Asia/Kolkata";
}

export function formatDateTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-IN", {
    timeZone: tz(), day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}

export function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value.length === 10 ? `${value}T00:00:00` : value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-IN", { timeZone: value.length === 10 ? undefined : tz(), day: "2-digit", month: "short", year: "numeric" }).format(date);
}

export function formatTime(value) {
  if (!value) return "";
  return new Intl.DateTimeFormat("en-IN", { timeZone: tz(), hour: "2-digit", minute: "2-digit" }).format(new Date(value));
}

/** Parts of "now" in the organization timezone. */
function orgParts(date = new Date()) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-CA", {
      timeZone: tz(), year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23", weekday: "short",
    }).formatToParts(date).map((part) => [part.type, part.value]),
  );
  return parts;
}

const pad = (value) => String(value).padStart(2, "0");

/** A datetime-local value ("YYYY-MM-DDTHH:mm") expressed in the organization timezone. */
export function orgLocalInput(date = new Date()) {
  const p = orgParts(date);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
}

export function orgLocalInputFromIso(value) {
  return value ? orgLocalInput(new Date(value)) : "";
}

function shiftDays(dateString, days) {
  const [year, month, day] = dateString.split("-").map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, day + days));
  return `${shifted.getUTCFullYear()}-${pad(shifted.getUTCMonth() + 1)}-${pad(shifted.getUTCDate())}`;
}

/** Quick follow-up presets. Values are org-local datetime-local strings (the API reads them as org time). */
export function followupPresets() {
  const now = new Date();
  const p = orgParts(now);
  const today = `${p.year}-${p.month}-${p.day}`;
  const weekday = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].indexOf(p.weekday);
  const daysToMonday = ((8 - weekday) % 7) || 7;
  const presets = [
    { label: "In 1 hour", value: orgLocalInput(new Date(now.getTime() + 60 * 60 * 1000)) },
    { label: "Today 5 PM", value: `${today}T17:00`, hide: Number(p.hour) >= 17 },
    { label: "Tomorrow 11 AM", value: `${shiftDays(today, 1)}T11:00` },
    { label: "In 2 days", value: `${shiftDays(today, 2)}T11:00` },
    { label: "Next Monday", value: `${shiftDays(today, daysToMonday)}T11:00` },
  ];
  return presets.filter((preset) => !preset.hide);
}

export function formatCtc(value) {
  if (value === null || value === undefined || value === "") return "—";
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "—";
  if (amount >= 100000) return `₹${(amount / 100000).toFixed(amount % 100000 === 0 ? 0 : 1)} L`;
  return `₹${amount.toLocaleString("en-IN")}`;
}

export function formatExperience(value) {
  if (value === null || value === undefined || value === "") return "—";
  return `${Number(value)} yr${Number(value) === 1 ? "" : "s"}`;
}

export function whatsappNumber(mobile) {
  const digits = String(mobile || "").replace(/\D/g, "");
  return digits.length === 10 ? `91${digits}` : digits;
}


export const RECOMMENDATIONS = [
  { key: "strong_hire", label: "Strong hire", tone: "success" },
  { key: "hire", label: "Hire", tone: "primary" },
  { key: "hold", label: "Hold", tone: "warning" },
  { key: "no_hire", label: "No hire", tone: "danger" },
];
export const RECOMMENDATION_TONES = Object.fromEntries(RECOMMENDATIONS.map((item) => [item.key, item.tone]));
export const INTERVIEW_STATUS_TONES = { scheduled: "primary", completed: "success", cancelled: "secondary", no_show: "danger" };
export const RESULT_TONES = { pass: "success", hold: "warning", fail: "danger" };
export const SCORE_LABELS = { 1: "Poor", 2: "Below average", 3: "Average", 4: "Good", 5: "Excellent" };

/** "Mon, 05 Jan · 11:00 AM – 12:00 PM" in the organization timezone. */
export function formatSlot(start, end) {
  if (!start) return "—";
  const zone = tz();
  const day = new Intl.DateTimeFormat("en-IN", { timeZone: zone, weekday: "short", day: "2-digit", month: "short" }).format(new Date(start));
  const time = (value) => new Intl.DateTimeFormat("en-IN", { timeZone: zone, hour: "2-digit", minute: "2-digit" }).format(new Date(value));
  return `${day} · ${time(start)}${end ? ` – ${time(end)}` : ""}`;
}

/** YYYY-MM-DD of a date in the organization timezone. */
export function orgDateKey(value) {
  return orgLocalInput(new Date(value)).slice(0, 10);
}

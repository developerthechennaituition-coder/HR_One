// Shared labels and formatting for Employee Documents screens.

export const STATUS_BADGES = {
  uploaded: ["Awaiting verification", "warning"],
  verified: ["Verified", "success"],
  rejected: ["Re-upload requested", "danger"],
  missing: ["Not uploaded", "secondary"],
};
export const SOURCE_LABELS = { self: "Employee", hr: "HR", preboarding: "Pre-boarding" };
export const ACTION_LABELS = { viewed: "Viewed", deleted: "Deleted" };

export function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value.length === 10 ? `${value}T00:00:00` : value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
}

export function formatSize(bytes) {
  if (!bytes) return "";
  return bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function documentName(doc) {
  return doc.title ? `${doc.doc_type_label} · ${doc.title}` : doc.doc_type_label;
}

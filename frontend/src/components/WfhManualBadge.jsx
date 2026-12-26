// Marks an attendance day that has a manual WFH check-in or check-out (made
// after repeated face verification failures and approved by the employee's
// manager). `summary` is the record's `wfh_manual` from the backend:
// { status: "pending" | "approved" | "rejected", label, punches, removed_sessions }.

const STYLES = {
  pending: { badge: "text-bg-warning", text: "Manual WFH · awaiting approval" },
  approved: { badge: "text-bg-primary", text: "Manual WFH · approved" },
  rejected: { badge: "text-bg-danger", text: "Manual WFH · rejected" },
};

export default function WfhManualBadge({ summary, detailed = false, className = "" }) {
  if (!summary) return null;
  const style = STYLES[summary.status] || STYLES.pending;
  return (
    <span className={className}>
      <span className={`badge ${style.badge}`} title={summary.label}>{style.text}</span>
      {detailed && summary.label && <span className="d-block small text-muted mt-1">{summary.label}</span>}
    </span>
  );
}

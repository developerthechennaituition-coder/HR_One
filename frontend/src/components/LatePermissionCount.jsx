// Current-month WFH Late Permission count, as returned by the Leave API
// (`late_permission_month_summary` / `summary`). One rendering for the
// employee Permission page and every approval view, so the numbers match.
function LatePermissionCount({ summary, className = "" }) {
  if (!summary) return null;
  const breakdown = `${summary.approved || 0} approved · ${summary.pending || 0} pending · ${summary.rejected || 0} rejected`;
  return (
    <span
      className={`badge rounded-pill text-bg-light border text-dark fw-normal ${className}`.trim()}
      title={`${summary.month_label || summary.month}: ${breakdown} (${summary.timezone || "organization time"})`}
    >
      <i className="bi bi-clock-history me-1" aria-hidden="true" />
      Late Permissions ({summary.month_label || summary.month}): <strong>{summary.total || 0}</strong>
    </span>
  );
}

export default LatePermissionCount;

import { STATUS_BADGES } from "./documentUtils.js";

export default function StatusBadge({ status }) {
  const [label, tone] = STATUS_BADGES[status] || [status, "secondary"];
  return <span className={`badge text-bg-${tone}`}>{label}</span>;
}

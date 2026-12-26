import { useCallback, useEffect, useState } from "react";
import { cancelFollowup, completeFollowup, listFollowups, rescheduleFollowup } from "../../services/recruitmentApi.js";
import { ContactLinks, EmptyState, StageBadge } from "./shared.jsx";
import { followupPresets, formatDateTime } from "./format.js";
import Pagination from "../Pagination.jsx";

const BUCKETS = [
  { key: "overdue", label: "Overdue", icon: "exclamation-circle" },
  { key: "today", label: "Today", icon: "calendar-day" },
  { key: "upcoming", label: "Upcoming", icon: "calendar-week" },
  { key: "done", label: "Closed", icon: "check2-circle" },
];

export function FollowupRow({ item, onOpenCandidate, onChanged, showActions = true }) {
  const [rescheduling, setRescheduling] = useState(false);
  const [due, setDue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const act = async (fn) => {
    setBusy(true);
    setError("");
    try { await fn(); setRescheduling(false); onChanged?.(); } catch (actError) { setError(actError.message); } finally { setBusy(false); }
  };
  const pending = item.status === "pending";
  return (
    <li className={`list-group-item ${item.is_overdue ? "recruitment-overdue" : ""}`}>
      <div className="d-flex flex-wrap justify-content-between gap-2 align-items-start">
        <div className="min-w-0">
          <button type="button" className="btn btn-link p-0 fw-semibold text-start" onClick={() => onOpenCandidate(item.candidate?.id, item.application?.id, "activity")}>
            {item.candidate?.name || "Candidate"}
          </button>
          <span className="small text-muted ms-2">{item.job?.job_code} · {item.job?.title}</span>
          <div className="small d-flex flex-wrap gap-2 align-items-center mt-1">
            <span className={item.is_overdue ? "text-danger fw-semibold" : ""}><i className="bi bi-alarm me-1" aria-hidden="true" />{formatDateTime(item.due_at)}</span>
            <span className="badge text-bg-light border">{item.type_label}</span>
            {item.application && <StageBadge stage={item.application.stage} label={item.application.stage_label} />}
            {item.application?.unanswered_calls >= 3 && <span className="badge text-bg-danger">{item.application.unanswered_calls}× no answer</span>}
            {item.assigned_to_user && <span className="text-muted">{item.assigned_to_user.name}</span>}
            {!pending && <span className="text-muted">{item.status === "done" ? "Done" : "Cancelled"} {formatDateTime(item.closed_at)}</span>}
          </div>
          {item.note && <div className="small mt-1">{item.note}</div>}
          {item.close_note && <div className="small text-muted fst-italic">{item.close_note}</div>}
        </div>
        <div className="d-flex flex-wrap gap-1 align-items-center">
          <ContactLinks mobile={item.candidate?.mobile} email={item.candidate?.email} compact />
          {showActions && pending && (
            <>
              <button type="button" className="btn btn-sm btn-primary" onClick={() => onOpenCandidate(item.candidate?.id, item.application?.id, "activity")}>Log call</button>
              <button type="button" className="btn btn-sm btn-outline-success" disabled={busy} onClick={() => act(() => completeFollowup(item.id))}>Done</button>
              <button type="button" className="btn btn-sm btn-outline-secondary" disabled={busy} onClick={() => setRescheduling((value) => !value)}>Reschedule</button>
              <button type="button" className="btn btn-sm btn-outline-danger" disabled={busy} aria-label="Cancel follow-up" onClick={() => act(() => cancelFollowup(item.id))}><i className="bi bi-x-lg" aria-hidden="true" /></button>
            </>
          )}
        </div>
      </div>
      {rescheduling && (
        <div className="d-flex flex-wrap gap-1 mt-2 align-items-center">
          {followupPresets().map((preset) => (
            <button key={preset.label} type="button" className="btn btn-sm btn-outline-primary" disabled={busy} onClick={() => act(() => rescheduleFollowup(item.id, preset.value))}>{preset.label}</button>
          ))}
          <input aria-label="Custom follow-up date and time" type="datetime-local" className="form-control form-control-sm w-auto" value={due} onChange={(event) => setDue(event.target.value)} />
          <button type="button" className="btn btn-sm btn-primary" disabled={busy || !due} onClick={() => act(() => rescheduleFollowup(item.id, due))}>Save</button>
        </div>
      )}
      {error && <div className="small text-danger mt-1" role="alert">{error}</div>}
    </li>
  );
}

export default function FollowUpsTab({ onOpenCandidate, refreshKey, onChanged }) {
  const [bucket, setBucket] = useState("overdue");
  const [scope, setScope] = useState("mine");
  const [page, setPage] = useState(1);
  const [data, setData] = useState({ items: [], total: 0, page_size: 50 });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = useCallback(async (signal) => {
    setLoading(true);
    try {
      setData(await listFollowups({ bucket, scope, page, page_size: 50 }, { signal }));
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    } finally {
      setLoading(false);
    }
  }, [bucket, scope, page]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, refreshKey]);

  return (
    <div className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4">
        <div className="d-flex flex-wrap justify-content-between gap-2 mb-3">
          <div className="btn-group" role="group" aria-label="Follow-up period">
            {BUCKETS.map((item) => (
              <button key={item.key} type="button" className={`btn btn-sm ${bucket === item.key ? "btn-primary" : "btn-outline-primary"}`} aria-pressed={bucket === item.key}
                onClick={() => { setBucket(item.key); setPage(1); }}>
                <i className={`bi bi-${item.icon} me-1`} aria-hidden="true" />{item.label}
              </button>
            ))}
          </div>
          <div className="btn-group" role="group" aria-label="Whose follow-ups">
            {[["mine", "Mine"], ["all", "Everyone"]].map(([key, label]) => (
              <button key={key} type="button" className={`btn btn-sm ${scope === key ? "btn-secondary" : "btn-outline-secondary"}`} aria-pressed={scope === key}
                onClick={() => { setScope(key); setPage(1); }}>{label}</button>
            ))}
          </div>
        </div>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        {loading && data.items.length === 0 ? (
          <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading follow-ups" /></div>
        ) : data.items.length === 0 ? (
          <EmptyState icon="check2-all">{bucket === "overdue" ? "Nothing overdue. Nice work!" : "No follow-ups here."}</EmptyState>
        ) : (
          <ul className="list-group">
            {data.items.map((item) => (
              <FollowupRow key={item.id} item={item} onOpenCandidate={onOpenCandidate} onChanged={() => { onChanged(); }} />
            ))}
          </ul>
        )}
        <Pagination page={page} totalItems={data.total || 0} pageSize={data.page_size || 50} onPageChange={setPage} />
      </div>
    </div>
  );
}

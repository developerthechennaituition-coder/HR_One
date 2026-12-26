import { useCallback, useEffect, useState } from "react";
import { addSubmissionToJob, dismissSubmission, listSubmissions, openSubmissionResume } from "../../services/recruitmentApi.js";
import { EmptyState, Modal } from "./shared.jsx";
import { formatDateTime } from "./format.js";

/**
 * Careers applications and referrals whose mobile/email matched an existing
 * candidate. They never touch that profile automatically; HR decides here.
 */
export default function SubmissionsReview({ onOpenCandidate, onChanged, refreshKey }) {
  const [data, setData] = useState({ items: [], pending: 0 });
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    try { setData(await listSubmissions("pending")); } catch (loadError) { setError(loadError.message); }
  }, []);
  useEffect(() => { void load(); }, [load, refreshKey]);

  const act = async (item, fn) => {
    setBusy(item.id);
    setError("");
    try { await fn(); await load(); onChanged?.(); } catch (actError) { setError(actError.message); } finally { setBusy(""); }
  };

  if (!data.pending) return null;
  return (
    <>
      <div className="alert alert-warning d-flex flex-wrap justify-content-between align-items-center gap-2 py-2" role="status">
        <span><i className="bi bi-person-exclamation me-1" aria-hidden="true" />{data.pending} application{data.pending === 1 ? "" : "s"} matched an existing candidate and need{data.pending === 1 ? "s" : ""} your review.</span>
        <button type="button" className="btn btn-sm btn-warning" onClick={() => setOpen(true)}>Review</button>
      </div>
      {open && (
        <Modal title="Applications to review" subtitle="The contact details match an existing candidate. Nothing was changed on that profile." onClose={() => setOpen(false)} size="xl" labelId="submissions-title">
          {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
          {!data.items.length ? <EmptyState icon="check2-all">All reviewed.</EmptyState> : (
            <ul className="list-group">
              {data.items.map((item) => (
                <li key={item.id} className="list-group-item">
                  <div className="row g-2">
                    <div className="col-12 col-md-5">
                      <div className="small text-muted">Submitted {formatDateTime(item.created_at)} via {item.channel === "referral" ? `referral by ${item.referrer?.name || "an employee"}` : "the careers page"}</div>
                      <div className="fw-semibold">{item.name}</div>
                      <div className="small">{item.mobile}{item.email ? ` · ${item.email}` : ""}</div>
                      <div className="small text-muted">{[item.current_company, item.total_experience != null ? `${item.total_experience} yrs` : null, item.current_location, item.relationship].filter(Boolean).join(" · ")}</div>
                      {item.note && <div className="small recruitment-prewrap">{item.note}</div>}
                    </div>
                    <div className="col-12 col-md-4">
                      <div className="small text-muted">Matches existing candidate</div>
                      <button type="button" className="btn btn-link p-0 fw-semibold" onClick={() => { setOpen(false); onOpenCandidate(item.matched_candidate.id); }}>{item.matched_candidate.name}</button>
                      <div className="small">{item.matched_candidate.mobile}{item.matched_candidate.email ? ` · ${item.matched_candidate.email}` : ""}</div>
                      <div className="small text-muted">For {item.job.job_code} · {item.job.title}{item.job.status !== "open" ? " (closed)" : ""}</div>
                      {item.already_in_job && <div className="small text-success">Already in this job's pipeline</div>}
                    </div>
                    <div className="col-12 col-md-3 d-flex flex-wrap gap-1 justify-content-md-end align-items-start">
                      {item.has_resume && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => openSubmissionResume(item.id).catch((openError) => setError(openError.message))}>Resume</button>}
                      {!item.already_in_job && item.job.status === "open" && (
                        <button type="button" className="btn btn-sm btn-primary" disabled={busy === item.id} onClick={() => act(item, () => addSubmissionToJob(item.id))}>Same person — add to job</button>
                      )}
                      <button type="button" className="btn btn-sm btn-outline-danger" disabled={busy === item.id} onClick={() => act(item, () => dismissSubmission(item.id))}>Dismiss</button>
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </Modal>
      )}
    </>
  );
}

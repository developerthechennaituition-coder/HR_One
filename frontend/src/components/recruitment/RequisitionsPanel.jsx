import { useCallback, useEffect, useState } from "react";
import {
  cancelRequisition, convertRequisition, createRequisition, decideRequisition, getRequisitionEligibility,
  getRequisitionLookups, listRequisitions,
} from "../../services/recruitmentApi.js";
import { EmptyState, Modal } from "./shared.jsx";
import { formatCtc, formatDate, formatDateTime } from "./format.js";
import JobFormModal from "./JobFormModal.jsx";

const STATUS_TONES = { pending_hod: "warning", pending_hr: "warning", approved: "success", rejected: "danger", cancelled: "secondary", converted: "primary" };

function RequisitionFormModal({ meta, onClose, onSaved }) {
  const [form, setForm] = useState({
    title: "", department_id: "", designation_id: "", headcount: 1, reason: "new_position", replacing: "", justification: "",
    budget_min: "", budget_max: "", experience_min: "", experience_max: "", skills: "", location: "", work_mode: "Work From Office",
    employment_type: "Full Time", priority: "Medium", target_date: "", hod_id: meta.default_hod_id || "",
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (field) => (event) => setForm((current) => ({ ...current, [field]: event.target.value }));
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    const number = (value) => (value === "" ? null : Number(value));
    try {
      const saved = await createRequisition({
        ...form, headcount: Number(form.headcount) || 1,
        department_id: form.department_id || null, designation_id: form.designation_id || null, hod_id: form.hod_id || null,
        budget_min: number(form.budget_min), budget_max: number(form.budget_max),
        experience_min: number(form.experience_min), experience_max: number(form.experience_max),
        skills: form.skills.split(",").map((item) => item.trim()).filter(Boolean),
        replacing: form.reason === "replacement" ? form.replacing.trim() : null,
        location: form.location.trim() || null, target_date: form.target_date || null,
      });
      onSaved(saved);
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };
  const field = (name, label, props = {}) => (
    <div className={props.col || "col-6 col-md-3"}>
      <label className="form-label" htmlFor={`mrf-${name}`}>{label}{props.required && <span className="text-danger"> *</span>}</label>
      <input id={`mrf-${name}`} className="form-control" value={form[name]} onChange={set(name)} {...Object.fromEntries(Object.entries(props).filter(([key]) => key !== "col"))} />
    </div>
  );
  const select = (name, label, options, { col = "col-6 col-md-3", empty = null, required = false } = {}) => (
    <div className={col}>
      <label className="form-label" htmlFor={`mrf-${name}`}>{label}{required && <span className="text-danger"> *</span>}</label>
      <select id={`mrf-${name}`} className="form-select" value={form[name]} onChange={set(name)} required={required}>
        {empty !== null && <option value="">{empty}</option>}
        {options.map((option) => typeof option === "string" ? <option key={option} value={option}>{option}</option>
          : <option key={option.id || option.key} value={option.id || option.key}>{option.name || option.label}</option>)}
      </select>
    </div>
  );
  const approvalPath = meta.is_hr ? "Approved immediately (raised by HR)." : meta.is_hod ? "Goes to HR Admin for approval." : "Goes to the HOD, then HR Admin.";
  return (
    <Modal title="Raise manpower request" subtitle={approvalPath} onClose={onClose} size="xl" labelId="mrf-form-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="mrf-form" className="btn btn-primary" disabled={busy}>{busy ? "Submitting..." : "Submit request"}</button>
      </>}>
      <form id="mrf-form" onSubmit={submit}>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        <div className="row g-3">
          {field("title", "Position title", { required: true, maxLength: 150, autoFocus: true, col: "col-12 col-md-6" })}
          {field("headcount", "Headcount", { type: "number", min: 1, max: 100, required: true })}
          {select("priority", "Priority", meta.priorities)}
          {select("department_id", "Department", meta.departments, { empty: "Select" })}
          {select("designation_id", "Designation", meta.designations, { empty: "Select" })}
          {select("reason", "Reason", meta.reasons)}
          {form.reason === "replacement" ? field("replacing", "Replacing (employee)", { required: true, maxLength: 150 }) : <div className="col-6 col-md-3" />}
          <div className="col-12">
            <label className="form-label" htmlFor="mrf-justification">Business justification <span className="text-danger">*</span></label>
            <textarea id="mrf-justification" className="form-control" rows={3} minLength={10} maxLength={3000} required value={form.justification} onChange={set("justification")}
              placeholder="Why is this role needed now? What happens if it stays open?" />
          </div>
          {field("budget_min", "Budget min (₹ CTC/yr)", { type: "number", min: 0, step: 1000 })}
          {field("budget_max", "Budget max (₹ CTC/yr)", { type: "number", min: 0, step: 1000 })}
          {field("experience_min", "Min exp. (yrs)", { type: "number", min: 0, max: 60, step: 0.5 })}
          {field("experience_max", "Max exp. (yrs)", { type: "number", min: 0, max: 60, step: 0.5 })}
          {field("skills", "Key skills (comma separated)", { maxLength: 2000, col: "col-12 col-md-6" })}
          {field("location", "Location", { maxLength: 150 })}
          {field("target_date", "Needed by", { type: "date" })}
          {select("work_mode", "Work mode", meta.work_modes)}
          {select("employment_type", "Employment type", meta.employment_types)}
          {!meta.is_hod && select("hod_id", "Approving HOD", meta.hods, { empty: "Select HOD", required: true, col: "col-12 col-md-6" })}
        </div>
      </form>
    </Modal>
  );
}

export default function RequisitionsPanel({ recruitmentLookups = null, onChanged }) {
  const [eligibility, setEligibility] = useState(null);
  const [meta, setMeta] = useState(null);
  const [scope, setScope] = useState("mine");
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [dialog, setDialog] = useState(null);
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    getRequisitionEligibility().then((result) => {
      setEligibility(result);
      if (result.can_approve && result.pending_approvals) setScope("approvals");
      if (result.can_raise) getRequisitionLookups().then(setMeta).catch(() => setMeta(null));
    }).catch((loadError) => setError(loadError.message));
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try { setItems((await listRequisitions({ scope })).items || []); setError(""); } catch (loadError) { setError(loadError.message); } finally { setLoading(false); }
  }, [scope]);
  useEffect(() => { if (eligibility) void load(); }, [load, eligibility]);

  const refresh = async (message) => {
    setNotice(message);
    await load();
    getRequisitionEligibility().then(setEligibility).catch(() => {});
    onChanged?.();
  };
  const decide = async (item, decision) => {
    setBusy(true);
    setError("");
    try {
      if (dialog?.type === "cancel") await cancelRequisition(item.id, remark.trim());
      else await decideRequisition(item.id, { decision, remark: remark.trim() || null });
      setDialog(null);
      setRemark("");
      await refresh(dialog?.type === "cancel" ? "Request cancelled." : decision === "approve" ? "Request approved." : "Request rejected.");
    } catch (decideError) { setError(decideError.message); } finally { setBusy(false); }
  };

  if (!eligibility) return error ? <div className="alert alert-danger" role="alert">{error}</div> : <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading" /></div>;
  const scopes = [["mine", "My requests"], ...(eligibility.can_approve ? [["approvals", `To approve${eligibility.pending_approvals ? ` (${eligibility.pending_approvals})` : ""}`], ["all", "All"]] : [])];
  const jobInitial = (item) => ({
    title: item.title, department_id: item.department_id || "", designation_id: item.designation_id || "", openings: item.headcount,
    location: item.location || "", work_mode: item.work_mode, employment_type: item.employment_type,
    experience_min: item.experience_min ?? "", experience_max: item.experience_max ?? "",
    budget_min: item.budget_min ?? "", budget_max: item.budget_max ?? "", skills: (item.skills || []).join(", "),
    description: item.justification, hod_id: item.hod_id || "", priority: item.priority, target_date: item.target_date || "",
  });

  return (
    <div className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4">
        <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
          <div className="btn-group" role="group" aria-label="Which requests">
            {scopes.map(([key, label]) => (
              <button key={key} type="button" className={`btn btn-sm ${scope === key ? "btn-primary" : "btn-outline-primary"}`} aria-pressed={scope === key} onClick={() => setScope(key)}>{label}</button>
            ))}
          </div>
          {eligibility.can_raise && meta && (
            <button type="button" className="btn btn-sm btn-primary" onClick={() => setDialog({ type: "create" })}><i className="bi bi-plus-lg me-1" aria-hidden="true" />Raise request</button>
          )}
        </div>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        {notice && <div className="alert alert-success py-2" role="status">{notice}</div>}
        {loading && !items.length ? <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading requests" /></div>
          : !items.length ? <EmptyState icon="person-plus">{scope === "approvals" ? "Nothing waiting for your approval." : "No manpower requests yet."}</EmptyState> : (
            <ul className="list-group">
              {items.map((item) => (
                <li key={item.id} className="list-group-item">
                  <div className="d-flex flex-wrap justify-content-between gap-2">
                    <div className="min-w-0">
                      <div className="fw-semibold">{item.headcount} × {item.title} <span className="small text-muted">{item.code}</span></div>
                      <div className="small text-muted">
                        {[item.department_name, item.reason_label + (item.replacing ? ` (${item.replacing})` : ""), item.priority, item.target_date && `by ${formatDate(item.target_date)}`].filter(Boolean).join(" · ")}
                      </div>
                      <div className="small text-muted">
                        Raised by {item.requested_by_user?.name || "—"} on {formatDate(item.created_at)}
                        {(item.budget_min || item.budget_max) ? ` · Budget ${formatCtc(item.budget_min)} – ${formatCtc(item.budget_max)}` : ""}
                      </div>
                      <div className="small mt-1 recruitment-prewrap">{item.justification}</div>
                      {item.approvals.length > 0 && (
                        <div className="small mt-1">
                          {item.approvals.map((approval, index) => (
                            <div key={index} className={approval.decision === "approve" ? "text-success" : "text-danger"}>
                              <i className={`bi ${approval.decision === "approve" ? "bi-check-circle" : "bi-x-circle"} me-1`} aria-hidden="true" />
                              {approval.level === "hod" ? "HOD" : "HR"} {approval.decision === "approve" ? "approved" : "rejected"} — {approval.by_user?.name} · {formatDateTime(approval.at)}
                              {approval.remark && <span className="text-muted"> · {approval.remark}</span>}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                    <div className="d-flex flex-column align-items-end gap-1">
                      <span className={`badge text-bg-${STATUS_TONES[item.status] || "secondary"}`}>{item.status_label}</span>
                      <div className="d-flex flex-wrap gap-1 justify-content-end">
                        {item.can_decide && <>
                          <button type="button" className="btn btn-sm btn-success" disabled={busy} onClick={() => setDialog({ type: "approve", item })}>Approve</button>
                          <button type="button" className="btn btn-sm btn-outline-danger" disabled={busy} onClick={() => setDialog({ type: "reject", item })}>Reject</button>
                        </>}
                        {item.can_convert && recruitmentLookups && <button type="button" className="btn btn-sm btn-primary" onClick={() => setDialog({ type: "convert", item })}>Open job</button>}
                        {item.can_cancel && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setDialog({ type: "cancel", item })}>Cancel</button>}
                      </div>
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          )}
      </div>
      {dialog?.type === "create" && meta && <RequisitionFormModal meta={meta} onClose={() => setDialog(null)} onSaved={(saved) => void refresh(`${saved.code} submitted — ${saved.status_label}.`)} />}
      {["approve", "reject", "cancel"].includes(dialog?.type) && (
        <Modal title={`${dialog.type === "approve" ? "Approve" : dialog.type === "reject" ? "Reject" : "Cancel"} ${dialog.item.code}`} subtitle={`${dialog.item.headcount} × ${dialog.item.title}`}
          size="" onClose={() => { setDialog(null); setRemark(""); }} labelId="mrf-decision-title"
          footer={<>
            <button type="button" className="btn btn-outline-secondary" onClick={() => setDialog(null)}>Back</button>
            <button type="button" className={`btn ${dialog.type === "approve" ? "btn-success" : "btn-danger"}`}
              disabled={busy || (dialog.type !== "approve" && remark.trim().length < 2)}
              onClick={() => decide(dialog.item, dialog.type === "approve" ? "approve" : "reject")}>Confirm</button>
          </>}>
          <label className="form-label" htmlFor="mrf-remark">{dialog.type === "approve" ? "Remark (optional)" : "Reason"}{dialog.type !== "approve" && <span className="text-danger"> *</span>}</label>
          <textarea id="mrf-remark" className="form-control" rows={3} maxLength={1000} value={remark} onChange={(event) => setRemark(event.target.value)} />
        </Modal>
      )}
      {dialog?.type === "convert" && recruitmentLookups && (
        <JobFormModal lookups={recruitmentLookups} initial={jobInitial(dialog.item)} title={`Open job from ${dialog.item.code}`}
          save={(payload) => convertRequisition(dialog.item.id, payload)}
          onClose={() => setDialog(null)} onSaved={(job) => void refresh(`Job ${job.job_code} opened from ${dialog.item.code}.`)} />
      )}
    </div>
  );
}

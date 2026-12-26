import { useCallback, useEffect, useState } from "react";
import {
  convertToEmployee, decideOfferApproval, getConversion, getPreboarding, listOffers, openOfferPdf, openPreboardingDocument,
  confirmPreboarding, reopenPreboarding, resendOfferLink, reviewPreboardingDocument, sendOffer, uploadPreboardingDocument, withdrawOffer,
} from "../../services/recruitmentApi.js";
import { EmptyState, Modal } from "./shared.jsx";
import { formatCtc, formatDate, formatDateTime } from "./format.js";
import OfferFormModal from "./OfferFormModal.jsx";

const OFFER_TONES = {
  pending_approval: "warning", approved: "info", rejected: "danger", sent: "primary", accepted: "success",
  declined: "danger", expired: "secondary", withdrawn: "secondary", superseded: "light",
};
const DOC_TONES = { missing: "light", uploaded: "warning", verified: "success", rejected: "danger" };
const STEP_ICONS = { done: "check-circle-fill text-success", failed: "x-circle-fill text-danger", skipped: "dash-circle text-muted", pending: "circle text-muted" };

function PortalLinkBox({ link, candidateMobile, onClose }) {
  const [copied, setCopied] = useState(false);
  const mobile = String(candidateMobile || "").replace(/\D/g, "");
  const whatsapp = `https://wa.me/${mobile.length === 10 ? `91${mobile}` : mobile}?text=${encodeURIComponent(`Your offer letter is ready. Please review and respond here: ${link}`)}`;
  return (
    <div className="alert alert-success py-2 mb-0" role="status">
      <div className="fw-semibold mb-1">Candidate link ready</div>
      <div className="small mb-2">Share it only with the candidate. Anyone with this link can respond to the offer.</div>
      <div className="input-group input-group-sm">
        <input className="form-control" readOnly value={link} aria-label="Candidate portal link" onFocus={(event) => event.target.select()} />
        <button type="button" className="btn btn-outline-secondary" onClick={() => navigator.clipboard?.writeText(link).then(() => setCopied(true))}>{copied ? "Copied" : "Copy"}</button>
        {mobile && <a className="btn btn-success" href={whatsapp} target="_blank" rel="noopener noreferrer"><i className="bi bi-whatsapp me-1" aria-hidden="true" />WhatsApp</a>}
        {onClose && <button type="button" className="btn btn-outline-secondary" aria-label="Hide link" onClick={onClose}><i className="bi bi-x" aria-hidden="true" /></button>}
      </div>
    </div>
  );
}

function OfferPanel({ lookups, application, candidate, onChanged }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [dialog, setDialog] = useState(null);
  const [link, setLink] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [reason, setReason] = useState("");

  const load = useCallback(async () => {
    try { setData(await listOffers(application.id)); setError(""); } catch (loadError) { setError(loadError.message); }
  }, [application.id]);
  useEffect(() => { void load(); }, [load, application.stage]);

  const act = async (fn, message = "") => {
    setBusy(true);
    setError("");
    try { const result = await fn(); setNotice(message); await load(); onChanged?.(); return result; } catch (actError) { setError(actError.message); return null; } finally { setBusy(false); }
  };

  if (!data) return error ? <div className="alert alert-danger py-2" role="alert">{error}</div> : <div className="text-center py-3"><span className="spinner-border spinner-border-sm" role="status" aria-label="Loading offers" /></div>;
  const live = data.offers.find((item) => item.id === data.live_offer_id);
  const history = data.offers.filter((item) => item.id !== data.live_offer_id);
  const latest = data.offers[0];

  return (
    <div className="d-grid gap-2">
      {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
      {notice && <div className="alert alert-success py-2 mb-0" role="status">{notice}</div>}
      {link && <PortalLinkBox link={link} candidateMobile={candidate.mobile} onClose={() => setLink("")} />}
      {!live && (
        <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
          <span className="small text-muted">
            {application.stage === "selected" || data.can_create ? "Candidate selected by the HOD — ready for an offer." : "Offers open after the HOD selects the candidate."}
          </span>
          {data.can_create && (
            <button type="button" className="btn btn-sm btn-primary" onClick={() => setDialog({ type: "create", previous: latest && ["declined", "expired", "rejected", "withdrawn"].includes(latest.status) ? latest : null })}>
              <i className="bi bi-file-earmark-plus me-1" aria-hidden="true" />{latest ? "Prepare revised offer" : "Prepare offer"}
            </button>
          )}
        </div>
      )}
      {live && (
        <div className="border rounded p-2 p-md-3">
          <div className="d-flex flex-wrap justify-content-between gap-2">
            <div>
              <div className="fw-semibold">{live.designation_name} · {formatCtc(live.annual_ctc)} CTC <span className="small text-muted">v{live.version}</span></div>
              <div className="small text-muted">Joining {formatDate(live.joining_date)} · Valid until {formatDate(live.expires_on)} · Ref {live.reference}</div>
              <div className="d-flex flex-wrap gap-1 mt-1">
                <span className={`badge text-bg-${OFFER_TONES[live.status] || "secondary"}`}>{live.status_label}</span>
                {live.over_budget && <span className="badge text-bg-warning">Above budget</span>}
                {live.approved_by_user && <span className="small text-muted">Approved by {live.approved_by_user.name}</span>}
              </div>
              {live.status === "accepted" && <div className="small text-success mt-1"><i className="bi bi-pen me-1" aria-hidden="true" />Accepted as “{live.accepted_name}” on {formatDateTime(live.responded_at)}</div>}
              {live.candidate_comments && <div className="small mt-1">Candidate: {live.candidate_comments}</div>}
            </div>
            <div className="d-flex flex-wrap gap-1 align-items-start">
              <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => openOfferPdf(live.id).catch((pdfError) => setError(pdfError.message))}><i className="bi bi-file-earmark-pdf me-1" aria-hidden="true" />PDF</button>
              {data.is_job_hod && live.status === "pending_approval" && (
                <>
                  <button type="button" className="btn btn-sm btn-success" disabled={busy} onClick={() => act(() => decideOfferApproval(live.id, { decision: "approve" }), "Offer approved.")}>Approve</button>
                  <button type="button" className="btn btn-sm btn-outline-danger" disabled={busy} onClick={() => setDialog({ type: "reject" })}>Reject</button>
                </>
              )}
              {data.can_manage && live.status === "approved" && (
                <button type="button" className="btn btn-sm btn-primary" disabled={busy}
                  onClick={async () => { const sent = await act(() => sendOffer(live.id), "Offer sent."); if (sent) { setLink(sent.portal_url); if (sent.email_delivery === "no_email") setNotice("Offer released. The candidate has no email — share the link below."); else if (sent.email_delivery === "not_configured") setNotice("Offer released. Email is not configured on the server — share the link below."); } }}>
                  <i className="bi bi-send me-1" aria-hidden="true" />Send to candidate
                </button>
              )}
              {data.can_manage && ["sent", "accepted"].includes(live.status) && (
                <button type="button" className="btn btn-sm btn-outline-primary" disabled={busy}
                  onClick={async () => { const result = await act(() => resendOfferLink(live.id), "A new link was issued; the old one no longer works."); if (result) setLink(result.portal_url); }}>
                  New link
                </button>
              )}
              {data.can_manage && live.status !== "accepted" && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setDialog({ type: "create", previous: live })}>Revise</button>}
              {data.can_manage && <button type="button" className="btn btn-sm btn-outline-danger" onClick={() => setDialog({ type: "withdraw" })}>Withdraw</button>}
            </div>
          </div>
        </div>
      )}
      {data.held_offer_id && live && live.id !== data.held_offer_id && (
        <div className="small text-info">
          <i className="bi bi-info-circle me-1" aria-hidden="true" />
          The candidate still holds v{data.offers.find((item) => item.id === data.held_offer_id)?.version} and can accept it until this revision is sent.
        </div>
      )}
      {history.length > 0 && (
        <details>
          <summary className="small text-muted">Earlier offers ({history.length})</summary>
          <ul className="list-unstyled small mt-2 mb-0 d-grid gap-1">
            {history.map((item) => (
              <li key={item.id}>
                v{item.version} · {formatCtc(item.annual_ctc)} · <span className={`badge text-bg-${OFFER_TONES[item.status] || "secondary"}`}>{item.status_label}</span>
                {item.decline_reason && <> · {item.decline_reason}</>}
                {item.approval_remark && <> · HOD: {item.approval_remark}</>}
                {item.withdraw_reason && <> · {item.withdraw_reason}</>}
                <button type="button" className="btn btn-link btn-sm p-0 ms-2" onClick={() => openOfferPdf(item.id).catch((pdfError) => setError(pdfError.message))}>PDF</button>
              </li>
            ))}
          </ul>
        </details>
      )}
      {dialog?.type === "create" && (
        <OfferFormModal lookups={lookups} application={application} defaults={data.defaults} budget={data.budget} previous={dialog.previous}
          onClose={() => setDialog(null)} onSaved={(saved) => { setNotice(saved.status === "pending_approval" ? "Offer saved and sent to the HOD for approval." : "Offer saved. Review the PDF, then send it."); void load(); onChanged?.(); }} />
      )}
      {(dialog?.type === "reject" || dialog?.type === "withdraw") && (
        <Modal title={dialog.type === "reject" ? "Reject offer" : "Withdraw offer"} size="" onClose={() => { setDialog(null); setReason(""); }} labelId="offer-reason-title"
          footer={<>
            <button type="button" className="btn btn-outline-secondary" onClick={() => setDialog(null)}>Back</button>
            <button type="button" className="btn btn-danger" disabled={busy || reason.trim().length < 2} onClick={async () => {
              const done = await act(() => (dialog.type === "reject" ? decideOfferApproval(live.id, { decision: "reject", remark: reason.trim() }) : withdrawOffer(live.id, reason.trim())),
                dialog.type === "reject" ? "Offer rejected." : "Offer withdrawn.");
              if (done) { setDialog(null); setReason(""); }
            }}>{dialog.type === "reject" ? "Reject" : "Withdraw"}</button>
          </>}>
          <label className="form-label" htmlFor="offer-reason">{dialog.type === "reject" ? "Remark for HR" : "Reason"} <span className="text-danger">*</span></label>
          <textarea id="offer-reason" className="form-control" rows={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} />
          {dialog.type === "withdraw" && live?.status !== "pending_approval" && live?.status !== "approved" && <div className="form-text">The candidate's link stops working and they are emailed.</div>}
        </Modal>
      )}
    </div>
  );
}

function PreboardingPanel({ application, onChanged }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [rejecting, setRejecting] = useState(null);
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try { setData(await getPreboarding(application.id)); setError(""); } catch (loadError) { setData(null); setError(loadError.status === 404 ? "" : loadError.message); }
  }, [application.id]);
  useEffect(() => { void load(); }, [load, application.stage]);

  const act = async (fn) => {
    setBusy(true);
    setError("");
    try { setData(await fn()); onChanged?.(); } catch (actError) { setError(actError.message); } finally { setBusy(false); }
  };

  if (error) return <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>;
  if (!data) return <div className="small text-muted">Starts when the candidate accepts the offer.</div>;
  const detailRows = [
    ["Date of birth", formatDate(data.details.date_of_birth)], ["Gender", data.details.gender], ["Blood group", data.details.blood_group],
    ["Address", [data.details.address, data.details.city, data.details.state, data.details.pincode].filter(Boolean).join(", ")],
    ["Emergency contact", [data.details.emergency_contact_name, data.details.emergency_contact_relation, data.details.emergency_contact_phone].filter(Boolean).join(" · ")],
    ...(data.is_hr ? [
      ["Bank", [data.details.bank_name, data.details.bank_account_number, data.details.ifsc_code].filter(Boolean).join(" · ")],
      ["Account holder", data.details.bank_account_name], ["PAN", data.details.pan_number],
      ["Aadhaar (last 4)", data.details.aadhaar_last4], ["Personal email", data.details.personal_email],
    ] : []),
  ];
  return (
    <div className="d-grid gap-2">
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
        <span>
          <span className={`badge text-bg-${data.status === "verified" ? "success" : data.status === "changes_requested" ? "danger" : data.status === "submitted" ? "warning" : "secondary"}`}>{data.status_label}</span>
          {data.submitted_at && <span className="small text-muted ms-2">Submitted {formatDateTime(data.submitted_at)}</span>}
        </span>
        {data.can_review && data.status === "verified" && (
          <button type="button" className="btn btn-sm btn-outline-secondary" disabled={busy} onClick={() => act(() => reopenPreboarding(data.id))}>Reopen for changes</button>
        )}
      </div>
      {data.conversion?.completed_at && (
        <div className="small text-muted"><i className="bi bi-lock me-1" aria-hidden="true" />Converted to an employee — manage their documents in Employee Documents.</div>
      )}
      {data.reopened && data.can_review && (
        <div className={`alert ${data.awaiting_confirmation ? "alert-warning" : "alert-secondary"} py-2 mb-0 small`} role="status">
          {data.awaiting_confirmation
            ? <>The candidate resubmitted after you reopened the record. Check the changes{data.changed_fields.length ? <> (<strong>{data.changed_fields.join(", ")}</strong>)</> : " (no detail changes)"} and any new uploads, then confirm.</>
            : <>Reopened for the candidate to make changes{data.changed_fields.length ? <> — changed so far: {data.changed_fields.join(", ")}</> : ""}. You'll confirm after they resubmit.</>}
          {data.awaiting_confirmation && (
            <div className="mt-2"><button type="button" className="btn btn-sm btn-success" disabled={busy} onClick={() => act(() => confirmPreboarding(data.id))}>Confirm details checked</button></div>
          )}
        </div>
      )}
      {data.is_hr && data.missing_details.length > 0 && <div className="small text-muted">Details still missing: {data.missing_details.join(", ")}</div>}
      {data.is_hr && (
        <dl className="row small mb-0">
          {detailRows.map(([label, value]) => (
            <div key={label} className="col-12 col-sm-6 mb-1"><dt className="text-muted fw-normal">{label}</dt><dd className="mb-0">{value || "—"}</dd></div>
          ))}
        </dl>
      )}
      <ul className="list-group">
        {data.documents.map((doc) => (
          <li key={doc.key} className="list-group-item py-2">
            <div className="d-flex flex-wrap justify-content-between gap-2 align-items-center">
              <div>
                <span className="fw-semibold small">{doc.label}</span>{doc.required && <span className="text-danger small"> *</span>}
                <span className={`badge ms-2 text-bg-${DOC_TONES[doc.status] || "secondary"} ${doc.status === "missing" ? "border" : ""}`}>{doc.status_label}</span>
                {doc.remark && <div className="small text-danger">{doc.remark}</div>}
                {doc.uploaded_at && <div className="small text-muted">{doc.file_name} · {formatDateTime(doc.uploaded_at)}{doc.reviewed_by_user ? ` · reviewed by ${doc.reviewed_by_user.name}` : ""}</div>}
              </div>
              {data.is_hr && (
                <div className="d-flex flex-wrap gap-1">
                  {doc.status !== "missing" && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => openPreboardingDocument(data.id, doc.key).catch((openError) => setError(openError.message))}>View</button>}
                  {data.can_review && ["uploaded", "rejected"].includes(doc.status) && <button type="button" className="btn btn-sm btn-success" disabled={busy} onClick={() => act(() => reviewPreboardingDocument(data.id, doc.key, { decision: "verify" }))}>Verify</button>}
                  {data.can_review && ["uploaded", "verified"].includes(doc.status) && <button type="button" className="btn btn-sm btn-outline-danger" disabled={busy} onClick={() => { setRejecting(doc); setRemark(""); }}>Request re-upload</button>}
                  {data.can_review && (
                    <label className="btn btn-sm btn-outline-secondary mb-0" title="Upload on the candidate's behalf">
                      <i className="bi bi-upload" aria-hidden="true" /><span className="visually-hidden">Upload {doc.label}</span>
                      <input type="file" hidden accept=".pdf,.jpg,.jpeg,.png" onChange={(event) => { const file = event.target.files?.[0]; if (file) void act(() => uploadPreboardingDocument(data.id, doc.key, file)); }} />
                    </label>
                  )}
                </div>
              )}
            </div>
          </li>
        ))}
      </ul>
      {rejecting && (
        <Modal title={`Request re-upload · ${rejecting.label}`} size="" onClose={() => setRejecting(null)} labelId="doc-reject-title"
          footer={<>
            <button type="button" className="btn btn-outline-secondary" onClick={() => setRejecting(null)}>Back</button>
            <button type="button" className="btn btn-danger" disabled={busy || remark.trim().length < 2}
              onClick={async () => { await act(() => reviewPreboardingDocument(data.id, rejecting.key, { decision: "reject", remark: remark.trim() })); setRejecting(null); }}>Send to candidate</button>
          </>}>
          <label className="form-label" htmlFor="doc-reject-remark">What should the candidate fix? <span className="text-danger">*</span></label>
          <textarea id="doc-reject-remark" className="form-control" rows={3} maxLength={500} value={remark} onChange={(event) => setRemark(event.target.value)} placeholder="e.g. The image is blurred; upload a clear scan of both sides." />
          <div className="form-text">The candidate is emailed and must submit again.</div>
        </Modal>
      )}
    </div>
  );
}

function ConversionPanel({ lookups, application, onChanged }) {
  const [data, setData] = useState(null);
  const [form, setForm] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);

  const load = useCallback(async () => {
    try {
      const context = await getConversion(application.id);
      setData(context);
      // After a partly failed conversion the login already exists: prefill what it
      // was created with (those fields are locked), so a retry is valid.
      const started = context.conversion || {};
      setForm((current) => current || {
        employee_id: started.employee_id || "", work_email: started.work_email || context.defaults.work_email || "",
        role: started.role || "Employee",
        date_of_joining: context.defaults.date_of_joining || "", work_stage: context.defaults.work_stage,
        working_type: context.defaults.working_type, working_category: context.defaults.working_category,
        scheduled_work_start_time: "09:30", scheduled_work_end_time: "18:30",
        reporting_manager_id: context.defaults.reporting_manager_id || "", hod_id: context.defaults.hod_id || "",
        hr_admin_id: context.defaults.hr_admin_id || "", create_salary_profile: true,
        allow_unverified_documents: false, override_remark: "",
      });
      setError("");
    } catch (loadError) { setError(loadError.message); }
  }, [application.id]);
  useEffect(() => { void load(); }, [load, application.stage]);

  if (error && !data) return <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>;
  if (!data || !form) return <div className="text-center py-2"><span className="spinner-border spinner-border-sm" role="status" aria-label="Loading" /></div>;
  const set = (field) => (event) => setForm((current) => ({ ...current, [field]: event.target.type === "checkbox" ? event.target.checked : event.target.value }));
  const done = Boolean(data.conversion?.completed_at);
  const started = data.steps.some((step) => step.status !== "pending");

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const response = await convertToEmployee(application.id, {
        ...form,
        date_of_joining: form.date_of_joining || null,
        reporting_manager_id: form.reporting_manager_id || null, hod_id: form.hod_id || null, hr_admin_id: form.hr_admin_id || null,
        scheduled_work_start_time: form.scheduled_work_start_time || null, scheduled_work_end_time: form.scheduled_work_end_time || null,
        override_remark: form.override_remark.trim() || null,
      });
      setResult(response);
      setData(response);
      onChanged?.();
    } catch (convertError) {
      setError(convertError.message);
      void load();
    } finally {
      setBusy(false);
    }
  };

  const stepList = (
    <ol className="list-unstyled small mb-0 d-grid gap-1">
      {data.steps.map((step) => (
        <li key={step.key}>
          <i className={`bi bi-${STEP_ICONS[step.status] || STEP_ICONS.pending} me-2`} aria-hidden="true" />
          {step.label}{step.status === "skipped" && <span className="text-muted"> — skipped{step.note ? `: ${step.note}` : ""}</span>}
          {step.error && <div className="text-danger ms-4">{step.error}</div>}
        </li>
      ))}
    </ol>
  );

  if (done) {
    const activation = result?.activation || data.conversion?.activation;
    return (
      <div className="d-grid gap-2">
        <div className="alert alert-success py-2 mb-0">
          <i className="bi bi-person-check me-1" aria-hidden="true" />Converted to employee <strong>{data.conversion.employee_id}</strong> ({data.employee?.name}) on {formatDateTime(data.conversion.completed_at)}.
          {activation?.delivery === "smtp" && <div className="small">An activation email was sent to set their password.</div>}
          {activation?.delivery === "failed" && <div className="small text-danger">{activation.warning}</div>}
          {activation?.activation_url && <div className="small">Development activation link: <a href={activation.activation_url}>{activation.activation_url}</a></div>}
        </div>
        {stepList}
      </div>
    );
  }
  return (
    <form onSubmit={submit} className="d-grid gap-3">
      {data.blockers.length > 0 && <div className="alert alert-secondary py-2 mb-0 small">{data.blockers.join(" ")}</div>}
      {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
      {started && <div className="border rounded p-2"><div className="small fw-semibold mb-1">Previous attempt — retry continues from the failed step</div>{stepList}</div>}
      <div className="row g-2">
        <div className="col-6 col-md-4">
          <label className="form-label small mb-1" htmlFor="cv-employee-id">Employee ID <span className="text-danger">*</span></label>
          <input id="cv-employee-id" className="form-control form-control-sm" required maxLength={30} value={form.employee_id} onChange={set("employee_id")} disabled={Boolean(data.conversion?.user_id)} />
          {data.recent_employee_ids.length > 0 && <div className="form-text">Recent: {data.recent_employee_ids.slice(0, 5).join(", ")}</div>}
        </div>
        <div className="col-6 col-md-5">
          <label className="form-label small mb-1" htmlFor="cv-email">Work email (login) <span className="text-danger">*</span></label>
          <input id="cv-email" type="email" className="form-control form-control-sm" required value={form.work_email} onChange={set("work_email")} disabled={Boolean(data.conversion?.user_id)} />
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-role">Role</label>
          <select id="cv-role" className="form-select form-select-sm" value={form.role} onChange={set("role")} disabled={Boolean(data.conversion?.user_id)}>
            <option value="Employee">Employee</option><option value="HR Manager">HOD</option><option value="HR Admin">HR Admin</option>
          </select>
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-doj">Date of joining</label>
          <input id="cv-doj" type="date" className="form-control form-control-sm" value={form.date_of_joining} onChange={set("date_of_joining")} />
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-stage">Work stage</label>
          <select id="cv-stage" className="form-select form-select-sm" value={form.work_stage} onChange={set("work_stage")}>
            {["Probation", "Employee", "Internship"].map((value) => <option key={value} value={value}>{value}</option>)}
          </select>
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-category">Working category</label>
          <select id="cv-category" className="form-select form-select-sm" value={form.working_category} onChange={set("working_category")}>
            {lookups.work_modes.map((value) => <option key={value} value={value}>{value}</option>)}
          </select>
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-type">Working type</label>
          <select id="cv-type" className="form-select form-select-sm" value={form.working_type} onChange={set("working_type")}>
            <option value="Full Time">Full Time</option><option value="Part Time">Part Time</option>
          </select>
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-start">Shift start</label>
          <input id="cv-start" type="time" className="form-control form-control-sm" value={form.scheduled_work_start_time} onChange={set("scheduled_work_start_time")} />
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-end">Shift end</label>
          <input id="cv-end" type="time" className="form-control form-control-sm" value={form.scheduled_work_end_time} onChange={set("scheduled_work_end_time")} />
        </div>
        <div className="col-12 col-md-6">
          <label className="form-label small mb-1" htmlFor="cv-manager">Reporting manager</label>
          <select id="cv-manager" className="form-select form-select-sm" value={form.reporting_manager_id} onChange={set("reporting_manager_id")}>
            <option value="">None</option>
            {lookups.panelists.map((person) => <option key={person.id} value={person.id}>{person.name}</option>)}
          </select>
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-hod">HOD (leave approver)</label>
          <select id="cv-hod" className="form-select form-select-sm" value={form.hod_id} onChange={set("hod_id")}>
            <option value="">None</option>
            {(data.approver_options?.hods || []).map((person) => <option key={person.id} value={person.id}>{person.name}</option>)}
          </select>
        </div>
        <div className="col-6 col-md-3">
          <label className="form-label small mb-1" htmlFor="cv-hr">HR approver</label>
          <select id="cv-hr" className="form-select form-select-sm" value={form.hr_admin_id} onChange={set("hr_admin_id")}>
            <option value="">None</option>
            {(data.approver_options?.hr_admins || []).map((person) => <option key={person.id} value={person.id}>{person.name}</option>)}
          </select>
        </div>
        <div className="col-12">
          <div className="form-check">
            <input id="cv-salary" type="checkbox" className="form-check-input" checked={form.create_salary_profile} onChange={set("create_salary_profile")} />
            <label className="form-check-label small" htmlFor="cv-salary">
              Create the payroll salary profile from the accepted offer ({formatCtc(data.defaults.monthly_salary)}/month{data.defaults.has_bank_details ? ", with bank & PAN from pre-boarding" : ""})
            </label>
          </div>
          {!data.documents_verified && (
            <div className="border border-warning rounded p-2 mt-2">
              <div className="form-check">
                <input id="cv-override" type="checkbox" className="form-check-input" checked={form.allow_unverified_documents} onChange={set("allow_unverified_documents")} />
                <label className="form-check-label small" htmlFor="cv-override">Convert before all joining documents are verified</label>
              </div>
              {form.allow_unverified_documents && (
                <input aria-label="Reason for converting early" className="form-control form-control-sm mt-2" maxLength={500} required placeholder="Reason (recorded on the timeline)"
                  value={form.override_remark} onChange={set("override_remark")} />
              )}
            </div>
          )}
        </div>
      </div>
      <div className="d-flex flex-wrap align-items-center gap-2">
        <button type="submit" className="btn btn-success" disabled={busy || data.blockers.length > 0 || (!data.documents_verified && !form.allow_unverified_documents)}>
          {busy ? "Converting..." : started ? "Retry conversion" : <><i className="bi bi-person-plus me-1" aria-hidden="true" />Convert to Employee</>}
        </button>
        <span className="small text-muted">Creates the login (activation email), Employee Master, approvers{form.create_salary_profile ? ", salary profile" : ""} and marks the candidate Joined.</span>
      </div>
    </form>
  );
}

export default function JoiningSection({ lookups, application, candidate, onChanged }) {
  const canManage = lookups.current_user.can_manage;
  const afterOffer = ["offer_accepted", "joined"].includes(application.stage);
  const offerStages = ["selected", "offered", "offer_accepted", "joined"];
  if (!offerStages.includes(application.stage) && !application.selected_at) {
    return <EmptyState icon="file-earmark-text">The offer, joining documents and conversion open after the HOD selects the candidate.</EmptyState>;
  }
  return (
    <div className="d-grid gap-3">
      <section className="card"><div className="card-body p-2 p-md-3">
        <h3 className="h6"><span className="badge text-bg-primary me-2">1</span>Offer</h3>
        <OfferPanel lookups={lookups} application={application} candidate={candidate} onChanged={onChanged} />
      </div></section>
      <section className="card"><div className="card-body p-2 p-md-3">
        <h3 className="h6"><span className="badge text-bg-primary me-2">2</span>Joining documents</h3>
        <PreboardingPanel application={application} onChanged={onChanged} />
      </div></section>
      {canManage && (
        <section className="card"><div className="card-body p-2 p-md-3">
          <h3 className="h6"><span className="badge text-bg-primary me-2">3</span>Convert to Employee</h3>
          {afterOffer ? <ConversionPanel lookups={lookups} application={application} onChanged={onChanged} />
            : <div className="small text-muted">Available after the candidate accepts the offer.</div>}
        </div></section>
      )}
    </div>
  );
}

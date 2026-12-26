import { useEffect, useMemo, useState } from "react";
import { loadPortal, offerPdfUrl, respondToOffer, savePortalDetails, submitPortal, uploadPortalDocument } from "../services/candidatePortalApi.js";
import "../components/recruitment/recruitment.css";

const money = (value) => `₹${Number(value || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 })}`;
const longDate = (value) => (value ? new Date(`${String(value).slice(0, 10)}T00:00:00`).toLocaleDateString("en-IN", { day: "numeric", month: "long", year: "numeric" }) : "—");
const DOC_TONES = { missing: "secondary", uploaded: "warning", verified: "success", rejected: "danger" };

const DETAIL_GROUPS = [
  { title: "Personal", fields: [
    ["date_of_birth", "Date of birth", { type: "date", required: true }],
    ["gender", "Gender", { options: ["Male", "Female", "Other", "Prefer not to say"], required: true }],
    ["blood_group", "Blood group", { options: ["A+ve", "A-ve", "B+ve", "B-ve", "AB+ve", "AB-ve", "O+ve", "O-ve"] }],
    ["marital_status", "Marital status", { options: ["Single", "Married", "Divorced", "Widowed"] }],
    ["nationality", "Nationality", {}],
    ["personal_email", "Personal email", { type: "email" }],
  ] },
  { title: "Address", fields: [
    ["address", "Address", { required: true, wide: true }],
    ["city", "City", { required: true }], ["district", "District", {}], ["state", "State", { required: true }],
    ["pincode", "PIN code", { inputMode: "numeric", maxLength: 6 }], ["country", "Country", {}],
  ] },
  { title: "Emergency contact", fields: [
    ["emergency_contact_name", "Name", { required: true }], ["emergency_contact_relation", "Relationship", {}],
    ["emergency_contact_phone", "Phone", { required: true, inputMode: "tel" }],
  ] },
  { title: "Bank & tax (for salary)", fields: [
    ["bank_account_name", "Account holder name", { required: true }], ["bank_name", "Bank name", { required: true }],
    ["bank_account_number", "Account number", { required: true, inputMode: "numeric" }],
    ["ifsc_code", "IFSC code", { required: true, maxLength: 11 }], ["pan_number", "PAN", { required: true, maxLength: 10 }],
    ["aadhaar_last4", "Aadhaar — last 4 digits only", { inputMode: "numeric", maxLength: 4 }],
  ] },
];

function OfferCard({ offer, token, onResponded }) {
  const [mode, setMode] = useState("");
  const [name, setName] = useState("");
  const [agreed, setAgreed] = useState(false);
  const [reason, setReason] = useState("");
  const [comments, setComments] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const earnings = offer.components.filter((item) => item.category === "earning");
  const deductions = offer.components.filter((item) => item.category === "deduction");
  const gross = earnings.reduce((sum, item) => sum + item.monthly_amount, 0);

  const respond = async (payload) => {
    setBusy(true);
    setError("");
    try { onResponded(await respondToOffer(token, payload)); } catch (respondError) { setError(respondError.message); } finally { setBusy(false); }
  };

  return (
    <section className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4">
        <div className="d-flex flex-wrap justify-content-between gap-2 mb-2">
          <div>
            <h2 className="h4 mb-1">{offer.designation_name}</h2>
            <div className="text-muted">{[offer.department_name, offer.work_location, offer.work_mode].filter(Boolean).join(" · ")}</div>
          </div>
          <a className="btn btn-outline-primary align-self-start" href={offerPdfUrl(token)} target="_blank" rel="noopener noreferrer">
            <i className="bi bi-file-earmark-pdf me-1" aria-hidden="true" />Offer letter (PDF)
          </a>
        </div>
        <dl className="row mb-3">
          {[["Annual CTC", money(offer.annual_ctc)], ["Monthly gross", money(gross)], ["Date of joining", longDate(offer.joining_date)],
            ["Reporting to", offer.reporting_manager_name || "—"], ["Probation", offer.probation_months ? `${offer.probation_months} months` : "None"],
            ["Respond by", longDate(offer.expires_on)]].map(([label, value]) => (
            <div key={label} className="col-6 col-md-4 mb-2"><dt className="small text-muted fw-normal">{label}</dt><dd className="mb-0 fw-semibold">{value}</dd></div>
          ))}
        </dl>
        <details className="mb-3">
          <summary>Salary breakup</summary>
          <table className="table table-sm mt-2 mb-0">
            <tbody>
              {earnings.map((item) => <tr key={item.name}><td>{item.name}</td><td className="text-end">{money(item.monthly_amount)}/month</td></tr>)}
              {deductions.map((item) => <tr key={item.name} className="text-danger"><td>Less: {item.name}</td><td className="text-end">{money(item.monthly_amount)}/month</td></tr>)}
            </tbody>
          </table>
        </details>
        {offer.additional_terms && <p className="small"><strong>Additional terms:</strong> {offer.additional_terms}</p>}

        {offer.status === "sent" && (
          <>
            {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
            {!mode && (
              <div className="d-flex flex-wrap gap-2">
                <button type="button" className="btn btn-success btn-lg" onClick={() => setMode("accept")}><i className="bi bi-check2-circle me-1" aria-hidden="true" />Accept offer</button>
                <button type="button" className="btn btn-outline-danger btn-lg" onClick={() => setMode("decline")}>Decline</button>
              </div>
            )}
            {mode === "accept" && (
              <form className="border rounded p-3 d-grid gap-2" onSubmit={(event) => { event.preventDefault(); void respond({ decision: "accept", accepted_name: name.trim(), comments: comments.trim() || null }); }}>
                <div className="form-check">
                  <input id="portal-agree" type="checkbox" className="form-check-input" checked={agreed} onChange={(event) => setAgreed(event.target.checked)} />
                  <label className="form-check-label" htmlFor="portal-agree">I have read the offer letter and accept the terms of employment.</label>
                </div>
                <label className="form-label mb-0" htmlFor="portal-name">Type your full name as your signature</label>
                <input id="portal-name" className="form-control" value={name} maxLength={120} autoComplete="name" onChange={(event) => setName(event.target.value)} placeholder={offer.candidate_name} />
                <textarea aria-label="Message to HR (optional)" className="form-control" rows={2} maxLength={1000} placeholder="Message to HR (optional)" value={comments} onChange={(event) => setComments(event.target.value)} />
                <div className="d-flex gap-2">
                  <button type="submit" className="btn btn-success" disabled={busy || !agreed || name.trim().length < 2}>{busy ? "Submitting..." : "Accept & sign"}</button>
                  <button type="button" className="btn btn-outline-secondary" onClick={() => setMode("")}>Back</button>
                </div>
              </form>
            )}
            {mode === "decline" && (
              <form className="border rounded p-3 d-grid gap-2" onSubmit={(event) => { event.preventDefault(); void respond({ decision: "decline", decline_reason: reason, comments: comments.trim() || null }); }}>
                <label className="form-label mb-0" htmlFor="portal-reason">Reason</label>
                <select id="portal-reason" className="form-select" value={reason} required onChange={(event) => setReason(event.target.value)}>
                  <option value="">Select a reason</option>
                  {offer.decline_reasons.map((item) => <option key={item} value={item}>{item}</option>)}
                </select>
                <textarea aria-label="Anything you'd like to share (optional)" className="form-control" rows={2} maxLength={1000} placeholder="Anything you'd like to share (optional)" value={comments} onChange={(event) => setComments(event.target.value)} />
                <div className="d-flex gap-2">
                  <button type="submit" className="btn btn-danger" disabled={busy || !reason}>{busy ? "Submitting..." : "Decline offer"}</button>
                  <button type="button" className="btn btn-outline-secondary" onClick={() => setMode("")}>Back</button>
                </div>
              </form>
            )}
          </>
        )}
        {offer.status === "accepted" && <div className="alert alert-success mb-0"><i className="bi bi-patch-check me-1" aria-hidden="true" />You accepted this offer on {longDate(offer.responded_at)}. Welcome aboard!</div>}
        {offer.status === "declined" && <div className="alert alert-secondary mb-0">You declined this offer ({offer.decline_reason}). Thank you for letting us know.</div>}
        {offer.status === "expired" && <div className="alert alert-warning mb-0">This offer has expired. Please contact HR if you are still interested.</div>}
      </div>
    </section>
  );
}

function Onboarding({ preboarding, token, onUpdated }) {
  const [details, setDetails] = useState(() => ({ ...preboarding.details, bank_account_number: "" }));
  const [saving, setSaving] = useState(false);
  const [uploading, setUploading] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const locked = preboarding.locked;
  const docs = preboarding.documents;
  const requiredDone = docs.filter((doc) => doc.required).every((doc) => ["uploaded", "verified"].includes(doc.status));
  const progress = useMemo(() => {
    const total = docs.filter((doc) => doc.required).length + 1;
    const done = docs.filter((doc) => doc.required && ["uploaded", "verified"].includes(doc.status)).length + (preboarding.missing_details.length ? 0 : 1);
    return Math.round((done / total) * 100);
  }, [docs, preboarding.missing_details]);

  const set = (field) => (event) => setDetails((current) => ({ ...current, [field]: event.target.value }));
  const save = async (event) => {
    event.preventDefault();
    setSaving(true);
    setError("");
    setNotice("");
    const payload = {};
    DETAIL_GROUPS.forEach((group) => group.fields.forEach(([field]) => {
      const value = String(details[field] ?? "").trim();
      payload[field] = value || null;
    }));
    try {
      const result = await savePortalDetails(token, payload);
      onUpdated(result);
      setDetails({ ...result.details, bank_account_number: "" });
      setNotice("Details saved.");
    } catch (saveError) { setError(saveError.message); } finally { setSaving(false); }
  };
  const upload = async (key, file) => {
    setUploading(key);
    setError("");
    try { onUpdated(await uploadPortalDocument(token, key, file)); } catch (uploadError) { setError(uploadError.message); } finally { setUploading(""); }
  };
  const submit = async () => {
    setError("");
    try {
      onUpdated(await submitPortal(token));
      setNotice("Submitted! HR will verify your documents and contact you if anything is needed.");
    } catch (submitError) {
      setError(Array.isArray(submitError.detail?.missing) ? `${submitError.message} ${submitError.detail.missing.join(", ")}.` : submitError.message);
    }
  };

  return (
    <section className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4 d-grid gap-3">
        <div>
          <h2 className="h4 mb-1">Joining formalities</h2>
          <p className="text-muted mb-2">Share your details and documents so we can get everything ready for your first day.</p>
          <div className="progress" role="progressbar" aria-label="Joining formalities progress" aria-valuenow={progress} aria-valuemin="0" aria-valuemax="100" style={{ height: 8 }}>
            <div className="progress-bar bg-success" style={{ width: `${progress}%` }} />
          </div>
          <div className="small mt-1">Status: <strong>{preboarding.status_label}</strong></div>
        </div>
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        {notice && <div className="alert alert-success py-2 mb-0" role="status">{notice}</div>}
        {locked && <div className="alert alert-success py-2 mb-0">Your details and documents have been verified. See you on your joining date!</div>}

        <form onSubmit={save} className="d-grid gap-3">
          <fieldset disabled={locked} className="d-grid gap-3">
            {DETAIL_GROUPS.map((group) => (
              <div key={group.title}>
                <h3 className="h6">{group.title}</h3>
                <div className="row g-2">
                  {group.fields.map(([field, label, options]) => (
                    <div key={field} className={options.wide ? "col-12" : "col-12 col-sm-6 col-lg-4"}>
                      <label className="form-label small mb-1" htmlFor={`pd-${field}`}>{label}{options.required && <span className="text-danger"> *</span>}</label>
                      {options.options ? (
                        <select id={`pd-${field}`} className="form-select" value={details[field] || ""} onChange={set(field)}>
                          <option value="">Select</option>
                          {options.options.map((value) => <option key={value} value={value}>{value}</option>)}
                        </select>
                      ) : (
                        <input id={`pd-${field}`} className="form-control" type={options.type || "text"} inputMode={options.inputMode} maxLength={options.maxLength}
                          value={details[field] || ""} onChange={set(field)}
                          placeholder={field === "bank_account_number" && preboarding.details.bank_account_number_masked ? `Saved: ${preboarding.details.bank_account_number_masked} (leave blank to keep)` : undefined} />
                      )}
                    </div>
                  ))}
                </div>
              </div>
            ))}
            <div><button type="submit" className="btn btn-primary" disabled={saving}>{saving ? "Saving..." : "Save details"}</button></div>
          </fieldset>
        </form>

        <div>
          <h3 className="h6">Documents <span className="small text-muted fw-normal">— PDF, JPG or PNG, up to 5 MB each</span></h3>
          <ul className="list-group">
            {docs.map((doc) => (
              <li key={doc.key} className="list-group-item">
                <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
                  <div>
                    <span className="fw-semibold">{doc.label}</span>{doc.required ? <span className="text-danger"> *</span> : <span className="small text-muted"> (optional)</span>}
                    <div className="small"><span className={`badge text-bg-${DOC_TONES[doc.status] || "secondary"}`}>{doc.status_label}</span>{doc.file_name && <span className="text-muted ms-2">{doc.file_name}</span>}</div>
                    {doc.status === "rejected" && doc.remark && <div className="small text-danger">HR: {doc.remark}</div>}
                  </div>
                  {doc.status !== "verified" && !locked && (
                    <label className={`btn btn-sm ${doc.status === "missing" || doc.status === "rejected" ? "btn-primary" : "btn-outline-secondary"} mb-0`}>
                      {uploading === doc.key ? "Uploading..." : doc.status === "missing" ? "Upload" : "Replace"}
                      <input type="file" hidden accept=".pdf,.jpg,.jpeg,.png" disabled={Boolean(uploading)}
                        onChange={(event) => { const file = event.target.files?.[0]; if (file) void upload(doc.key, file); event.target.value = ""; }} />
                    </label>
                  )}
                </div>
              </li>
            ))}
          </ul>
        </div>
        {!locked && preboarding.status !== "submitted" && (
          <div className="d-flex flex-wrap align-items-center gap-2">
            <button type="button" className="btn btn-success" disabled={!requiredDone || preboarding.missing_details.length > 0} onClick={submit}>Submit for verification</button>
            {(preboarding.missing_details.length > 0 || !requiredDone) && <span className="small text-muted">Complete all required details and documents to submit.</span>}
          </div>
        )}
        {preboarding.status === "submitted" && <div className="alert alert-info py-2 mb-0">Submitted for verification. You can still replace a document until HR verifies it.</div>}
      </div>
    </section>
  );
}

export default function CandidatePortal() {
  const token = useMemo(() => new URLSearchParams(window.location.search).get("token") || "", []);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    document.title = "Your offer";
    if (!token) { setError("This link is incomplete. Please open the full link from your offer email."); return; }
    loadPortal(token).then(setData).catch((loadError) => setError(loadError.message));
  }, [token]);

  return (
    <main className="recruitment-portal min-vh-100 bg-body-tertiary py-4">
      <div className="container" style={{ maxWidth: 880 }}>
        <header className="mb-3">
          <div className="small text-muted">{data?.offer?.company_name || "Careers"}</div>
          <h1 className="h3 mb-0">{data?.offer ? `Hi ${data.offer.candidate_name?.split(" ")[0] || "there"} 👋` : "Your offer"}</h1>
        </header>
        {error && <div className="alert alert-danger" role="alert">{error}</div>}
        {!data && !error && <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading your offer" /></div>}
        {data && (
          <div className="d-grid gap-3">
            <OfferCard offer={data.offer} token={token} onResponded={setData} />
            {data.preboarding && <Onboarding preboarding={data.preboarding} token={token} onUpdated={(preboarding) => setData((current) => ({ ...current, preboarding }))} />}
          </div>
        )}
        <footer className="small text-muted text-center mt-4">This page is private to you. Please don't share the link.</footer>
      </div>
    </main>
  );
}

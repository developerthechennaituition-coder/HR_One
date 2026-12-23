// One employee's documents: mandatory checklist, documents by category, upload,
// new versions, delete, and (for HR Admin) verify / reject, archive and access log.
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  deleteDocument, getDocumentAccessLog, getDocumentCatalog, getEmployeeDocuments, getMyDocuments,
  openDocumentFile, reviewDocument, uploadDocument,
} from "../../services/employeeDocumentsApi.js";
import StatusBadge from "./StatusBadge.jsx";
import RejectDialog from "./RejectDialog.jsx";
import { ACTION_LABELS, SOURCE_LABELS, STATUS_BADGES, documentName, formatDate, formatSize } from "./documentUtils.js";

/* ------------------------------------------------------------------ */
/* Upload dialog                                                       */
/* ------------------------------------------------------------------ */

function UploadDialog({ catalog, userId, preset, existing, onClose, onUploaded }) {
  const firstCategory = catalog.categories[0];
  const [fields, setFields] = useState({
    category: preset?.category || firstCategory.key,
    doc_type: preset?.doc_type || firstCategory.types[0].key,
    title: preset?.title || "",
    employer: preset?.employer || "",
    id_number: "",
    issue_date: "",
    expiry_date: "",
  });
  const [file, setFile] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const locked = Boolean(preset?.doc_type);

  const category = catalog.categories.find((item) => item.key === fields.category) || firstCategory;
  const type = category.types.find((item) => item.key === fields.doc_type) || category.types[0];
  const current = category.single
    ? existing.find((doc) => doc.doc_type === type.key && doc.state === "active")
    : null;

  const set = (key) => (event) => setFields((prev) => ({ ...prev, [key]: event.target.value }));
  const setCategory = (event) => {
    const next = catalog.categories.find((item) => item.key === event.target.value);
    setFields((prev) => ({ ...prev, category: next.key, doc_type: next.types[0].key, id_number: "" }));
  };

  useEffect(() => {
    const onKey = (event) => { if (event.key === "Escape" && !saving) onClose(); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose, saving]);

  const submit = async (event) => {
    event.preventDefault();
    setError("");
    if (!file) { setError("Choose a PDF, JPG or PNG file."); return; }
    if (file.size > catalog.max_bytes) { setError(`The file must be smaller than ${formatSize(catalog.max_bytes)}.`); return; }
    setSaving(true);
    try {
      await uploadDocument(userId, file, {
        ...fields,
        id_number: type.id_number ? fields.id_number : "",
        employer: category.employer_required ? fields.employer : "",
        replaces: preset?.replaces || "",
      });
      onUploaded();
    } catch (err) {
      setError(err.message);
      setSaving(false);
    }
  };

  return (
    <div className="modal d-block" role="dialog" aria-modal="true" aria-labelledby="document-upload-title"
      style={{ backgroundColor: "rgba(0,0,0,.5)", zIndex: 1080 }}>
      <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable">
        <form className="modal-content border-0 shadow" onSubmit={submit}>
          <div className="modal-header">
            <h5 className="modal-title" id="document-upload-title">
              {preset?.replaces ? "Upload a new version" : "Upload a document"}
            </h5>
            <button type="button" className="btn-close" onClick={onClose} aria-label="Close" disabled={saving} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
            <div className="row g-3">
              <div className="col-sm-6">
                <label className="form-label" htmlFor="doc-category">Category</label>
                <select id="doc-category" className="form-select" value={fields.category} onChange={setCategory} disabled={locked}>
                  {catalog.categories.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
                </select>
              </div>
              <div className="col-sm-6">
                <label className="form-label" htmlFor="doc-type">Document</label>
                <select id="doc-type" className="form-select" value={fields.doc_type} onChange={set("doc_type")} disabled={locked}>
                  {category.types.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
                </select>
              </div>
              {(type.title_required || ["education", "other"].includes(category.key)) && (
                <div className="col-12">
                  <label className="form-label" htmlFor="doc-title">
                    {category.key === "education" ? "Course / institution" : "Title"}
                    {!type.title_required && <span className="text-muted"> (optional)</span>}
                  </label>
                  <input id="doc-title" className="form-control" maxLength={150} value={fields.title} onChange={set("title")}
                    required={type.title_required}
                    placeholder={category.key === "education" ? "e.g. B.E. Computer Science, Anna University" : ""} />
                </div>
              )}
              {category.employer_required && (
                <div className="col-12">
                  <label className="form-label" htmlFor="doc-employer">Employer</label>
                  <input id="doc-employer" className="form-control" maxLength={150} value={fields.employer} onChange={set("employer")} required />
                </div>
              )}
              {type.id_number && (
                <div className="col-12">
                  <label className="form-label" htmlFor="doc-id-number">{type.label} number <span className="text-muted">(optional)</span></label>
                  <input id="doc-id-number" className="form-control" maxLength={30} autoComplete="off" value={fields.id_number} onChange={set("id_number")} />
                  <div className="form-text">Only the last 4 characters are kept; the rest is masked.</div>
                </div>
              )}
              <div className="col-sm-6">
                <label className="form-label" htmlFor="doc-issue">Issue date <span className="text-muted">(optional)</span></label>
                <input id="doc-issue" type="date" className="form-control" value={fields.issue_date} onChange={set("issue_date")} />
              </div>
              <div className="col-sm-6">
                <label className="form-label" htmlFor="doc-expiry">Expiry date <span className="text-muted">(optional)</span></label>
                <input id="doc-expiry" type="date" className="form-control" value={fields.expiry_date} onChange={set("expiry_date")} />
              </div>
              <div className="col-12">
                <label className="form-label" htmlFor="doc-file">File</label>
                <input id="doc-file" type="file" className="form-control" accept=".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"
                  onChange={(event) => setFile(event.target.files?.[0] || null)} required />
                <div className="form-text">PDF, JPG or PNG, up to {formatSize(catalog.max_bytes)}.</div>
              </div>
            </div>
            {(current || preset?.replaces) && (
              <div className="alert alert-info py-2 small mt-3 mb-0">
                {current?.status === "verified" || preset?.replacesVerified
                  ? "The current verified copy stays in place until HR verifies this new one."
                  : "This replaces the copy that is still waiting for verification."}
              </div>
            )}
            <p className="text-muted small mt-3 mb-0">HR Admin will verify the document before it is marked as verified.</p>
          </div>
          <div className="modal-footer">
            <button type="button" className="btn btn-outline-secondary" onClick={onClose} disabled={saving}>Cancel</button>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? <><span className="spinner-border spinner-border-sm me-1" aria-hidden="true" />Uploading…</> : "Upload"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Panel                                                               */
/* ------------------------------------------------------------------ */

/**
 * @param {string|null} userId  employee to show; empty for the signed-in employee
 * @param {boolean} isHrAdmin   viewer is HR Admin (archive and access log)
 */
export default function EmployeeDocumentsPanel({ userId = null, isHrAdmin = false, onChanged }) {
  const [catalog, setCatalog] = useState(null);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busyId, setBusyId] = useState("");
  const [uploadPreset, setUploadPreset] = useState(null); // null = closed
  const [rejecting, setRejecting] = useState(null);
  const [showArchived, setShowArchived] = useState(false);
  const [accessLog, setAccessLog] = useState(null);

  const canSeeHrTools = isHrAdmin && Boolean(userId);

  useEffect(() => {
    getDocumentCatalog().then(setCatalog).catch((err) => setError(err.message));
  }, []);

  const load = useCallback(async () => {
    setError("");
    try {
      setData(await (userId ? getEmployeeDocuments(userId, canSeeHrTools && showArchived) : getMyDocuments()));
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [userId, canSeeHrTools, showArchived]);

  useEffect(() => { load(); }, [load]);

  const refresh = async (message) => {
    setNotice(message || "");
    await load();
    if (accessLog) setAccessLog((await getDocumentAccessLog(userId).catch(() => ({ entries: accessLog }))).entries);
    onChanged?.();
  };

  const run = async (doc, action, message) => {
    setBusyId(doc.id);
    setError("");
    try {
      await action();
      await refresh(message);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId("");
    }
  };

  const view = (doc) => run(doc, () => openDocumentFile(doc), "");
  const remove = (doc) => {
    if (!window.confirm(`Delete ${documentName(doc)} (${doc.file_name})? This cannot be undone.`)) return;
    run(doc, () => deleteDocument(doc.id), "Document deleted.");
  };
  const verify = (doc) => run(doc, () => reviewDocument(doc.id, "verify"), `${documentName(doc)} verified.`);

  const toggleAccessLog = async () => {
    if (accessLog) { setAccessLog(null); return; }
    try {
      setAccessLog((await getDocumentAccessLog(userId)).entries);
    } catch (err) {
      setError(err.message);
    }
  };

  const grouped = useMemo(() => {
    if (!catalog || !data) return [];
    return catalog.categories
      .map((category) => ({ category, docs: data.documents.filter((doc) => doc.category === category.key) }))
      .filter((group) => group.docs.length);
  }, [catalog, data]);

  if (loading || (!catalog && !error)) {
    return <div className="text-center py-4" role="status"><span className="spinner-border" aria-hidden="true" /><span className="visually-hidden">Loading documents…</span></div>;
  }
  if (!catalog || !data) {
    return <div className="alert alert-danger" role="alert">{error || "Documents could not be loaded."}</div>;
  }

  const ownView = !userId;
  const missing = data.checklist.filter((item) => item.status !== "verified");

  return (
    <div className="employee-documents">
      {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
      {notice && <div className="alert alert-success py-2 alert-dismissible" role="status">
        {notice}<button type="button" className="btn-close" aria-label="Dismiss" onClick={() => setNotice("")} />
      </div>}

      <div className="card shadow-sm mb-3">
        <div className="card-body">
          <div className="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-2">
            <div>
              <h6 className="mb-1">Mandatory documents</h6>
              <small className="text-muted">
                {data.mandatory_complete
                  ? "All mandatory documents are verified."
                  : `${missing.length} of ${data.checklist.length} still need a verified copy.`}
              </small>
            </div>
            <button type="button" className="btn btn-primary" onClick={() => setUploadPreset({})}>
              <i className="bi bi-upload me-1" aria-hidden="true" /> Upload document
            </button>
          </div>
          <div className="d-flex flex-wrap gap-2">
            {data.checklist.map((item) => {
              const [, tone] = STATUS_BADGES[item.status] || STATUS_BADGES.missing;
              return (
                <span key={item.key} className={`badge rounded-pill border border-${tone} text-${tone === "warning" ? "dark" : tone} bg-${tone}-subtle px-3 py-2`}>
                  <i className={`bi ${item.status === "verified" ? "bi-check-circle-fill" : item.status === "missing" ? "bi-circle" : item.status === "rejected" ? "bi-exclamation-circle-fill" : "bi-hourglass-split"} me-1`} aria-hidden="true" />
                  {item.label}: {item.status_label}
                </span>
              );
            })}
          </div>
        </div>
      </div>

      {canSeeHrTools && (
        <div className="d-flex flex-wrap gap-3 align-items-center mb-3">
          <div className="form-check form-switch mb-0">
            <input className="form-check-input" type="checkbox" id={`archived-${userId}`} checked={showArchived}
              onChange={(event) => setShowArchived(event.target.checked)} />
            <label className="form-check-label" htmlFor={`archived-${userId}`}>Show archived versions</label>
          </div>
          <button type="button" className="btn btn-sm btn-outline-secondary" onClick={toggleAccessLog}>
            <i className="bi bi-clock-history me-1" aria-hidden="true" />{accessLog ? "Hide access log" : "Access log"}
          </button>
        </div>
      )}

      {grouped.length === 0 ? (
        <div className="text-center text-muted py-4 border rounded">
          <i className="bi bi-folder2-open fs-1 d-block mb-2" aria-hidden="true" />
          {ownView ? "You have not uploaded any documents yet." : "No documents uploaded yet."}
        </div>
      ) : grouped.map(({ category, docs }) => (
        <div key={category.key} className="mb-4">
          <h6 className="mb-2">{category.label} <span className="text-muted fw-normal">({docs.length})</span></h6>
          <div className="table-responsive border rounded">
            <table className="table table-sm align-middle mb-0">
              <thead className="table-light">
                <tr><th>Document</th><th>Details</th><th>Status</th><th>Uploaded</th><th className="text-end">Actions</th></tr>
              </thead>
              <tbody>
                {docs.map((doc) => (
                  <tr key={doc.id} className={doc.state === "archived" ? "text-muted" : ""}>
                    <td>
                      <div className="fw-semibold">{documentName(doc)}</div>
                      <div className="small text-muted text-break">{doc.file_name} {doc.size ? `· ${formatSize(doc.size)}` : ""}</div>
                    </td>
                    <td className="small">
                      {doc.employer && <div>{doc.employer}</div>}
                      {doc.id_number_masked && <div className="font-monospace">{doc.id_number_masked}</div>}
                      {doc.issue_date && <div>Issued {formatDate(doc.issue_date)}</div>}
                      {doc.expiry_date && <div className={doc.is_expired ? "text-danger fw-semibold" : ""}>
                        {doc.is_expired ? "Expired" : "Expires"} {formatDate(doc.expiry_date)}
                      </div>}
                      {!doc.employer && !doc.id_number_masked && !doc.issue_date && !doc.expiry_date && "—"}
                    </td>
                    <td>
                      {doc.state === "archived"
                        ? <span className="badge text-bg-light border">Archived {formatDate(doc.archived_at)}</span>
                        : <StatusBadge status={doc.status} />}
                      {doc.replaces_verified && <div className="small text-muted">New version of a verified copy</div>}
                      {doc.status === "rejected" && doc.remark && <div className="small text-danger">{doc.remark}</div>}
                    </td>
                    <td className="small">
                      {formatDate(doc.uploaded_at)}
                      <div className="text-muted">by {SOURCE_LABELS[doc.source] || "—"}</div>
                    </td>
                    <td className="text-end text-nowrap">
                      <div className="btn-group btn-group-sm" role="group" aria-label={`Actions for ${documentName(doc)}`}>
                        <button type="button" className="btn btn-outline-secondary" onClick={() => view(doc)} disabled={busyId === doc.id} title="View">
                          <i className="bi bi-eye" aria-hidden="true" /><span className="visually-hidden">View</span>
                        </button>
                        {doc.state === "active" && (
                          <button type="button" className="btn btn-outline-secondary" disabled={busyId === doc.id}
                            title={doc.status === "verified" ? "Upload a new version" : "Replace"}
                            onClick={() => setUploadPreset({
                              category: doc.category, doc_type: doc.doc_type, title: doc.title || "", employer: doc.employer || "",
                              replaces: category.single ? "" : doc.id, replacesVerified: doc.status === "verified" || doc.replaces_verified,
                            })}>
                            <i className="bi bi-arrow-repeat" aria-hidden="true" /><span className="visually-hidden">Upload a new version</span>
                          </button>
                        )}
                        {doc.can_delete && (
                          <button type="button" className="btn btn-outline-danger" onClick={() => remove(doc)} disabled={busyId === doc.id} title="Delete">
                            <i className="bi bi-trash" aria-hidden="true" /><span className="visually-hidden">Delete</span>
                          </button>
                        )}
                      </div>
                      {doc.can_review && (
                        <div className="btn-group btn-group-sm ms-2" role="group" aria-label="Review">
                          <button type="button" className="btn btn-success" onClick={() => verify(doc)} disabled={busyId === doc.id}>
                            <i className="bi bi-check-lg me-1" aria-hidden="true" />Verify
                          </button>
                          <button type="button" className="btn btn-outline-danger" onClick={() => setRejecting(doc)} disabled={busyId === doc.id}>
                            Reject
                          </button>
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ))}

      {accessLog && (
        <div className="mb-3">
          <h6 className="mb-2">Access log</h6>
          {accessLog.length === 0 ? <p className="text-muted small">No one has opened these documents yet.</p> : (
            <div className="table-responsive border rounded">
              <table className="table table-sm mb-0">
                <thead className="table-light"><tr><th>When</th><th>Who</th><th>Action</th><th>Document</th></tr></thead>
                <tbody>
                  {accessLog.map((entry, index) => (
                    <tr key={`${entry.document_id}-${entry.at}-${index}`}>
                      <td className="small text-nowrap">{entry.at ? new Date(entry.at).toLocaleString("en-IN") : "—"}</td>
                      <td className="small">{entry.actor_name || "—"} <span className="text-muted">({entry.actor_role || "—"})</span></td>
                      <td className="small">{ACTION_LABELS[entry.action] || entry.action}</td>
                      <td className="small text-break">{entry.file_name}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      <p className="text-muted small mb-0">
        <i className="bi bi-shield-lock me-1" aria-hidden="true" />
        Only {ownView ? "you" : "this employee"} and HR Admin can see these documents. Every view is recorded.
      </p>

      {uploadPreset && (
        <UploadDialog catalog={catalog} userId={userId} preset={uploadPreset} existing={data.documents}
          onClose={() => setUploadPreset(null)}
          onUploaded={() => { setUploadPreset(null); refresh(isHrAdmin && userId ? "Document uploaded." : "Document uploaded. HR Admin will verify it."); }} />
      )}
      {rejecting && (
        <RejectDialog doc={rejecting} onClose={() => setRejecting(null)}
          onDone={() => { const doc = rejecting; setRejecting(null); refresh(`Re-upload requested for ${documentName(doc)}.`); }} />
      )}
    </div>
  );
}

// Documents page: every employee's own documents, plus the HR Admin review queue.
import { useCallback, useEffect, useState } from "react";
import EmployeeDocumentsPanel from "../components/documents/EmployeeDocumentsPanel.jsx";
import RejectDialog from "../components/documents/RejectDialog.jsx";
import StatusBadge from "../components/documents/StatusBadge.jsx";
import { documentName, formatDate, formatSize } from "../components/documents/documentUtils.js";
import { getPendingDocuments, openDocumentFile, reviewDocument } from "../services/employeeDocumentsApi.js";
import useLiveRefresh from "../services/useLiveRefresh.js";

function isHrAdminSession() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return String(session?.user?.role || "").trim().toLowerCase() === "hr admin";
  } catch {
    return false;
  }
}

function ReviewQueue({ onOpenEmployee, onCountChange }) {
  const [rows, setRows] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busyId, setBusyId] = useState("");
  const [rejecting, setRejecting] = useState(null);

  const load = useCallback(async () => {
    try {
      const data = await getPendingDocuments();
      setRows(data.documents);
      onCountChange?.(data.count);
    } catch (err) {
      setError(err.message);
      setRows((current) => current || []);
    }
  }, [onCountChange]);

  useEffect(() => { load(); }, [load]);
  useLiveRefresh(load);

  const run = async (doc, action, message) => {
    setBusyId(doc.id);
    setError("");
    try {
      await action();
      setNotice(message);
      if (message) await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId("");
    }
  };

  if (!rows) {
    return <div className="text-center py-5" role="status"><span className="spinner-border" aria-hidden="true" /><span className="visually-hidden">Loading…</span></div>;
  }

  return (
    <>
      {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
      {notice && <div className="alert alert-success py-2 alert-dismissible" role="status">
        {notice}<button type="button" className="btn-close" aria-label="Dismiss" onClick={() => setNotice("")} />
      </div>}
      {rows.length === 0 ? (
        <div className="text-center text-muted py-5">
          <i className="bi bi-check2-all fs-1 d-block mb-2" aria-hidden="true" />
          No documents are waiting for verification.
        </div>
      ) : (
        <div className="table-responsive">
          <table className="table table-hover align-middle">
            <thead>
              <tr><th>Employee</th><th>Document</th><th>Details</th><th>Uploaded</th><th className="text-end">Actions</th></tr>
            </thead>
            <tbody>
              {rows.map((doc) => (
                <tr key={doc.id}>
                  <td>
                    {onOpenEmployee ? (
                      <button type="button" className="btn btn-link p-0 text-start fw-semibold" onClick={() => onOpenEmployee(doc.employee.id)}>
                        {doc.employee.name || "Unknown employee"}
                      </button>
                    ) : <span className="fw-semibold">{doc.employee.name || "Unknown employee"}</span>}
                    <div className="small text-muted">{doc.employee.employee_id || ""}</div>
                  </td>
                  <td>
                    <div>{documentName(doc)}</div>
                    <div className="small text-muted text-break">{doc.file_name} · {formatSize(doc.size)}</div>
                    {doc.replaces_verified && <span className="badge text-bg-info mt-1">New version of a verified copy</span>}
                  </td>
                  <td className="small">
                    {doc.employer && <div>{doc.employer}</div>}
                    {doc.id_number_masked && <div className="font-monospace">{doc.id_number_masked}</div>}
                    {doc.expiry_date && <div className={doc.is_expired ? "text-danger" : ""}>{doc.is_expired ? "Expired" : "Expires"} {formatDate(doc.expiry_date)}</div>}
                  </td>
                  <td className="small text-nowrap">
                    {formatDate(doc.uploaded_at)}
                    <div><StatusBadge status={doc.status} /></div>
                  </td>
                  <td className="text-end text-nowrap">
                    <button type="button" className="btn btn-sm btn-outline-secondary me-2" disabled={busyId === doc.id}
                      onClick={() => run(doc, () => openDocumentFile(doc), "")}>
                      <i className="bi bi-eye me-1" aria-hidden="true" />View
                    </button>
                    {doc.can_review ? (
                      <div className="btn-group btn-group-sm" role="group" aria-label="Review">
                        <button type="button" className="btn btn-success" disabled={busyId === doc.id}
                          onClick={() => run(doc, () => reviewDocument(doc.id, "verify"), `${documentName(doc)} of ${doc.employee.name} verified.`)}>
                          <i className="bi bi-check-lg me-1" aria-hidden="true" />Verify
                        </button>
                        <button type="button" className="btn btn-outline-danger" disabled={busyId === doc.id} onClick={() => setRejecting(doc)}>Reject</button>
                      </div>
                    ) : <span className="small text-muted">Another HR Admin must verify your own document</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {rejecting && (
        <RejectDialog doc={rejecting} onClose={() => setRejecting(null)}
          onDone={() => { const doc = rejecting; setRejecting(null); setNotice(`Re-upload requested from ${doc.employee.name}.`); load(); }} />
      )}
    </>
  );
}

export default function MyDocuments({ onOpenEmployee }) {
  const isHrAdmin = isHrAdminSession();
  const [tab, setTab] = useState(isHrAdmin && new URLSearchParams(window.location.search).get("tab") === "review" ? "review" : "mine");
  const [pendingCount, setPendingCount] = useState(null);

  useEffect(() => {
    if (isHrAdmin) getPendingDocuments().then((data) => setPendingCount(data.count)).catch(() => {});
  }, [isHrAdmin]);

  return (
    <div className="container-fluid py-3">
      <div className="mb-3">
        <h4 className="mb-0">{isHrAdmin ? "Employee Documents" : "My Documents"}</h4>
        <small className="text-muted">ID proofs, education certificates, experience letters and other records.</small>
      </div>

      {isHrAdmin && (
        <ul className="nav nav-tabs mb-3">
          {[["mine", "My Documents"], ["review", "Review queue"]].map(([key, label]) => (
            <li key={key} className="nav-item">
              <button type="button" className={`nav-link ${tab === key ? "active" : ""}`} aria-current={tab === key ? "page" : undefined}
                onClick={() => setTab(key)}>
                {label}
                {key === "review" && pendingCount > 0 && <span className="badge rounded-pill text-bg-danger ms-2">{pendingCount}</span>}
              </button>
            </li>
          ))}
        </ul>
      )}

      {tab === "review"
        ? <ReviewQueue onOpenEmployee={onOpenEmployee} onCountChange={setPendingCount} />
        : <EmployeeDocumentsPanel />}
      {isHrAdmin && tab === "review" && (
        <p className="text-muted small mt-3 mb-0">
          To see all of an employee's documents, or upload one for them, open the employee's details page.
        </p>
      )}
    </div>
  );
}

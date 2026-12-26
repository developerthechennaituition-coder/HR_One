// HR asks the employee to re-upload a document, with a reason the employee sees.
import { useState } from "react";
import { reviewDocument } from "../../services/employeeDocumentsApi.js";
import { documentName } from "./documentUtils.js";


export default function RejectDialog({ doc, onClose, onDone }) {
  const [remark, setRemark] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const submit = async (event) => {
    event.preventDefault();
    if (!remark.trim()) { setError("Tell the employee what to fix."); return; }
    setSaving(true);
    try {
      await reviewDocument(doc.id, "reject", remark.trim());
      onDone();
    } catch (err) {
      setError(err.message);
      setSaving(false);
    }
  };

  return (
    <div className="modal d-block" role="dialog" aria-modal="true" aria-labelledby="document-reject-title"
      style={{ backgroundColor: "rgba(0,0,0,.5)", zIndex: 1080 }}>
      <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable">
        <form className="modal-content border-0 shadow" onSubmit={submit}>
          <div className="modal-header">
            <h5 className="modal-title" id="document-reject-title">Request a re-upload</h5>
            <button type="button" className="btn-close" onClick={onClose} aria-label="Close" disabled={saving} />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
            <p className="mb-2"><strong>{documentName(doc)}</strong> <span className="text-muted small">{doc.file_name}</span></p>
            <label className="form-label" htmlFor="reject-remark">Reason (the employee sees this)</label>
            <textarea id="reject-remark" className="form-control" rows={3} maxLength={500} value={remark}
              onChange={(event) => setRemark(event.target.value)} placeholder="e.g. The copy is blurred; please upload a clear scan." autoFocus />
          </div>
          <div className="modal-footer">
            <button type="button" className="btn btn-outline-secondary" onClick={onClose} disabled={saving}>Cancel</button>
            <button type="submit" className="btn btn-danger" disabled={saving}>Request re-upload</button>
          </div>
        </form>
      </div>
    </div>
  );
}

import { useEffect, useMemo, useRef, useState } from "react";
import { MAX_BULK_ITEMS, submitBulkDecision } from "../services/bulkApprovalApi";

/**
 * Selection state for a bulk-approval list.
 * `selectableIds` are the rows the current user can act on, in the order shown
 * (so "Select all" follows the active filters). Ids that leave the list, e.g.
 * after a refresh or a filter change, are dropped from the selection.
 */
export function useBulkSelection(selectableIds) {
  const [selected, setSelected] = useState(() => new Set());
  const key = selectableIds.join("|");
  useEffect(() => {
    setSelected((previous) => {
      const allowed = new Set(selectableIds);
      const next = new Set([...previous].filter((id) => allowed.has(id)));
      return next.size === previous.size ? previous : next;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  const limit = Math.min(selectableIds.length, MAX_BULK_ITEMS);
  const count = selected.size;
  const allSelected = limit > 0 && count >= limit;
  return {
    selectableCount: selectableIds.length,
    count,
    ids: [...selected],
    allSelected,
    someSelected: count > 0 && !allSelected,
    isSelected: (id) => selected.has(id),
    toggle: (id) => setSelected((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else if (next.size < MAX_BULK_ITEMS) next.add(id);
      return next;
    }),
    toggleAll: () => setSelected(allSelected ? new Set() : new Set(selectableIds.slice(0, MAX_BULK_ITEMS))),
    setOnly: (ids) => setSelected(new Set(ids)),
    clear: () => setSelected(new Set()),
  };
}

export function SelectAllCheckbox({ selection, label = "Select all", id, showLabel = false }) {
  const ref = useRef(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = selection.someSelected;
  }, [selection.someSelected]);
  return (
    <div className="form-check mb-0">
      <input
        ref={ref}
        id={id}
        type="checkbox"
        className="form-check-input"
        checked={selection.allSelected}
        disabled={!selection.selectableCount}
        onChange={selection.toggleAll}
        aria-label={label}
      />
      {showLabel && <label className="form-check-label small" htmlFor={id}>{label}</label>}
    </div>
  );
}

export function RowCheckbox({ selection, id, label, disabled = false, title }) {
  return (
    <input
      type="checkbox"
      className="form-check-input m-0"
      checked={!disabled && selection.isSelected(id)}
      disabled={disabled}
      onChange={() => selection.toggle(id)}
      aria-label={label}
      title={disabled ? title : undefined}
    />
  );
}

/**
 * Toolbar with "Select all", Approve selected and Reject selected, plus the
 * confirmation dialog and the per-request result summary.
 *
 * Props:
 *  - module: key from BULK_ENDPOINTS
 *  - selection: value of useBulkSelection
 *  - labelFor(id): short description of a request for the dialog and results
 *  - onDone(): reload the list after a bulk action
 *  - note: optional text shown in the confirmation dialog
 *  - itemName: e.g. "leave request"
 *  - onSubmit(ids, action, remarks): optional; replaces the single-module call
 *    (used by the Approval Inbox, which mixes request types)
 */
export function BulkActionBar({ module, selection, labelFor, onDone, note, itemName = "request", idPrefix = module || "bulk", onSubmit }) {
  const [dialog, setDialog] = useState(null);
  const [remarks, setRemarks] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [dialogError, setDialogError] = useState("");
  const [result, setResult] = useState(null);

  const selectedLabels = useMemo(() => selection.ids.map((id) => ({ id, label: labelFor(id) })), [selection.ids, labelFor]);

  if (!selection.selectableCount && !result) return null;

  const open = (action) => {
    setDialog(action);
    setRemarks("");
    setDialogError("");
  };

  const close = () => {
    if (submitting) return;
    setDialog(null);
  };

  const submit = async () => {
    if (dialog === "reject" && remarks.trim().length < 3) {
      setDialogError("Enter a rejection reason (at least 3 characters). It is sent to every selected employee.");
      return;
    }
    setSubmitting(true);
    setDialogError("");
    const labels = Object.fromEntries(selectedLabels.map((item) => [item.id, item.label]));
    try {
      const outcome = onSubmit
        ? await onSubmit(selection.ids, dialog, remarks)
        : await submitBulkDecision(module, { ids: selection.ids, action: dialog, remarks });
      setResult({ ...outcome, labels });
      // Keep only the failed requests selected, so they can be retried or opened.
      selection.setOnly((outcome.results || []).filter((item) => !item.ok).map((item) => item.id));
      setDialog(null);
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      await onDone?.();
    } catch (error) {
      setDialogError(error.message || "Unable to complete the bulk action.");
    } finally {
      setSubmitting(false);
    }
  };

  const plural = (n) => `${n} ${itemName}${n === 1 ? "" : "s"}`;
  const failures = (result?.results || []).filter((item) => !item.ok);
  // What actually happened: a decision at a manager stage forwards the request.
  const outcomeCount = (name) => (result?.results || []).filter((item) => item.ok && (item.outcome || (result.action === "reject" ? "rejected" : "approved")) === name).length;
  const outcomeParts = result ? [
    ["approved", "approved"],
    ["rejected", "rejected"],
    ["forwarded", result.action === "reject" ? "sent to the final approver for the binding decision" : "forwarded to the next approver"],
  ].map(([name, label]) => [outcomeCount(name), label]).filter(([count]) => count > 0) : [];

  return (
    <>
      {selection.selectableCount > 0 && (
        <div className="d-flex flex-wrap align-items-center gap-2 border rounded-3 bg-light px-3 py-2 mb-3" role="toolbar" aria-label={`Bulk actions for ${itemName}s`}>
          <SelectAllCheckbox selection={selection} id={`${idPrefix}-bulk-select-all`} showLabel label={`Select all (${Math.min(selection.selectableCount, MAX_BULK_ITEMS)})`} />
          <span className="small text-muted ms-1">{selection.count} selected</span>
          {selection.selectableCount > MAX_BULK_ITEMS && <span className="small text-muted">· up to {MAX_BULK_ITEMS} at a time</span>}
          <div className="ms-auto d-flex flex-wrap gap-2">
            {selection.count > 0 && <button type="button" className="btn btn-sm btn-link text-decoration-none" onClick={selection.clear}>Clear</button>}
            <button type="button" className="btn btn-sm btn-outline-danger" disabled={!selection.count} onClick={() => open("reject")}>
              <i className="bi bi-x-circle me-1" />Reject selected ({selection.count})
            </button>
            <button type="button" className="btn btn-sm btn-success" disabled={!selection.count} onClick={() => open("approve")}>
              <i className="bi bi-check2-all me-1" />Approve selected ({selection.count})
            </button>
          </div>
        </div>
      )}

      {result && (
        <div className={`alert ${failures.length ? "alert-warning" : "alert-success"} py-2 mb-3`} role="status">
          <div className="d-flex justify-content-between align-items-start gap-2">
            <div>
              {outcomeParts.length === 0 && failures.length === 0 && <strong>Nothing was processed.</strong>}
              {outcomeParts.map(([count, label], index) => <span key={label}>{index > 0 ? ", " : ""}<strong>{count} {label}</strong></span>)}
              {failures.length > 0 && <>{outcomeParts.length ? ", " : ""}<strong>{failures.length} not processed</strong> — still selected below; open them to review individually.</>}
            </div>
            <button type="button" className="btn-close" aria-label="Dismiss" onClick={() => setResult(null)} />
          </div>
          {failures.length > 0 && (
            <ul className="small mb-0 mt-1 ps-3">
              {failures.map((item) => <li key={item.id}><strong>{result.labels[item.id] || item.id}:</strong> {item.error}</li>)}
            </ul>
          )}
        </div>
      )}

      {dialog && (
        <div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4" style={{ zIndex: 1130, background: "rgba(15, 23, 42, .65)" }} role="dialog" aria-modal="true" aria-labelledby={`${idPrefix}-bulk-title`}>
          <div className="bg-white rounded-3 shadow-lg w-100 d-flex flex-column" style={{ maxWidth: 560, maxHeight: "90dvh" }}>
            <div className="border-bottom p-3">
              <h5 id={`${idPrefix}-bulk-title`} className="mb-0">{dialog === "approve" ? "Approve" : "Reject"} {plural(selection.count)}?</h5>
            </div>
            <div className="p-3 overflow-auto">
              <ul className="small ps-3 mb-3">
                {selectedLabels.slice(0, 10).map((item) => <li key={item.id}>{item.label}</li>)}
                {selectedLabels.length > 10 && <li className="text-muted">and {selectedLabels.length - 10} more</li>}
              </ul>
              {note && <div className="alert alert-light border small py-2">{note}</div>}
              {dialog === "reject" && <div className="alert alert-warning small py-2">If you are not the final approver for a request, your rejection is recorded and the request goes to the final approver for the binding decision. It is not closed yet.</div>}
              <div className="small text-muted mb-2">Each request still goes through its normal checks. Any request that fails a check is skipped and listed afterwards; the others are still processed.</div>
              <label className="form-label small" htmlFor={`${idPrefix}-bulk-remarks`}>
                {dialog === "reject" ? "Rejection reason (required, sent to every employee)" : "Remarks (optional)"}
              </label>
              <textarea id={`${idPrefix}-bulk-remarks`} className="form-control" rows="3" maxLength="1000" value={remarks} onChange={(event) => setRemarks(event.target.value)} disabled={submitting} />
              {dialogError && <div className="alert alert-danger py-2 small mt-2 mb-0">{dialogError}</div>}
            </div>
            <div className="border-top p-3 d-flex justify-content-end gap-2">
              <button type="button" className="btn btn-light border" onClick={close} disabled={submitting}>Cancel</button>
              <button type="button" className={`btn ${dialog === "approve" ? "btn-success" : "btn-danger"}`} onClick={submit} disabled={submitting}>
                {submitting ? "Processing..." : `${dialog === "approve" ? "Approve" : "Reject"} ${selection.count}`}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}

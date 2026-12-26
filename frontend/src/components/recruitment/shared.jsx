import { useEffect } from "react";
import { STAGE_TONES, STATUS_TONES, whatsappNumber } from "./format.js";

export function Modal({ title, subtitle, onClose, children, footer, size = "lg", labelId = "recruitment-modal-title" }) {
  useEffect(() => {
    const onKey = (event) => { if (event.key === "Escape") onClose?.(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="modal d-block recruitment-modal" role="dialog" aria-modal="true" aria-labelledby={labelId}
      onMouseDown={(event) => { if (event.target === event.currentTarget) onClose?.(); }}>
      <div className={`modal-dialog modal-dialog-centered modal-dialog-scrollable ${size ? `modal-${size}` : ""}`}>
        <div className="modal-content">
          <div className="modal-header">
            <div>
              <h2 className="modal-title h5 mb-0" id={labelId}>{title}</h2>
              {subtitle && <div className="small text-muted">{subtitle}</div>}
            </div>
            <button type="button" className="btn-close" aria-label="Close" onClick={onClose} />
          </div>
          <div className="modal-body">{children}</div>
          {footer && <div className="modal-footer">{footer}</div>}
        </div>
      </div>
    </div>
  );
}

export function ContactLinks({ mobile, email, compact = false }) {
  if (!mobile && !email) return null;
  return (
    <span className="d-inline-flex flex-wrap gap-1 align-items-center">
      {mobile && (
        <a className="btn btn-sm btn-outline-success" href={`tel:+${whatsappNumber(mobile)}`} title={`Call ${mobile}`} onClick={(event) => event.stopPropagation()}>
          <i className="bi bi-telephone" aria-hidden="true" />{!compact && <span className="ms-1">{mobile}</span>}
          {compact && <span className="visually-hidden">Call {mobile}</span>}
        </a>
      )}
      {mobile && (
        <a className="btn btn-sm btn-outline-success" href={`https://wa.me/${whatsappNumber(mobile)}`} target="_blank" rel="noopener noreferrer"
          title="Open WhatsApp chat" onClick={(event) => event.stopPropagation()}>
          <i className="bi bi-whatsapp" aria-hidden="true" /><span className="visually-hidden">WhatsApp</span>
        </a>
      )}
      {email && !compact && (
        <a className="btn btn-sm btn-outline-secondary" href={`mailto:${email}`} title={`Email ${email}`} onClick={(event) => event.stopPropagation()}>
          <i className="bi bi-envelope" aria-hidden="true" /><span className="visually-hidden">Email {email}</span>
        </a>
      )}
    </span>
  );
}

export function StageBadge({ stage, label }) {
  return <span className={`badge text-bg-${STAGE_TONES[stage] || "secondary"}`}>{label || stage}</span>;
}

export function StatusBadge({ status, label }) {
  if (!status || status === "active") return null;
  return <span className={`badge text-bg-${STATUS_TONES[status] || "secondary"}`}>{label || status}</span>;
}

export function Rating({ value = 0, onChange, disabled }) {
  return (
    <span className="recruitment-rating" role="group" aria-label="Candidate rating">
      {[1, 2, 3, 4, 5].map((star) => (
        <button key={star} type="button" className="btn btn-link p-0 border-0" disabled={disabled || !onChange}
          aria-label={`${star} star${star > 1 ? "s" : ""}`} aria-pressed={star <= (value || 0)}
          onClick={() => onChange?.(star === value ? 0 : star)}>
          <i className={`bi ${star <= (value || 0) ? "bi-star-fill text-warning" : "bi-star text-muted"}`} aria-hidden="true" />
        </button>
      ))}
    </span>
  );
}

export function EmptyState({ icon = "inbox", children }) {
  return (
    <div className="text-center text-muted py-4">
      <i className={`bi bi-${icon} fs-3 d-block mb-2`} aria-hidden="true" />
      {children}
    </div>
  );
}

export function Alert({ error, notice, onClose }) {
  if (!error && !notice) return null;
  return (
    <div className={`alert ${error ? "alert-danger" : "alert-success"} d-flex justify-content-between align-items-start py-2`} role={error ? "alert" : "status"}>
      <span>{error || notice}</span>
      {onClose && <button type="button" className="btn-close btn-sm ms-2" aria-label="Dismiss" onClick={onClose} />}
    </div>
  );
}

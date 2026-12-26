import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import PdfPages from "./PdfPages.jsx";
import { isNativeApp, prefersNativePdf, savePdfBlob, sharePdfBlob } from "../services/pdfFiles.js";


/**
 * Full-screen PDF viewer used for HRMS guides.
 * Desktop browsers show their own PDF viewer; phones, tablets and the mobile
 * app draw the pages with PDF.js. Download works in browsers and in the app.
 *
 * loadPdf: () => Promise<Blob>, called once when the viewer opens. An image
 * blob is shown as a picture (used by the mobile app for scanned documents).
 */
export default function PdfDocumentViewer({ title, subtitle, fileName, loadPdf, onClose }) {
  const [blob, setBlob] = useState(null);
  const [url, setUrl] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState("");
  const [nativePdf] = useState(prefersNativePdf);
  const closeRef = useRef(null);
  const loadRef = useRef(loadPdf);
  const native = isNativeApp();

  useEffect(() => {
    let active = true;
    let objectUrl = "";
    loadRef.current()
      .then((pdf) => {
        if (!active) return;
        if (!pdf?.size) throw new Error("The server returned an empty PDF. Please try again.");
        objectUrl = URL.createObjectURL(pdf);
        setBlob(pdf);
        setUrl(objectUrl);
      })
      .catch((err) => { if (active) setError(err?.message || "Unable to load the PDF."); });
    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, []);

  // Lock background scrolling (the app scrolls inside .main-content) and support Escape.
  useEffect(() => {
    const scroller = document.querySelector(".main-content");
    const previous = [document.body.style.overflow, scroller?.style.overflow];
    document.body.style.overflow = "hidden";
    if (scroller) scroller.style.overflow = "hidden";
    closeRef.current?.focus();
    const onKey = (event) => { if (event.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = previous[0];
      if (scroller) scroller.style.overflow = previous[1] || "";
      document.removeEventListener("keydown", onKey);
    };
  }, [onClose]);

  const run = async (kind, action) => {
    if (!blob || busy) return;
    setBusy(kind);
    setMessage("");
    try {
      setMessage((await action()) || "");
    } catch (err) {
      setMessage(err?.message || "The action failed. Please try again.");
    } finally {
      setBusy("");
    }
  };

  return createPortal(
    <div className="hrms-pdf-viewer-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <section className="hrms-pdf-viewer" role="dialog" aria-modal="true" aria-label={title}>
        <header className="hrms-pdf-viewer-head">
          <div className="min-w-0">
            <h2 className="h6 mb-0 text-truncate"><i className="bi bi-file-earmark-pdf me-1" aria-hidden="true" />{title}</h2>
            {subtitle && <small className="text-muted d-block text-truncate">{subtitle}</small>}
          </div>
          <div className="hrms-pdf-viewer-actions">
            <button type="button" className="btn btn-primary btn-sm" disabled={!blob || Boolean(busy)} onClick={() => run("download", () => savePdfBlob(blob, fileName))}>
              <i className={`bi ${busy === "download" ? "bi-hourglass-split" : "bi-download"} me-1`} aria-hidden="true" />
              {busy === "download" ? "Saving…" : "Download"}
            </button>
            {native && (
              <button type="button" className="btn btn-outline-primary btn-sm" disabled={!blob || Boolean(busy)} onClick={() => run("share", () => sharePdfBlob(blob, fileName, title))}>
                <i className="bi bi-box-arrow-up me-1" aria-hidden="true" />Open / Share
              </button>
            )}
            <button type="button" ref={closeRef} className="btn btn-outline-secondary btn-sm" onClick={onClose}>
              <i className="bi bi-x-lg me-1" aria-hidden="true" />Close
            </button>
          </div>
        </header>
        {message && <div className="hrms-pdf-viewer-status small" role="status" aria-live="polite">{message}</div>}
        <div className="hrms-pdf-viewer-body">
          {error ? <div className="payslip-message payslip-message-error" role="alert">{error}</div>
            : !url ? <div className="payslip-message">Loading PDF…</div>
              : blob?.type.startsWith("image/") ? <div className="overflow-auto p-2 text-center"><img src={url} alt={title} className="img-fluid" /></div>
              : nativePdf ? <iframe title={title} src={url} />
                : <PdfPages url={url} title={title} />}
        </div>
      </section>
    </div>,
    document.body,
  );
}

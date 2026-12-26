import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { getWfhGuidance, getWfhGuidancePdf } from "../services/userGuideApi.js";
import { isNativeApp, savePdfBlob, sharePdfBlob } from "../services/pdfFiles.js";

const PDF_FILE_NAME = "HRMS_WFH_Attendance_Guidance.pdf";
// Same body format as the PDF (backend/app/wfh_guidance_content.py).
const LABEL_PATTERN = /^([^:.\n]{2,70}):\s+([\s\S]+)$/;
const STEP_PATTERN = /^(\d{1,2})\.\s+(.+)$/;
const BULLET_PATTERN = /^[-•]\s+(.+)$/;

function WithLabel({ text }) {
  const match = LABEL_PATTERN.exec(text);
  if (!match) return text;
  return <><strong>{match[1].trim()}:</strong> {match[2].trim()}</>;
}

// Blank lines separate paragraphs; "1. " lines become a numbered list, "- " lines a bullet list.
function parseBody(body) {
  const blocks = [];
  for (const chunk of String(body || "").replace(/\r\n/g, "\n").split(/\n\s*\n/)) {
    let text = [];
    let list = null;
    const flushText = () => { if (text.length) { blocks.push({ type: "p", text: text.join(" ") }); text = []; } };
    const flushList = () => { if (list) { blocks.push(list); list = null; } };
    for (const raw of chunk.split("\n")) {
      const line = raw.trim();
      if (!line) continue;
      const step = STEP_PATTERN.exec(line);
      const bullet = BULLET_PATTERN.exec(line);
      const type = step ? "ol" : bullet ? "ul" : "";
      if (type) {
        flushText();
        if (list?.type !== type) { flushList(); list = { type, start: step ? Number(step[1]) : 1, items: [] }; }
        list.items.push(step ? step[2] : bullet[1]);
      } else {
        flushList();
        text.push(line);
      }
    }
    flushText();
    flushList();
  }
  return blocks;
}

function SectionBody({ body }) {
  return parseBody(body).map((block, index) => {
    if (block.type === "p") return <p key={index}><WithLabel text={block.text} /></p>;
    const List = block.type;
    return (
      <List key={index} start={block.type === "ol" ? block.start : undefined}>
        {block.items.map((item, i) => <li key={i}><WithLabel text={item} /></li>)}
      </List>
    );
  });
}

/**
 * In-app WFH Attendance guidance: the guidance is shown as a readable page
 * (contents + sections) instead of a PDF. The PDF stays available through
 * Download PDF (and Open / Share in the mobile app).
 */
export default function WfhGuidanceViewer({ onClose }) {
  const [guide, setGuide] = useState(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState("");
  const [openSection, setOpenSection] = useState(0);
  const closeRef = useRef(null);
  const native = isNativeApp();

  useEffect(() => {
    let active = true;
    getWfhGuidance()
      .then((data) => { if (active) setGuide(data); })
      .catch((err) => { if (active) setError(err?.message || "Unable to load the WFH Attendance guidance."); });
    return () => { active = false; };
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

  const runPdf = async (kind) => {
    if (busy) return;
    setBusy(kind);
    setMessage("");
    try {
      const blob = await getWfhGuidancePdf();
      const result = kind === "share"
        ? await sharePdfBlob(blob, PDF_FILE_NAME, "WFH Attendance Guidance")
        : await savePdfBlob(blob, PDF_FILE_NAME);
      setMessage(result || "");
    } catch (err) {
      setMessage(err?.message || "The PDF could not be prepared. Please try again.");
    } finally {
      setBusy("");
    }
  };

  const goToSection = (index) => {
    setOpenSection(index);
    requestAnimationFrame(() => {
      document.getElementById(`wfh-guide-section-${index}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  };

  const sections = guide?.sections || [];

  return createPortal(
    <div className="hrms-pdf-viewer-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <section className="hrms-pdf-viewer wfh-guide-viewer" role="dialog" aria-modal="true" aria-label="WFH Attendance Guidance">
        <header className="hrms-pdf-viewer-head">
          <div className="min-w-0">
            <h2 className="h6 mb-0 text-truncate"><i className="bi bi-journal-text me-1" aria-hidden="true" />WFH Attendance Guidance</h2>
            <small className="text-muted d-block text-truncate">Registration, check-in, breaks, check-out, GPS tracking and common problems</small>
          </div>
          <div className="hrms-pdf-viewer-actions">
            <button type="button" className="btn btn-outline-primary btn-sm" disabled={Boolean(busy)} onClick={() => runPdf("download")}>
              <i className={`bi ${busy === "download" ? "bi-hourglass-split" : "bi-download"} me-1`} aria-hidden="true" />
              {busy === "download" ? "Preparing…" : "Download PDF"}
            </button>
            {native && (
              <button type="button" className="btn btn-outline-primary btn-sm" disabled={Boolean(busy)} onClick={() => runPdf("share")}>
                <i className="bi bi-box-arrow-up me-1" aria-hidden="true" />Open / Share
              </button>
            )}
            <button type="button" ref={closeRef} className="btn btn-outline-secondary btn-sm" onClick={onClose}>
              <i className="bi bi-x-lg me-1" aria-hidden="true" />Close
            </button>
          </div>
        </header>
        {message && <div className="hrms-pdf-viewer-status small" role="status" aria-live="polite">{message}</div>}
        <div className="wfh-guide-body">
          {error ? <div className="payslip-message payslip-message-error" role="alert">{error}</div>
            : !guide ? <div className="payslip-message">Loading guidance…</div>
              : (
                <article className="wfh-guide-article">
                  <h3 className="wfh-guide-title">{guide.title}</h3>
                  {guide.intro && <p className="wfh-guide-intro">{guide.intro}</p>}
                  <nav className="wfh-guide-toc" aria-label="Guidance contents">
                    <div className="wfh-guide-toc-label">Contents</div>
                    <ol>
                      {sections.map((section, index) => (
                        <li key={section.title}>
                          <button type="button" className="btn btn-link p-0 text-start" onClick={() => goToSection(index)}>{section.title}</button>
                        </li>
                      ))}
                    </ol>
                  </nav>
                  {sections.map((section, index) => {
                    const open = openSection === index;
                    return (
                        <section key={section.title} id={`wfh-guide-section-${index}`} className={`wfh-guide-section${open ? " is-open" : ""}`}>
                          <h4>
                            <button type="button" aria-expanded={open} onClick={() => setOpenSection(open ? -1 : index)}>
                              <span className="wfh-guide-num">{index + 1}</span>
                              <span className="flex-grow-1">{section.title}</span>
                              <i className={`bi ${open ? "bi-chevron-up" : "bi-chevron-down"}`} aria-hidden="true" />
                            </button>
                          </h4>
                          {open && <div className="wfh-guide-section-body"><SectionBody body={section.body} /></div>}
                        </section>
                    );
                  })}
                  <p className="wfh-guide-note">This guidance does not override company attendance policy or HR Admin decisions.</p>
                </article>
              )}
        </div>
      </section>
    </div>,
    document.body,
  );
}

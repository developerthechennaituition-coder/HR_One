import { useEffect, useRef, useState } from "react";

const Icon = ({ name }) => <i className={`bi bi-${name}`} aria-hidden="true" />;


// Pages are drawn with PDF.js because phones and the mobile app cannot show a
// PDF in an iframe (see prefersNativePdf in services/pdfFiles.js).
const ZOOM_STEPS = [1, 1.5, 2, 3];

// Renders every page of the PDF onto canvases sized to the pane width.
export default function PdfPages({ url, title }) {
  const paneRef = useRef(null);
  const pagesRef = useRef(null);
  const [doc, setDoc] = useState(null);
  const [error, setError] = useState("");
  const [width, setWidth] = useState(0);
  const [zoom, setZoom] = useState(0);

  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => setWidth(Math.floor(entry.contentRect.width)));
    observer.observe(paneRef.current);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    let active = true;
    let task;
    let loaded;
    (async () => {
      const pdfjs = await import("pdfjs-dist/legacy/build/pdf.mjs");
      const { default: workerSrc } = await import("pdfjs-dist/legacy/build/pdf.worker.min.mjs?url");
      pdfjs.GlobalWorkerOptions.workerSrc = workerSrc;
      task = pdfjs.getDocument(url);
      loaded = await task.promise;
      if (active) setDoc(loaded);
    })().catch((err) => { if (active) setError(err?.message || "Unable to display the PDF."); });
    return () => { active = false; task?.destroy(); };
  }, [url]);

  useEffect(() => {
    const holder = pagesRef.current;
    if (!doc || !width || !holder) return undefined;
    let active = true;
    const tasks = [];
    (async () => {
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      const canvases = [];
      for (let number = 1; number <= doc.numPages; number += 1) {
        const page = await doc.getPage(number);
        if (!active) return;
        const scale = ((width - 16) / page.getViewport({ scale: 1 }).width) * ZOOM_STEPS[zoom];
        const viewport = page.getViewport({ scale: scale * ratio });
        const canvas = document.createElement("canvas");
        canvas.width = Math.floor(viewport.width);
        canvas.height = Math.floor(viewport.height);
        canvas.style.width = `${Math.floor(viewport.width / ratio)}px`;
        canvas.setAttribute("role", "img");
        canvas.setAttribute("aria-label", `${title} — page ${number} of ${doc.numPages}`);
        const task = page.render({ canvas, canvasContext: canvas.getContext("2d"), viewport });
        tasks.push(task);
        await task.promise;
        canvases.push(canvas);
      }
      if (active) holder.replaceChildren(...canvases);
    })().catch((err) => {
      if (active && err?.name !== "RenderingCancelledException") setError(err?.message || "Unable to display the PDF.");
    });
    return () => { active = false; tasks.forEach((task) => task.cancel()); };
  }, [doc, width, zoom, title]);

  return (
    <div className="payslip-pdf-canvas-pane" ref={paneRef}>
      {error ? <div className="payslip-message payslip-message-error">{error}</div> : (
        <>
          {!doc && <div className="payslip-message">Loading PDF preview…</div>}
          <div className="payslip-pdf-pages" ref={pagesRef} />
          {doc && (
            <div className="payslip-pdf-zoom" role="group" aria-label="PDF zoom">
              <button type="button" onClick={() => setZoom((value) => Math.max(0, value - 1))} disabled={zoom === 0} aria-label="Zoom out"><Icon name="zoom-out" /></button>
              <span aria-live="polite">{ZOOM_STEPS[zoom] * 100}%</span>
              <button type="button" onClick={() => setZoom((value) => Math.min(ZOOM_STEPS.length - 1, value + 1))} disabled={zoom === ZOOM_STEPS.length - 1} aria-label="Zoom in"><Icon name="zoom-in" /></button>
            </div>
          )}
        </>
      )}
    </div>
  );
}


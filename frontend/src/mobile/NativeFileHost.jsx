import { useCallback, useEffect, useState } from "react";
import PdfDocumentViewer from "../components/PdfDocumentViewer.jsx";
import { NATIVE_FILE_MESSAGE_EVENT, NATIVE_FILE_OPEN_EVENT } from "../services/nativeFiles.js";

/** Shows files opened with openFileInApp and messages from saveFileInApp. */
export default function NativeFileHost() {
  const [file, setFile] = useState(null);
  const [message, setMessage] = useState("");
  const close = useCallback(() => setFile(null), []);

  useEffect(() => {
    let nextId = 1;
    const onOpen = (event) => setFile({ ...event.detail, id: nextId++ });
    const onMessage = (event) => setMessage(event.detail);
    window.addEventListener(NATIVE_FILE_OPEN_EVENT, onOpen);
    window.addEventListener(NATIVE_FILE_MESSAGE_EVENT, onMessage);
    return () => {
      window.removeEventListener(NATIVE_FILE_OPEN_EVENT, onOpen);
      window.removeEventListener(NATIVE_FILE_MESSAGE_EVENT, onMessage);
    };
  }, []);

  useEffect(() => {
    if (!message) return undefined;
    const timer = window.setTimeout(() => setMessage(""), 7000);
    return () => window.clearTimeout(timer);
  }, [message]);

  return (
    <>
      {file && (
        <PdfDocumentViewer key={file.id} title={file.fileName} fileName={file.fileName}
          loadPdf={() => Promise.resolve(file.blob)} onClose={close} />
      )}
      <div role="status" aria-live="polite" className="position-fixed start-0 end-0 px-3"
        style={{ bottom: "calc(16px + env(safe-area-inset-bottom))", zIndex: 1310, pointerEvents: "none" }}>
        {message && (
          <div className="alert alert-success shadow d-flex align-items-center justify-content-between gap-2 mb-0 text-break"
            style={{ pointerEvents: "auto" }}>
            {message}
            <button type="button" className="btn-close flex-shrink-0" aria-label="Dismiss" onClick={() => setMessage("")} />
          </div>
        )}
      </div>
    </>
  );
}

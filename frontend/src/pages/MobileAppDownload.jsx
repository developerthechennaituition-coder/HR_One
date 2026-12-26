import { Browser } from "@capacitor/browser";
import { Capacitor } from "@capacitor/core";
import { useCallback, useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import useLiveRefresh from "../services/useLiveRefresh.js";

function formatBytes(bytes) {
  const value = Number(bytes);
  if (bytes === null || bytes === undefined || !Number.isFinite(value) || value <= 0) return "—";
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

export default function MobileAppDownload({ session }) {
  const [release, setRelease] = useState(null);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    try {
      const response = await fetch(`${HRONE_API_BASE}/api/mobile/releases/latest?platform=android`, {
        cache: "no-store", headers: { Authorization: `Bearer ${session?.token || ""}` },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : `Unable to load mobile release (${response.status}).`);
      setRelease(data?.available ? data : null);
      setError("");
    } catch (err) {
      setError(err?.message || "Unable to load the current HRMS mobile release.");
    } finally {
      setLoaded(true);
    }
  }, [session?.token]);

  useEffect(() => { void load(); }, [load]);
  // A release published or withdrawn by HR Admin appears without a reload.
  useLiveRefresh(load, { intervalMs: 5 * 60 * 1000 });

  const download = async () => {
    if (!release?.download_link_endpoint || busy) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const response = await fetch(`${HRONE_API_BASE}${release.download_link_endpoint}`, {
        method: "POST", headers: { Authorization: `Bearer ${session?.token || ""}` }, cache: "no-store",
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data?.download_url) {
        throw new Error(typeof data?.detail === "string" ? data.detail : "Unable to create a secure APK download link.");
      }
      const target = new URL(data.download_url, HRONE_API_BASE || window.location.origin).href;
      // The app's WebView cannot save an APK itself; hand the one-time link
      // to the system browser, which downloads it and offers installation.
      if (Capacitor.isNativePlatform()) await Browser.open({ url: target });
      else window.location.assign(target);
      setNotice("Your secure download is starting. The link works for 15 minutes and only for your account.");
    } catch (err) {
      setError(err?.message || "Unable to start the APK download.");
    } finally {
      setBusy(false);
    }
  };

  const appName = release?.app_name || "HRMS";
  return <main className="container-fluid py-3 px-2 px-md-4" style={{ maxWidth: 1040 }}>
    <header className="mb-4">
      <h1 className="h3 mb-1">HRMS Mobile App Download</h1>
      <p className="text-muted mb-0">Download the approved Android application and access HRMS modules from your phone.</p>
    </header>
    {error && <div className="alert alert-danger" role="alert">{error}</div>}
    {notice && <div className="alert alert-success" role="status">{notice}</div>}
    <section className="card border-0 shadow-sm"><div className="card-body p-3 p-md-4">
      <div className="d-flex align-items-center gap-3 mb-3">
        <div className="rounded-3 bg-primary-subtle text-primary p-3 flex-shrink-0"><i className="bi bi-phone fs-2" aria-hidden="true" /></div>
        <div className="min-w-0">
          <h2 className="h5 mb-1 text-break">{appName} for Android</h2>
          <div className="small text-muted">Official company mobile application</div>
        </div>
      </div>
      {!loaded ? (
        <div className="text-muted small" role="status"><span className="spinner-border spinner-border-sm me-2" aria-hidden="true" />Checking for the latest release…</div>
      ) : release ? <>
        <dl className="row g-3 mb-3">
          <div className="col-6 col-md-3"><dt className="small text-muted fw-normal">Application</dt><dd className="fw-semibold mb-0 text-break">{appName}</dd></div>
          <div className="col-6 col-md-3"><dt className="small text-muted fw-normal">Version</dt><dd className="fw-semibold mb-0">{release.version || "—"}</dd></div>
          <div className="col-6 col-md-3"><dt className="small text-muted fw-normal">Release date</dt><dd className="fw-semibold mb-0">{release.published_at ? new Date(release.published_at).toLocaleDateString() : "—"}</dd></div>
          <div className="col-6 col-md-3"><dt className="small text-muted fw-normal">File size</dt><dd className="fw-semibold mb-0">{formatBytes(release.size_bytes)}</dd></div>
          <div className="col-12"><dt className="small text-muted fw-normal">Release notes</dt><dd className="mb-0" style={{ whiteSpace: "pre-line" }}>{release.release_notes || "Latest approved HRMS Android release."}</dd></div>
        </dl>
        <button type="button" className="btn btn-primary" onClick={download} disabled={busy}>
          <i className="bi bi-download me-2" aria-hidden="true" />{busy ? "Preparing secure download…" : `Download ${appName} APK`}
        </button>
        {release.sha256 && <p className="small text-muted text-break mt-3 mb-0">SHA-256: {release.sha256}</p>}
      </> : <div className="alert alert-info mb-0">No Android release is currently available. Please contact HR Admin.</div>}
      <p className="small text-muted mt-3 mb-0">After downloading, open the APK and follow Android's installation prompts. Installing a new version updates the existing app and keeps your data. Only install HRMS releases published by your organization.</p>
    </div></section>
  </main>;
}

import { useCallback, useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { DATA_MUTATED_EVENT, SERVER_DATA_CHANGED_EVENT } from "../services/useLiveRefresh.js";

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(Number(bytes))) return "—";
  return `${(Number(bytes) / (1024 * 1024)).toFixed(1)} MB`;
}

function errorDetail(result, status) {
  return typeof result?.detail === "string" ? result.detail : `Request failed (${status}).`;
}

// fetch() cannot report upload progress, and APKs are often 50–150 MB.
function uploadWithProgress(url, token, form, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100));
    };
    xhr.onload = () => {
      let result = {};
      try { result = JSON.parse(xhr.responseText || "{}"); } catch { result = {}; }
      if (xhr.status >= 200 && xhr.status < 300) resolve(result);
      else reject(new Error(errorDetail(result, xhr.status)));
    };
    xhr.onerror = () => reject(new Error("The upload was interrupted. Check your connection and try again."));
    xhr.onabort = () => reject(new Error("The upload was cancelled."));
    xhr.send(form);
  });
}

export default function MobileReleaseManagement({ session }) {
  const [releases, setReleases] = useState([]);
  const [version, setVersion] = useState("");
  const [appName, setAppName] = useState("HRMS");
  const [releaseNotes, setReleaseNotes] = useState("");
  const [uploadProgress, setUploadProgress] = useState(null);
  const [apk, setApk] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const request = useCallback(async (path, options = {}) => {
    const response = await fetch(`${HRONE_API_BASE}${path}`, {
      ...options,
      headers: {
        Authorization: `Bearer ${session?.token || ""}`,
        ...(options.headers || {}),
      },
      cache: "no-store",
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errorDetail(result, response.status));
    return result;
  }, [session?.token]);

  const loadReleases = useCallback(async () => {
    setError("");
    try {
      const result = await request("/api/mobile/admin/releases");
      setReleases(Array.isArray(result.items) ? result.items : []);
    } catch (loadError) {
      setError(loadError.message || "Unable to load mobile application releases.");
    }
  }, [request]);

  useEffect(() => { void loadReleases(); }, [loadReleases]);
  useEffect(() => {
    // Another HR Admin may publish or disable a release meanwhile.
    const refresh = () => { if (document.visibilityState === "visible" && !busy) void loadReleases(); };
    window.addEventListener(DATA_MUTATED_EVENT, refresh);
    window.addEventListener(SERVER_DATA_CHANGED_EVENT, refresh);
    return () => {
      window.removeEventListener(DATA_MUTATED_EVENT, refresh);
      window.removeEventListener(SERVER_DATA_CHANGED_EVENT, refresh);
    };
  }, [busy, loadReleases]);

  const highestVersionCode = releases.reduce((highest, item) => Math.max(highest, Number(item.version_code) || 0), 0);

  const publish = async (event) => {
    event.preventDefault();
    if (!apk || busy) return;
    if (/debug|unsigned/i.test(apk.name || "")) {
      setNotice("");
      setError(`"${apk.name}" looks like a debug or unsigned build. Upload the signed release APK (app-release.apk), built with the production signing key.`);
      return;
    }
    const formElement = event.currentTarget;
    setBusy(true);
    setError("");
    setNotice("");
    setUploadProgress(0);
    try {
      const form = new FormData();
      form.append("version", version.trim());
      form.append("app_name", appName.trim());
      form.append("release_notes", releaseNotes.trim());
      form.append("apk", apk);
      const published = await uploadWithProgress(
        `${HRONE_API_BASE}/api/mobile/admin/releases/android`,
        session?.token || "",
        form,
        setUploadProgress,
      );
      setVersion("");
      setReleaseNotes("");
      setApk(null);
      formElement.reset();
      setNotice(`${published.app_name || "HRMS"} ${published.version} was published and is now the version every HRMS user downloads.`);
      window.dispatchEvent(new CustomEvent(DATA_MUTATED_EVENT, { detail: { source: "local" } }));
      await loadReleases();
    } catch (publishError) {
      setError(publishError.message || "Unable to publish the Android release.");
    } finally {
      setBusy(false);
      setUploadProgress(null);
    }
  };

  const setAvailability = async (release, available) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await request(`/api/mobile/admin/releases/${encodeURIComponent(release.id)}/availability`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ available }),
      });
      setNotice(available ? `Version ${release.version} is available and active.` : `Version ${release.version} is unavailable.`);
      await loadReleases();
    } catch (availabilityError) {
      setError(availabilityError.message || "Unable to update release availability.");
    } finally {
      setBusy(false);
    }
  };

  const activate = async (release) => {
    if (
      Number(release.version_code) < highestVersionCode &&
      !window.confirm(`Version ${release.version} is older than the newest published build. New installs will get this version, but phones that already have a newer HRMS app cannot downgrade to it. Make it current anyway?`)
    ) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await request(`/api/mobile/admin/releases/${encodeURIComponent(release.id)}/activate`, { method: "POST" });
      setNotice(`Version ${release.version} is now active.`);
      await loadReleases();
    } catch (activationError) {
      setError(activationError.message || "Unable to activate this release.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="container-fluid py-3 px-2 px-md-4">
      <header className="mb-4">
        <h1 className="h3 mb-1">Mobile App Releases</h1>
        <p className="text-muted mb-0">Publish signed Android APKs and manage release availability.</p>
      </header>

      {error && <div className="alert alert-danger" role="alert">{error}</div>}
      {notice && <div className="alert alert-success" role="status">{notice}</div>}

      <div className="card border-0 shadow-sm mb-4">
        <div className="card-body p-3 p-md-4">
          <h2 className="h5 mb-3">Publish Android release</h2>
          <form onSubmit={publish}>
            <div className="row g-3">
              <div className="col-12 col-md-4">
                <label className="form-label" htmlFor="mobile-release-name">Application name</label>
                <input
                  id="mobile-release-name"
                  className="form-control"
                  value={appName}
                  onChange={(event) => setAppName(event.target.value)}
                  maxLength="80"
                  placeholder="HRMS"
                />
              </div>
              <div className="col-12 col-md-4">
                <label className="form-label" htmlFor="mobile-release-version">Version</label>
                <input
                  id="mobile-release-version"
                  className="form-control"
                  value={version}
                  onChange={(event) => setVersion(event.target.value)}
                  placeholder="1.2.3"
                  pattern="\d+\.\d+\.\d+(-[0-9A-Za-z.\-]+)?"
                  required
                />
              </div>
              <div className="col-12 col-md-4">
                <label className="form-label" htmlFor="mobile-release-apk">Signed APK</label>
                <input
                  id="mobile-release-apk"
                  className="form-control"
                  type="file"
                  accept=".apk,application/vnd.android.package-archive"
                  onChange={(event) => setApk(event.target.files?.[0] || null)}
                  required
                />
                <div className="form-text">The server verifies the APK structure, package name, version and signing certificate. Each release needs a higher Android version code than the previous one so installed apps can update.</div>
              </div>
              <div className="col-12">
                <label className="form-label" htmlFor="mobile-release-notes">Release notes</label>
                <textarea
                  id="mobile-release-notes"
                  className="form-control"
                  rows="3"
                  maxLength="10000"
                  value={releaseNotes}
                  onChange={(event) => setReleaseNotes(event.target.value)}
                />
              </div>
              <div className="col-12">
                {uploadProgress !== null && (
                  <div className="mb-2" aria-live="polite">
                    <div className="d-flex justify-content-between small mb-1">
                      <span>{uploadProgress < 100 ? "Uploading APK…" : "Verifying APK signature and contents…"}</span>
                      <span>{uploadProgress}%</span>
                    </div>
                    <div className="progress" role="progressbar" aria-label="APK upload progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow={uploadProgress}>
                      <div className={`progress-bar${uploadProgress >= 100 ? " progress-bar-striped progress-bar-animated" : ""}`} style={{ width: `${uploadProgress}%` }} />
                    </div>
                  </div>
                )}
                <button className="btn btn-primary" type="submit" disabled={busy || !apk}>
                  {busy ? "Publishing…" : "Publish release"}
                </button>
              </div>
            </div>
          </form>
        </div>
      </div>

      <div className="card border-0 shadow-sm">
        <div className="card-body p-3 p-md-4">
          <div className="d-flex align-items-center justify-content-between gap-2 mb-3">
            <h2 className="h5 mb-0">Published releases</h2>
            <button type="button" className="btn btn-sm btn-outline-secondary" onClick={loadReleases} disabled={busy}>Refresh</button>
          </div>
          <div className="table-responsive">
            <table className="table align-middle mb-0">
              <thead><tr><th>Release</th><th>Published</th><th>Size</th><th>Status</th><th aria-label="Actions" /></tr></thead>
              <tbody>
                {releases.map((release) => (
                  <tr key={release.id}>
                    <td style={{ minWidth: 220 }}>
                      <strong>{release.app_name || "HRMS"} {release.version}</strong>
                      {release.version_code ? <span className="small text-muted ms-1">(code {release.version_code})</span> : null}
                      {release.release_notes && <div className="small text-wrap" style={{ whiteSpace: "pre-line" }}>{release.release_notes}</div>}
                      <div className="small text-muted text-break" title="SHA-256 checksum">{release.sha256}</div>
                    </td>
                    <td>{release.published_at ? new Date(release.published_at).toLocaleString() : "—"}</td>
                    <td>{formatBytes(release.size_bytes)}</td>
                    <td>
                      {release.is_current && <span className="badge text-bg-primary me-1">Current</span>}
                      <span className={`badge ${release.is_available ? "text-bg-success" : "text-bg-secondary"}`}>
                        {release.is_available ? "Available" : "Unavailable"}
                      </span>
                    </td>
                    <td className="text-end">
                      <div className="d-flex flex-wrap justify-content-end gap-2">
                        {release.is_available && !release.is_current && (
                          <button type="button" className="btn btn-sm btn-outline-primary" disabled={busy} onClick={() => activate(release)}>Make current</button>
                        )}
                        <button
                          type="button"
                          className={`btn btn-sm ${release.is_available ? "btn-outline-danger" : "btn-outline-success"}`}
                          disabled={busy}
                          onClick={() => setAvailability(release, !release.is_available)}
                        >
                          {release.is_available ? "Disable" : "Restore"}
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
                {!releases.length && <tr><td colSpan="5" className="text-center text-muted py-4">No Android releases have been published.</td></tr>}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </section>
  );
}

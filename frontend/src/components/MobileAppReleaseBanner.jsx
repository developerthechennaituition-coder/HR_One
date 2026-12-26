import { App } from "@capacitor/app";
import { Browser } from "@capacitor/browser";
import { Capacitor } from "@capacitor/core";
import { useCallback, useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";

function getPlatform() {
  if (Capacitor.isNativePlatform()) return Capacitor.getPlatform();
  const agent = navigator.userAgent || "";
  if (/android/i.test(agent)) return "android";
  if (/iPad|iPhone|iPod/i.test(agent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)) return "ios";
  return "web";
}

function compareVersions(left, right) {
  const parse = (value) => String(value || "").split("-")[0].split(".").map((part) => Number(part) || 0);
  const a = parse(left);
  const b = parse(right);
  for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
    if ((a[index] || 0) !== (b[index] || 0)) return (a[index] || 0) - (b[index] || 0);
  }
  return 0;
}

export default function MobileAppReleaseBanner({ session }) {
  const platform = getPlatform();
  const token = session?.token || "";
  const [selectedPlatform, setSelectedPlatform] = useState(platform === "ios" ? "ios" : "android");
  const releasePlatform = platform === "web" ? selectedPlatform : platform;
  const [release, setRelease] = useState(null);
  const [installedVersion, setInstalledVersion] = useState("");
  const [installPrompt, setInstallPrompt] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [online, setOnline] = useState(navigator.onLine);
  const [dismissed, setDismissed] = useState(false);
  const iosPwaInstallHint = platform === "ios" &&
    !Capacitor.isNativePlatform() &&
    !(window.matchMedia("(display-mode: standalone)").matches || navigator.standalone);

  useEffect(() => {
    const onPrompt = (event) => {
      event.preventDefault();
      setInstallPrompt(event);
    };
    const onOnline = () => setOnline(true);
    const onOffline = () => setOnline(false);
    window.addEventListener("beforeinstallprompt", onPrompt);
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    return () => {
      window.removeEventListener("beforeinstallprompt", onPrompt);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
    };
  }, []);

  useEffect(() => {
    if (!Capacitor.isNativePlatform()) return;
    let active = true;
    App.getInfo().then((info) => { if (active) setInstalledVersion(info.version || ""); })
      .catch((infoError) => { if (active) setError(infoError.message || "Unable to read the installed app version."); });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!token || releasePlatform === "web") return;
    let active = true;
    fetch(`${HRONE_API_BASE}/api/mobile/releases/latest?platform=${encodeURIComponent(releasePlatform)}`, {
      cache: "no-store",
      headers: { Authorization: `Bearer ${token}` },
    }).then(async (response) => {
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : `Release check failed (${response.status}).`);
      if (active) setRelease(data);
    }).catch((fetchError) => {
      if (active && navigator.onLine) setError(fetchError.message || "Unable to check for mobile app updates.");
    });
    return () => { active = false; };
  }, [releasePlatform, token]);

  const installPwa = async () => {
    if (!installPrompt) return;
    try {
      await installPrompt.prompt();
      await installPrompt.userChoice;
      setInstallPrompt(null);
    } catch (installError) {
      setError(installError?.message || "Unable to open the app installation prompt.");
    }
  };

  const downloadAndroid = useCallback(async () => {
    if (!release?.download_link_endpoint || busy) return;
    setBusy(true);
    setError("");
    try {
      const response = await fetch(`${HRONE_API_BASE}${release.download_link_endpoint}`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.download_url) {
        throw new Error(typeof data?.detail === "string" ? data.detail : "The Android download is unavailable.");
      }
      const target = new URL(data.download_url, HRONE_API_BASE || window.location.origin);
      if (Capacitor.isNativePlatform()) await Browser.open({ url: target.href });
      else window.location.assign(target.href);
    } catch (downloadError) {
      setError(downloadError.message || "Unable to prepare the Android download.");
      setBusy(false);
    }
  }, [busy, release, token]);

  const openIosDistribution = async () => {
    if (!release?.distribution_url) return;
    try {
      if (Capacitor.isNativePlatform()) await Browser.open({ url: release.distribution_url });
      else window.open(release.distribution_url, "_blank", "noopener,noreferrer");
    } catch (openError) {
      setError(openError?.message || "Unable to open the iOS distribution page.");
    }
  };

  const updateAvailable = Boolean(
    release?.available && release?.version && installedVersion &&
    compareVersions(release.version, installedVersion) > 0
  );
  const showInstall = platform === "web" && Boolean(installPrompt);
  const showMobileRelease = releasePlatform !== "web" && Boolean(release?.available);
  if (dismissed || (!showInstall && !showMobileRelease && !iosPwaInstallHint && online)) return null;

  return (
    <aside className="alert alert-light border mx-2 mx-md-4 mt-3 mb-0 d-flex flex-column flex-md-row align-items-md-center justify-content-between gap-2" aria-label="Mobile app and connectivity">
      <div>
        {!online && <strong className="d-block text-warning-emphasis">Offline mode</strong>}
        {showInstall && <span>Install HRMS for a faster app-like experience. Web GPS tracking requires HRMS to remain open.</span>}
        {iosPwaInstallHint && <span>To install the HRMS web app on iPhone or iPad, use Share, then choose “Add to Home Screen”. Web GPS tracking requires HRMS to remain open.</span>}
        {showMobileRelease && (
          <>
            <strong className="d-block">{updateAvailable ? `HRMS ${release.version} is available` : `HRMS mobile app${release.version ? ` · ${release.version}` : ""}`}</strong>
            {release.release_notes && <span className="d-block small text-muted">{release.release_notes}</span>}
            {!updateAvailable && installedVersion && <span className="small text-muted">Installed version {installedVersion}</span>}
          </>
        )}
        {!online && <span className="d-block small">GPS samples remain saved locally and will synchronize when connectivity returns.</span>}
        {error && <span className="d-block small text-danger" role="status">{error}</span>}
      </div>
      <div className="d-flex flex-wrap align-items-center gap-2 flex-shrink-0">
        {platform === "web" && (
          <label className="visually-hidden" htmlFor="mobile-release-platform">Mobile platform</label>
        )}
        {platform === "web" && (
          <select
            id="mobile-release-platform"
            className="form-select form-select-sm w-auto"
            aria-label="Mobile app platform"
            value={selectedPlatform}
            onChange={(event) => {
              setSelectedPlatform(event.target.value);
              setRelease(null);
              setError("");
            }}
          >
            <option value="android">Android</option>
            <option value="ios">iOS</option>
          </select>
        )}
        {showInstall && <button className="btn btn-sm btn-primary" type="button" onClick={installPwa}>Install web app</button>}
        {showMobileRelease && releasePlatform === "android" && (
          <button className="btn btn-sm btn-primary" type="button" onClick={downloadAndroid} disabled={busy}>
            {busy ? "Preparing…" : updateAvailable ? "Download update" : "Download Android app"}
          </button>
        )}
        {showMobileRelease && releasePlatform === "ios" && release.distribution_url && (
          <button className="btn btn-sm btn-primary" type="button" onClick={openIosDistribution}>
            {updateAvailable ? "Open iOS update" : "Open iOS app"}
          </button>
        )}
        <button className="btn-close" type="button" aria-label="Dismiss mobile app notice" onClick={() => setDismissed(true)} />
      </div>
    </aside>
  );
}

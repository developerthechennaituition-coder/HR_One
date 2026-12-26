// Android phone-readiness checklist for WFH check-in.
//
// Background GPS only survives a long screen-off period, calls and other
// apps when every setting below is right. Android's own settings are read
// from the phone and ticked automatically; phone-maker settings (OPPO, vivo,
// Xiaomi, Samsung, Huawei ...) cannot be read, so each has a button that
// opens the right screen and a box the employee ticks. The list re-checks
// when the employee comes back to the app and tells the page whether Check
// In may be enabled. The steps per maker live in services/phoneReadiness.js.
import { useCallback, useEffect, useRef, useState } from "react";
import { App } from "@capacitor/app";
import { Capacitor } from "@capacitor/core";
import { Geolocation } from "@capacitor/geolocation";
import { LocalNotifications } from "@capacitor/local-notifications";
import { WfhBackgroundSettings } from "../services/wfhBackgroundSettings.js";
import { buildReadinessItems, OEM_GROUP_NAMES } from "../services/phoneReadiness.js";

const RECHECK_MS = 5000;

export function isAndroidApp() {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === "android";
}

function readConfirmations() {
  const confirmed = {};
  try {
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index);
      if (key?.startsWith("hrms_wfh_oem_") && localStorage.getItem(key) === "yes") confirmed[key] = true;
    }
  } catch { /* storage unavailable: nothing confirmed yet */ }
  return confirmed;
}

export default function WfhPhoneReadiness({ trackingRequired, onReadyChange }) {
  const [readiness, setReadiness] = useState(null);
  const [confirmed, setConfirmed] = useState(readConfirmations);
  const [failed, setFailed] = useState(false);
  const [notice, setNotice] = useState("");
  const onReadyChangeRef = useRef(onReadyChange);
  onReadyChangeRef.current = onReadyChange;
  const android = isAndroidApp();

  const refresh = useCallback(async () => {
    if (!android) return;
    try {
      setReadiness(await WfhBackgroundSettings.getReadiness());
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, [android]);

  useEffect(() => {
    if (!android) return undefined;
    void refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, RECHECK_MS);
    let listener;
    App.addListener("appStateChange", ({ isActive }) => { if (isActive) void refresh(); })
      .then((handle) => { listener = handle; })
      .catch(() => {});
    return () => {
      window.clearInterval(timer);
      listener?.remove?.();
    };
  }, [android, refresh]);

  const items = buildReadinessItems(readiness, { trackingRequired, confirmed });
  const ready = !android || (readiness != null && items.every((item) => item.ok));

  useEffect(() => {
    // An older app build without the readiness call must not lock check-in.
    onReadyChangeRef.current?.(failed ? true : ready);
  }, [ready, failed]);

  if (!android || failed || !readiness) return null;

  const fix = async (item) => {
    setNotice("");
    try {
      if (item.fix === "permission") {
        const result = await Geolocation.requestPermissions({ permissions: ["location"] }).catch(() => null);
        if (result?.location !== "granted") await WfhBackgroundSettings.openAppSettings();
      } else if (item.fix === "location") {
        await WfhBackgroundSettings.openLocationSettings();
      } else if (item.fix === "battery") {
        const result = await WfhBackgroundSettings.requestBatteryOptimizationExemption();
        if (result?.promptOpened === false) await WfhBackgroundSettings.openAppSettings();
      } else if (item.fix === "notifications") {
        const result = await LocalNotifications.requestPermissions().catch(() => null);
        if (result?.display !== "granted") await WfhBackgroundSettings.openAppSettings();
      } else if (item.fix === "oem") {
        const result = await WfhBackgroundSettings.openOemSetting({ target: item.target })
          .catch(() => WfhBackgroundSettings.openManufacturerBackgroundSettings().then(() => ({ screen: "app" })));
        if (result?.screen !== "oem") {
          setNotice(`This phone opened a general settings page. Find the setting there: ${item.hint}`);
        }
      } else {
        await WfhBackgroundSettings.openAppSettings();
      }
    } catch { /* the employee can still open Settings by hand */ }
    window.setTimeout(() => void refresh(), 800);
  };

  const confirm = (item, checked) => {
    setConfirmed((current) => ({ ...current, [item.storageKey]: checked }));
    try {
      if (checked) localStorage.setItem(item.storageKey, "yes");
      else localStorage.removeItem(item.storageKey);
    } catch { /* kept for this visit only */ }
  };

  const missing = items.filter((item) => !item.ok).length;
  const brand = OEM_GROUP_NAMES[readiness.oemGroup] || "";
  return (
    <section className={`wfh-alert ${ready ? "is-ok" : "is-warn"} wfh-phone-readiness`} aria-label="Phone settings for WFH check-in" style={{ display: "block" }}>
      <div className="fw-semibold mb-1">
        <i className={`bi ${ready ? "bi-check-circle-fill" : "bi-phone"} me-1`} aria-hidden="true" />
        {ready ? trackingRequired ? "This phone is ready for WFH tracking" : "This phone is ready for WFH check-in" : `Phone settings: ${missing} of ${items.length} need attention`}
      </div>
      {!ready && (
        <div className="small mb-2">
          Check In stays off until every item is ticked.{trackingRequired && " This keeps GPS working with the screen off, during calls and while you use other apps."}
          {trackingRequired && brand && ` ${brand} phones also need the steps marked with a tick box: tap the button, change the setting, come back and tick it.`}
        </div>
      )}
      {notice && <div className="small text-muted mb-2" role="status">{notice}</div>}
      <ul className="list-unstyled mb-0 small">
        {items.map((item) => (
          <li key={item.key} className="d-flex align-items-start gap-2 py-1">
            <i className={`bi ${item.ok ? "bi-check-circle-fill text-success" : "bi-x-circle-fill text-danger"} mt-1`} aria-label={item.ok ? "Done" : "Not done"} />
            <div className="flex-grow-1">
              <div>{item.label}</div>
              {(!item.ok || item.manual) && item.hint && <div className="text-muted">{item.hint}</div>}
              {item.manual && (
                <label className="form-check mt-1 mb-0">
                  <input type="checkbox" className="form-check-input" checked={Boolean(confirmed[item.storageKey])} onChange={(event) => confirm(item, event.target.checked)} />
                  <span className="form-check-label">Done on this phone</span>
                </label>
              )}
            </div>
            {item.fix && (!item.ok || item.manual) && (
              <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => fix(item)}>
                {item.manual ? "Open settings" : "Fix"}
              </button>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

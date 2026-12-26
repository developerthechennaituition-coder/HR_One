import { loadOrganizationTimezone } from "./services/organizationTime.js";
// Browser entry point: load shared styles and mount the root React component.
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { Capacitor, CapacitorHttp } from "@capacitor/core";
import { Geolocation } from "@capacitor/geolocation";
import "bootstrap/dist/css/bootstrap.min.css";
import "bootstrap-icons/font/bootstrap-icons.css";
import "./index.css";
import "./styles-09.css"; // design-system layer (UI only), must stay last
import App from "./App.jsx";
import { HRONE_API_BASE } from "./config/api.js";
import { formDataRequest, nativeResponseBody } from "./services/nativeHttp.js";

if (import.meta.env.PROD && "serviceWorker" in navigator) {
  navigator.serviceWorker.register("/service-worker.js")
    .catch((error) => console.error("Unable to register the HRMS service worker.", error));
}

if (Capacitor.isNativePlatform() && !window.__hrmsNativeFetchInstalled) {
  window.__hrmsNativeFetchInstalled = true;
  const browserFetch = window.fetch.bind(window);
  window.fetch = async (input, init = {}) => {
    const requestUrl = typeof input === "string" ? input : input.url;
    const url = new URL(requestUrl, window.location.href);
    if (!url.pathname.startsWith("/api/") || !HRONE_API_BASE) {
      return browserFetch(input, init);
    }

    const sourceHeaders = new Headers(input instanceof Request ? input.headers : undefined);
    new Headers(init.headers || {}).forEach((value, key) => sourceHeaders.set(key, value));
    const method = String(init.method || (input instanceof Request ? input.method : "GET")).toUpperCase();
    const originalBody = init.body ?? (input instanceof Request ? await input.clone().text() : undefined);
    const platform = Capacitor.getPlatform();
    const isUpload = originalBody instanceof FormData;
    let data = originalBody;
    let dataType;
    if (isUpload) {
      const upload = await formDataRequest(originalBody, platform);
      ({ data, dataType } = upload);
      sourceHeaders.set("Content-Type", upload.contentType);
    } else if (typeof originalBody === "string" && sourceHeaders.get("Content-Type")?.includes("application/json")) {
      try {
        data = JSON.parse(originalBody);
      } catch {
        data = originalBody;
      }
    }
    const response = await CapacitorHttp.request({
      url: `${HRONE_API_BASE}${url.pathname}${url.search}`,
      method,
      headers: Object.fromEntries(sourceHeaders.entries()),
      ...(data === undefined ? {} : { data }),
      ...(dataType ? { dataType } : {}),
      // Without this, native code decodes PDFs and other files as text and corrupts them.
      responseType: "blob",
      connectTimeout: 20000,
      readTimeout: isUpload ? 120000 : 30000,
    });
    return new Response(nativeResponseBody(response, platform), {
      status: response.status,
      headers: response.headers,
    });
  };
}

if (Capacitor.isNativePlatform() && !window.__hrmsNativeGeolocationInstalled) {
  window.__hrmsNativeGeolocationInstalled = true;
  const watchers = new Map();
  let nextWatchId = 1;
  const toBrowserPosition = (position) => ({
    coords: {
      latitude: position.latitude,
      longitude: position.longitude,
      accuracy: position.accuracy,
      altitude: position.altitude ?? null,
      altitudeAccuracy: position.altitudeAccuracy ?? null,
      heading: position.bearing ?? null,
      speed: position.speed ?? null,
    },
    timestamp: position.timestamp || Date.now(),
  });
  const toBrowserError = (error) => ({
    code: /denied|permission|authoriz/i.test(error?.message || "") ? 1 : 2,
    message: error?.message || "Native location is unavailable.",
  });
  Object.defineProperty(navigator, "geolocation", {
    configurable: true,
    value: {
      getCurrentPosition(success, failure, options = {}) {
        Geolocation.getCurrentPosition({
          enableHighAccuracy: options.enableHighAccuracy !== false,
          timeout: options.timeout,
          maximumAge: options.maximumAge,
        }).then((position) => success(toBrowserPosition(position)))
          .catch((error) => failure?.(toBrowserError(error)));
      },
      watchPosition(success, failure, options = {}) {
        const id = nextWatchId++;
        const watcher = { pluginId: null, cleared: false };
        watchers.set(id, watcher);
        Geolocation.watchPosition({
          enableHighAccuracy: options.enableHighAccuracy !== false,
          timeout: options.timeout,
          maximumAge: options.maximumAge,
        }, (position, error) => {
          if (watcher.cleared) return;
          if (error) failure?.(toBrowserError(error));
          else if (position) success(toBrowserPosition(position));
        }).then((pluginId) => {
          watcher.pluginId = pluginId;
          if (watcher.cleared) Geolocation.clearWatch({ id: pluginId });
        }).catch((error) => failure?.(toBrowserError(error)));
        return id;
      },
      clearWatch(id) {
        const watcher = watchers.get(id);
        if (!watcher) return;
        watcher.cleared = true;
        watchers.delete(id);
        if (watcher.pluginId) Geolocation.clearWatch({ id: watcher.pluginId });
      },
    },
  });
}

// Keep mounted data views synchronized after successful API mutations. All
// existing fetch-based services continue to use the same native fetch API.
if (typeof window !== "undefined" && !window.__hrmsFetchRefreshInstalled) {
  window.__hrmsFetchRefreshInstalled = true;
  const nativeFetch = window.fetch.bind(window);
  // POSTs that change nothing another view displays: background GPS pings,
  // device telemetry, download links and read-only verification steps.
  // Broadcasting them made every open page refetch on each GPS ping.
  const SILENT_MUTATIONS = [
    /\/api\/v1\/tracking\//,
    /\/api\/attendance\/wfh\/tracking\/(update|device-event)\b/,
    /\/api\/attendance\/wfh\/face\/challenge\b/,
    /\/api\/attendance\/wfh\/location\/verify\b/,
    /\/api\/mobile\/releases\/[^/]+\/download-link\b/,
  ];
  window.fetch = async (...args) => {
    const request = args[0];
    const options = args[1] || {};
    const method = String(options.method || request?.method || "GET").toUpperCase();
    const response = await nativeFetch(...args);
    const url = typeof request === "string" ? request : request?.url || String(request || "");
    if (method !== "GET" && response.ok && !SILENT_MUTATIONS.some((pattern) => pattern.test(url))) {
      window.dispatchEvent(new CustomEvent("hrms-data-mutated", { detail: { method, source: "local" } }));
      try { localStorage.setItem("hrms-data-mutated-at", String(Date.now())); } catch { /* storage may be disabled */ }
    }
    return response;
  };
  window.addEventListener("storage", (event) => {
    if (event.key === "hrms-data-mutated-at") window.dispatchEvent(new CustomEvent("hrms-data-mutated"));
  });
}

loadOrganizationTimezone().finally(() => {
  createRoot(document.getElementById("root")).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
});

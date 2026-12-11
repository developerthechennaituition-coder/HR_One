import { loadOrganizationTimezone } from "./services/organizationTime.js";
// Browser entry point: load shared styles and mount the root React component.
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "bootstrap/dist/css/bootstrap.min.css";
import "bootstrap-icons/font/bootstrap-icons.css";
import "./index.css";
import "./styles-09.css"; // design-system layer (UI only), must stay last
import App from "./App.jsx";

// Keep mounted data views synchronized after successful API mutations. All
// existing fetch-based services continue to use the same native fetch API.
if (typeof window !== "undefined" && !window.__hrmsFetchRefreshInstalled) {
  window.__hrmsFetchRefreshInstalled = true;
  const nativeFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const request = args[0];
    const options = args[1] || {};
    const method = String(options.method || request?.method || "GET").toUpperCase();
    const response = await nativeFetch(...args);
    if (method !== "GET" && response.ok) {
      window.dispatchEvent(new CustomEvent("hrms-data-mutated", { detail: { method } }));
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

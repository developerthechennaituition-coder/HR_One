import { useEffect, useRef } from "react";

// Fired by the fetch wrapper in main.jsx after a successful change made in
// this browser. Older pages listen to it and do a full reload, which is right
// after the user's own change but not in the middle of their editing.
export const DATA_MUTATED_EVENT = "hrms-data-mutated";
// Fired by the notification poller when the server reports something new for
// this user (made by someone else). Kept separate so only views that refresh
// silently through this hook react to it.
export const SERVER_DATA_CHANGED_EVENT = "hrms-server-data-changed";

/**
 * Re-run `refresh` when HRMS data changes, without a page reload.
 *
 * - Refreshes after local changes and after server-side changes detected by
 *   the notification snapshot poll (approvals, requests, notifications).
 * - Bursts of events are coalesced into one request; a refresh never overlaps
 *   another one.
 * - Nothing is fetched while the tab is hidden; one refresh runs when the
 *   user returns, and when the connection comes back.
 * - `intervalMs` adds polling for data with no change signal (for example
 *   biometric punches); it also pauses while the tab is hidden.
 *
 * Pass a refresh function that updates data silently (no full-page spinner,
 * no form reset). The latest function is always used, so it does not need to
 * be memoized.
 */
export default function useLiveRefresh(refresh, { enabled = true, intervalMs = 0, debounceMs = 400 } = {}) {
  const refreshRef = useRef(refresh);
  useEffect(() => {
    refreshRef.current = refresh;
  });

  useEffect(() => {
    if (!enabled) return undefined;
    let timer = null;
    let interval = null;
    let inFlight = false;
    let pending = false;
    let disposed = false;

    const run = async () => {
      timer = null;
      if (disposed) return;
      if (document.visibilityState === "hidden" || inFlight) {
        pending = true;
        return;
      }
      inFlight = true;
      pending = false;
      try {
        await refreshRef.current?.();
      } catch {
        // The page keeps showing its last good data; its own load reports errors.
      } finally {
        inFlight = false;
        if (pending && !disposed) schedule();
      }
    };
    const schedule = () => {
      if (timer === null && !disposed) timer = window.setTimeout(run, debounceMs);
    };
    const onVisibility = () => {
      if (document.visibilityState === "visible" && (pending || intervalMs > 0)) schedule();
    };

    window.addEventListener(DATA_MUTATED_EVENT, schedule);
    window.addEventListener(SERVER_DATA_CHANGED_EVENT, schedule);
    window.addEventListener("online", schedule);
    document.addEventListener("visibilitychange", onVisibility);
    if (intervalMs > 0) {
      interval = window.setInterval(() => {
        if (document.visibilityState === "visible") schedule();
      }, intervalMs);
    }
    return () => {
      disposed = true;
      if (timer !== null) window.clearTimeout(timer);
      if (interval !== null) window.clearInterval(interval);
      window.removeEventListener(DATA_MUTATED_EVENT, schedule);
      window.removeEventListener(SERVER_DATA_CHANGED_EVENT, schedule);
      window.removeEventListener("online", schedule);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [enabled, intervalMs, debounceMs]);
}

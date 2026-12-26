import { HRONE_API_BASE } from "./config/api.js";
import { flushAndClearNativeGpsQueue } from "./services/nativeGpsQueue.js";
const LOGOUT_API_URL = HRONE_API_BASE + "/api/auth/logout";

export async function logout(onLogout) {
  // Before the login is ended, so queued GPS readings can still upload; then
  // nothing of this account is left on a phone the next employee may use.
  try {
    await flushAndClearNativeGpsQueue();
  } catch (error) {
    console.warn("Unable to clear the phone's GPS queue:", error);
  }
  try {
    const session = JSON.parse(
      sessionStorage.getItem("hrms_session") || "null",
    );

    if (session?.token) {
      await fetch(LOGOUT_API_URL, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${session.token}`,
        },
      });
    }
  } catch (error) {
    console.warn("Unable to notify the server about logout:", error);
  } finally {
    sessionStorage.removeItem("hrms_session");
    window.history.replaceState({}, "", "/login");
    onLogout?.();
  }
}

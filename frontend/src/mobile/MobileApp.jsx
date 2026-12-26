import { KeychainAccess, SecureStorage } from "@aparajita/capacitor-secure-storage";
import { useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { WfhGpsProvider } from "../contexts/WfhGpsContext.jsx";
import MainLayout from "../components/MainLayout.jsx";
import Login from "../pages/Login.jsx";
import NativeFileHost from "./NativeFileHost.jsx";

const SESSION_KEY = "hrms_session";

function mirrorSessionForExistingHrmsPages(session) {
  // MainLayout and its existing pages use sessionStorage for navigation state
  // and the authenticated API helpers. SecureStorage remains the source of
  // truth for native session persistence; this is only the in-WebView mirror.
  if (session?.token) {
    sessionStorage.setItem(SESSION_KEY, JSON.stringify(session));
  } else {
    sessionStorage.removeItem(SESSION_KEY);
  }
}

export default function MobileApp() {
  const [session, setSession] = useState(null);
  const [loadingSession, setLoadingSession] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const handleAuthenticationExpired = async () => {
      try {
        await SecureStorage.remove(SESSION_KEY);
      } catch {
        // Continue to the signed-out screen even if secure storage cleanup fails.
      }
      mirrorSessionForExistingHrmsPages(null);
      setSession(null);
      setError("Your session has expired. Please sign in again.");
    };
    window.addEventListener("hrms-authentication-expired", handleAuthenticationExpired);
    return () => window.removeEventListener("hrms-authentication-expired", handleAuthenticationExpired);
  }, []);

  useEffect(() => {
    let active = true;
    const restoreSession = async () => {
      try {
        await SecureStorage.setKeyPrefix("hrone_");
        const saved = await SecureStorage.get(SESSION_KEY);
        if (active && saved && typeof saved === "object" && saved.token) {
          mirrorSessionForExistingHrmsPages(saved);
          setSession(saved);
        } else if (active) {
          mirrorSessionForExistingHrmsPages(null);
        }
      } catch (storageError) {
        if (active) {
          mirrorSessionForExistingHrmsPages(null);
          setError(storageError?.message || "Secure sign-in storage is unavailable on this device.");
        }
      } finally {
        if (active) setLoadingSession(false);
      }
    };
    restoreSession();
    return () => { active = false; };
  }, []);

  const signIn = async (result) => {
    try {
      await SecureStorage.set(
        SESSION_KEY,
        result,
        true,
        false,
        KeychainAccess.afterFirstUnlockThisDeviceOnly,
      );
      mirrorSessionForExistingHrmsPages(result);
      setSession(result);
      setError("");
    } catch (storageError) {
      setError(storageError?.message || "Secure sign-in storage is unavailable on this device.");
    }
  };

  const signOut = async () => {
    setBusy(true);
    setError("");
    try {
      if (session?.token) {
        await fetch(`${HRONE_API_BASE}/api/auth/logout`, {
          method: "POST",
          headers: { Authorization: `Bearer ${session.token}` },
        });
      }
    } catch {
      setError("Logout could not reach the server. Any saved WFH GPS readings will synchronize when connectivity returns.");
    } finally {
      try {
        await SecureStorage.remove(SESSION_KEY);
      } finally {
        mirrorSessionForExistingHrmsPages(null);
        sessionStorage.removeItem("hrms_selected_employee_user_id");
        setSession(null);
        setBusy(false);
      }
    }
  };

  if (loadingSession) {
    return <div className="container py-5 text-center" role="status">Loading secure session…</div>;
  }

  if (!session) {
    return <Login onLogin={signIn} />;
  }

  return (
    <WfhGpsProvider session={session}>
      <MainLayout session={session} onLogout={signOut} />
      <NativeFileHost />
    </WfhGpsProvider>
  );
}

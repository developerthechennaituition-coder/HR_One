// Opening and saving files inside the HRMS mobile app.
//
// The app's WebView ignores <a download>, new tabs and PDF iframes. Screens
// check isNativeApp() and call these instead; NativeFileHost (mounted by
// MobileApp) shows the viewer and the "saved" message.
import { savePdfBlob, sharePdfBlob } from "./pdfFiles.js";

export const NATIVE_FILE_OPEN_EVENT = "hrms-native-file-open";
export const NATIVE_FILE_MESSAGE_EVENT = "hrms-native-file-message";

const EXTENSIONS = {
  "application/pdf": ".pdf",
  "image/png": ".png",
  "image/jpeg": ".jpg",
  "image/webp": ".webp",
  "text/csv": ".csv",
  "application/msword": ".doc",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
};

const mimeOf = (blob) => String(blob?.type || "").split(";", 1)[0].trim().toLowerCase();

/** Phones pick the app for a file by its extension, so make sure there is one. */
export function withExtension(name, blob) {
  const text = String(name || "document");
  return /\.[a-z0-9]{2,5}$/i.test(text) ? text : `${text}${EXTENSIONS[mimeOf(blob)] || ""}`;
}

/** File name sent by the server (plain or UTF-8 form), or the fallback. */
export function responseFileName(response, fallback) {
  const disposition = response.headers.get("Content-Disposition") || "";
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
  if (encoded) {
    try { return decodeURIComponent(encoded.trim()); } catch { /* use the plain name */ }
  }
  return /filename="?([^";]+)"?/i.exec(disposition)?.[1] || fallback;
}

/** View a PDF or image in the app; other types open the phone's share sheet. */
export async function openFileInApp(blob, name) {
  if (!blob?.size) throw new Error("The file is empty. Please try again.");
  const fileName = withExtension(name, blob);
  const mime = mimeOf(blob);
  if (mime === "application/pdf" || mime.startsWith("image/")) {
    window.dispatchEvent(new CustomEvent(NATIVE_FILE_OPEN_EVENT, { detail: { blob, fileName } }));
  } else {
    await sharePdfBlob(blob, fileName, fileName);
  }
}

/** Save a file on the phone and tell the user where it went. */
export async function saveFileInApp(blob, name) {
  const message = await savePdfBlob(blob, withExtension(name, blob));
  window.dispatchEvent(new CustomEvent(NATIVE_FILE_MESSAGE_EVENT, { detail: message }));
}

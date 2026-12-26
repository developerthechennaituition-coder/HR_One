// Save or share a PDF on the web and inside the HRMS mobile app.
//
// A browser saves a blob through <a download>. The Android/iOS app runs in a
// WebView that ignores <a download> and cannot display PDFs itself, so the app
// writes the file with the Filesystem plugin and offers it through the system
// share sheet (Open with a PDF app, Save to Files/Drive, etc.).
import { Capacitor } from "@capacitor/core";

export const isNativeApp = () => Capacitor.isNativePlatform();

// Mobile browsers cannot render a PDF inside an iframe, so phones/tablets draw
// the PDF pages with PDF.js; desktop keeps the browser's built-in PDF viewer.
// The mobile app's WebView has no PDF viewer at all, whatever the screen size.
export const prefersNativePdf = () =>
  typeof window !== "undefined" && !Capacitor.isNativePlatform() &&
  Boolean(window.matchMedia?.("(min-width: 992px) and (pointer: fine)").matches);

const safeFileName = (name) =>
  String(name || "document.pdf").replace(/[\\/:*?"<>|]+/g, "_").replace(/\s+/g, "_").replace(/^\.+/, "") || "document.pdf";

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error || new Error("Unable to read the PDF."));
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.readAsDataURL(blob);
  });
}

async function writeNativeFile(blob, fileName, directory) {
  const { Filesystem } = await import("@capacitor/filesystem");
  const data = await blobToBase64(blob);
  const path = directory === "DOCUMENTS" ? `HRMS/${fileName}` : fileName;
  const result = await Filesystem.writeFile({ path, data, directory, recursive: true });
  return result.uri;
}

/**
 * Opens the system share sheet for the PDF (mobile app only). The user can
 * open it in a PDF reader or save it anywhere.
 */
export async function sharePdfBlob(blob, fileName, title = "HRMS PDF") {
  const name = safeFileName(fileName);
  const uri = await writeNativeFile(blob, name, "CACHE");
  const { Share } = await import("@capacitor/share");
  try {
    await Share.share({ title, files: [uri], dialogTitle: title });
  } catch (error) {
    // Closing the share sheet is not an error.
    if (!/cancel/i.test(String(error?.message || error))) throw error;
  }
}

/**
 * Downloads the PDF. Returns a short message describing where it went.
 * Web: the browser's normal download. App: Documents/HRMS on the phone, or
 * the share sheet if the phone does not allow writing there.
 */
export async function savePdfBlob(blob, fileName) {
  const name = safeFileName(fileName);
  if (!blob?.size) throw new Error("The file is empty. Please try again.");

  if (!isNativeApp()) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    link.rel = "noopener";
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
    return `${name} downloaded.`;
  }

  // On iOS the app's Documents folder is hidden from the Files app, so let the
  // user pick where to save it.
  if (Capacitor.getPlatform() === "ios") {
    await sharePdfBlob(blob, name, name);
    return `${name} is ready. Choose where to save or open it.`;
  }
  try {
    await writeNativeFile(blob, name, "DOCUMENTS");
    return `${name} saved to Documents/HRMS on this phone.`;
  } catch {
    await sharePdfBlob(blob, name, name);
    return `${name} is ready. Choose where to save or open it.`;
  }
}

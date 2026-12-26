// Converts between browser fetch bodies and what CapacitorHttp can carry.
//
// The bridge between the WebView and native code only passes JSON, so files
// must cross it as base64 in both directions. Used by the native fetch
// replacement in main.jsx; the web version never loads through here.

function bytesToBase64(bytes) {
  let binary = "";
  const chunkSize = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

function base64ToBytes(base64) {
  return Uint8Array.from(atob(base64), (character) => character.charCodeAt(0));
}

// Same escaping browsers use for names inside a multipart header.
const escapeMultipartName = (name) =>
  String(name).replace(/\r/g, "%0D").replace(/\n/g, "%0A").replace(/"/g, "%22");

// Android writes multipart headers one byte per character, which garbles names
// such as "சான்றிதழ்.pdf". Passing one character per UTF-8 byte makes it write
// the correct bytes. iOS encodes UTF-8 itself.
function multipartName(name, platform) {
  const escaped = escapeMultipartName(name);
  if (platform !== "android") return escaped;
  return Array.from(new TextEncoder().encode(escaped), (byte) => String.fromCharCode(byte)).join("");
}

/** FormData -> the CapacitorHttp options that send it as multipart/form-data. */
export async function formDataRequest(formData, platform) {
  const data = [];
  for (const [key, value] of formData.entries()) {
    const name = multipartName(key, platform);
    if (typeof value === "string") {
      data.push({ key: name, value, type: "string" });
    } else {
      data.push({
        key: name,
        value: bytesToBase64(new Uint8Array(await value.arrayBuffer())),
        type: "base64File",
        contentType: value.type || "application/octet-stream",
        fileName: multipartName(value.name || "blob", platform),
      });
    }
  }
  const boundary = `----hrms${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
  return { data, dataType: "formData", contentType: `multipart/form-data; boundary=${boundary}` };
}

/** Body for `new Response()` from a request made with responseType "blob". */
export function nativeResponseBody(response, platform) {
  if ([204, 205, 304].includes(response.status)) return null;
  if (typeof response.data !== "string") return JSON.stringify(response.data ?? {});
  const contentType = Object.entries(response.headers || {})
    .find(([name]) => name.toLowerCase() === "content-type")?.[1] || "";
  // JSON is never base64-encoded, and Android returns every error body as text.
  if (/json/i.test(contentType) || (platform === "android" && response.status >= 400)) return response.data;
  return base64ToBytes(response.data);
}

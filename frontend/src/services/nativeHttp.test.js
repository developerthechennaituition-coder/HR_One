// Run with: node --test src/services/nativeHttp.test.js
import assert from "node:assert/strict";
import { test } from "node:test";
import { formDataRequest, nativeResponseBody } from "./nativeHttp.js";

const allBytes = Uint8Array.from({ length: 100_000 }, (_, index) => (index * 31) % 256);

// Mirrors Capacitor's Android writeFormDataRequestBody: headers one byte per
// character, string values as UTF-8, files decoded from base64.
function androidWire({ data, contentType }) {
  const boundary = contentType.split("boundary=")[1];
  const parts = [];
  const header = (text) => parts.push(Buffer.from(text, "latin1"));
  for (const entry of data) {
    header(`--${boundary}\r\n`);
    if (entry.type === "string") {
      header(`Content-Disposition: form-data; name="${entry.key}"\r\n\r\n`);
      parts.push(Buffer.from(entry.value, "utf8"));
    } else {
      header(`Content-Disposition: form-data; name="${entry.key}"; filename="${entry.fileName}"\r\n`);
      header(`Content-Type: ${entry.contentType}\r\nContent-Transfer-Encoding: binary\r\n\r\n`);
      parts.push(Buffer.from(entry.value, "base64"));
    }
    header("\r\n");
  }
  header(`--${boundary}--\r\n`);
  return Buffer.concat(parts);
}

test("an upload arrives with its file, name and fields intact", async () => {
  const form = new FormData();
  form.append("file", new File([allBytes], "சான்றிதழ்.pdf", { type: "application/pdf" }));
  form.append("remark", "வணக்கம்");
  const upload = await formDataRequest(form, "android");
  assert.equal(upload.dataType, "formData");
  // The bridge carries JSON only.
  const received = await new Response(androidWire(JSON.parse(JSON.stringify(upload))), {
    headers: { "Content-Type": upload.contentType },
  }).formData();
  const file = received.get("file");
  assert.equal(file.name, "சான்றிதழ்.pdf");
  assert.equal(file.type, "application/pdf");
  assert.deepEqual(new Uint8Array(await file.arrayBuffer()), allBytes);
  assert.equal(received.get("remark"), "வணக்கம்");
});

test("quotes in a file name cannot break the header, and a missing type gets a default", async () => {
  const form = new FormData();
  form.append("file", new File(["x"], 'a"b.pdf'));
  const { data } = await formDataRequest(form, "ios");
  assert.equal(data[0].fileName, "a%22b.pdf");
  assert.equal(data[0].contentType, "application/octet-stream");
});

test("a PDF download keeps every byte, including Android's wrapped base64", async () => {
  const wrapped = Buffer.from(allBytes).toString("base64").replace(/.{76}/g, "$&\n");
  const headers = { "content-type": "application/pdf" };
  const body = nativeResponseBody({ status: 200, headers, data: wrapped }, "android");
  const blob = await new Response(body, { headers }).blob();
  assert.equal(blob.type, "application/pdf");
  assert.deepEqual(new Uint8Array(await blob.arrayBuffer()), allBytes);
});

test("JSON, error and empty responses still work", async () => {
  const json = { "Content-Type": "application/json" };
  const text = { "Content-Type": "text/plain" };
  assert.equal(nativeResponseBody({ status: 200, headers: json, data: { ok: true } }, "android"), '{"ok":true}');
  assert.equal(nativeResponseBody({ status: 422, headers: json, data: { detail: "No" } }, "ios"), '{"detail":"No"}');
  assert.equal(nativeResponseBody({ status: 500, headers: text, data: "Internal Server Error" }, "android"), "Internal Server Error");
  const iosError = nativeResponseBody({ status: 500, headers: text, data: btoa("Oops") }, "ios");
  assert.equal(await new Response(iosError).text(), "Oops");
  assert.equal(nativeResponseBody({ status: 204, headers: {}, data: "" }, "android"), null);
});

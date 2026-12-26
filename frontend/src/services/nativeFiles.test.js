// Run with: node --test src/services/nativeFiles.test.js
import assert from "node:assert/strict";
import { test } from "node:test";
import { NATIVE_FILE_OPEN_EVENT, openFileInApp, responseFileName, withExtension } from "./nativeFiles.js";

const response = (disposition) => new Response("", { headers: disposition ? { "Content-Disposition": disposition } : {} });

test("server file names are read in both forms", () => {
  assert.equal(responseFileName(response("inline; filename*=UTF-8''%E0%AE%9A%20cv.pdf"), "resume"), "ச cv.pdf");
  assert.equal(responseFileName(response('inline; filename="OFF-1-DRAFT.pdf"'), "x"), "OFF-1-DRAFT.pdf");
  assert.equal(responseFileName(response("inline; filename*=UTF-8''%ZZ"), "resume"), "resume");
  assert.equal(responseFileName(response(), "resume"), "resume");
});

test("a missing extension comes from the file type", () => {
  assert.equal(withExtension("resume", new Blob(["x"], { type: "application/pdf" })), "resume.pdf");
  assert.equal(withExtension("cv.docx", new Blob(["x"])), "cv.docx");
  assert.equal(withExtension("report", new Blob(["x"], { type: "text/csv; charset=utf-8" })), "report.csv");
});

test("PDFs and images go to the in-app viewer; empty files are refused", async () => {
  globalThis.window = new EventTarget();
  const opened = [];
  window.addEventListener(NATIVE_FILE_OPEN_EVENT, (event) => opened.push(event.detail.fileName));
  await openFileInApp(new Blob(["x"], { type: "application/pdf" }), "resume");
  await openFileInApp(new Blob(["x"], { type: "image/png" }), "aadhaar.png");
  assert.deepEqual(opened, ["resume.pdf", "aadhaar.png"]);
  await assert.rejects(openFileInApp(new Blob([]), "a.pdf"), /empty/);
});

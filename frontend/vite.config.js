import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import fs from "node:fs";
import path from "node:path";

const certDirectory = path.resolve(import.meta.dirname, "../certs");
const keyPath = path.join(certDirectory, "localhost-key.pem");
const certPath = path.join(certDirectory, "localhost.pem");
const hasLocalCertificate = fs.existsSync(keyPath) && fs.existsSync(certPath);

// FastAPI backend (plain HTTP). The browser only talks to the Vite origin; the
// proxy forwards /api to the backend, so HTTPS pages never call the backend
// directly. Override with VITE_BACKEND_PROXY_TARGET if the backend runs elsewhere.
const backendTarget = process.env.VITE_BACKEND_PROXY_TARGET || "http://127.0.0.1:8000";
const apiProxy = {
  "/api": {
    target: backendTarget,
    changeOrigin: true,
  },
};

function emitPrecacheManifest() {
  return {
    name: "hr-one-precache-manifest",
    generateBundle(_options, bundle) {
      const assets = Object.keys(bundle).map((fileName) => `/${fileName}`);
      this.emitFile({
        type: "asset",
        fileName: "precache-manifest.json",
        source: JSON.stringify([
          "/",
          "/manifest.webmanifest",
          "/favicon.svg",
          "/icons/hr-one-192.png",
          "/icons/hr-one-512.png",
          ...assets,
        ]),
      });
    },
  };
}

// The on-device face guide (WFH verification) loads MediaPipe's WebAssembly
// runtime from /mediapipe/wasm. Serve it from node_modules in development and
// copy it into the build output, so the app never depends on a CDN (the
// Android app also loads it from its own bundle). Copied after bundling, so it
// is not in the service-worker precache: it downloads only when needed.
const mediapipeWasmDirectory = path.resolve(import.meta.dirname, "node_modules/@mediapipe/tasks-vision/wasm");
const MEDIAPIPE_WASM_FILES = [
  "vision_wasm_internal.js",
  "vision_wasm_internal.wasm",
  "vision_wasm_nosimd_internal.js",
  "vision_wasm_nosimd_internal.wasm",
];

function serveMediapipeWasm() {
  let outDir = "dist";
  return {
    name: "hr-one-mediapipe-wasm",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    configureServer(server) {
      server.middlewares.use("/mediapipe/wasm", (request, response, next) => {
        const name = decodeURIComponent((request.url || "").split("?")[0].replace(/^\/+/, ""));
        if (!MEDIAPIPE_WASM_FILES.includes(name)) return next();
        response.setHeader("Content-Type", name.endsWith(".wasm") ? "application/wasm" : "text/javascript");
        fs.createReadStream(path.join(mediapipeWasmDirectory, name)).pipe(response);
      });
    },
    closeBundle() {
      const target = path.join(outDir, "mediapipe", "wasm");
      fs.mkdirSync(target, { recursive: true });
      for (const name of MEDIAPIPE_WASM_FILES) {
        fs.copyFileSync(path.join(mediapipeWasmDirectory, name), path.join(target, name));
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), emitPrecacheManifest(), serveMediapipeWasm()],
  preview: {
    host: "0.0.0.0",
    port: 5173,
    strictPort: true,
    proxy: apiProxy,
  },
  server: {
    host: "0.0.0.0",
    port: 5173,
    strictPort: true,
    ...(hasLocalCertificate
      ? {
          https: {
            key: fs.readFileSync(keyPath),
            cert: fs.readFileSync(certPath),
          },
        }
      : {}),
    proxy: apiProxy,
  },
});

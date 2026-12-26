const CACHE_NAME = "hr-one-shell-v3";
const APP_SHELL = [
  "/",
  "/manifest.webmanifest",
  "/favicon.svg",
  "/icons/hr-one-192.png",
  "/icons/hr-one-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    fetch("/precache-manifest.json", { cache: "no-store" })
      .then((response) => {
        if (!response.ok) throw new Error("Unable to load the HRMS offline asset manifest.");
        return response.json();
      })
      .then((assets) => caches.open(CACHE_NAME).then((cache) => cache.addAll([...new Set([...APP_SHELL, ...assets])])))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys
        .filter((key) => key.startsWith("hr-one-shell-") && key !== CACHE_NAME)
        .map((key) => caches.delete(key))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/api/")) {
    return;
  }

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response.ok) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => {
              cache.put("/", copy);
              cache.put(request, copy.clone());
            });
          }
          return response;
        })
        .catch(async () => {
          const cache = await caches.open(CACHE_NAME);
          const requestKey = (await cache.keys()).find((key) => key.url === request.url);
          if (requestKey) {
            const cached = await cache.match(requestKey);
            if (cached) return cached;
          }
          const rootKey = (await cache.keys()).find((key) => new URL(key.url).pathname === "/");
          if (rootKey) {
            const cached = await cache.match(rootKey);
            if (cached) return cached;
          }
          return new Response("HRMS is unavailable offline.", {
            status: 503,
            headers: { "Content-Type": "text/plain" },
          });
        }),
    );
    return;
  }

  if (url.pathname.startsWith("/assets/")
    || url.pathname.startsWith("/icons/")
    || APP_SHELL.includes(url.pathname)) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        const key = (await cache.keys()).find((candidate) => candidate.url === request.url);
        if (key) {
          const cached = await cache.match(key);
          if (cached) return cached;
        }
        return fetch(request).then((response) => {
          if (response.ok) {
            const copy = response.clone();
            cache.put(request, copy);
          }
          return response;
        });
      }),
    );
  }
});

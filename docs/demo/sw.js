// Answers requests from the copies the page loader cached for this build, so Pyodide's own fetches reuse them.
const RUNTIME = ["https://cdn.jsdelivr.net", "https://files.pythonhosted.org"];
const NAME = "shazzzbot-preview-" + new URL(self.location.href).searchParams.get("v");

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET") return;
  e.respondWith((async () => {
    const hit = await (await caches.open(NAME)).match(e.request.url);
    if (hit) return hit;
    // Cross-origin runtime files are hash-checked into this cache first; a miss here is unverified.
    if (RUNTIME.includes(new URL(e.request.url).origin) && e.request.cache !== "no-store") {
      return new Response("not in the verified preview cache", { status: 503 });
    }
    return fetch(e.request);
  })());
});

const CACHE_NAME = "webpymoney-pwa-v1";
const STATIC_ASSETS = [
  "/manifest.webmanifest",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/icon-maskable-512.png",
  "/static/icons/apple-touch-icon.png"
];

const OFFLINE_HTML = `<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>WebPyMoney — Hors connexion</title>
  <style>
    body {
      margin: 0; font-family: system-ui, -apple-system, sans-serif;
      background: #121417; color: #f8f9fa; min-height: 100vh;
      display: flex; align-items: center; justify-content: center; padding: 1.5rem;
    }
    .card {
      max-width: 420px; width: 100%; background: #1c2026;
      border: 1px solid #2d333b; border-radius: 16px; padding: 2rem; text-align: center;
    }
    h1 { font-size: 1.25rem; margin: 0 0 0.75rem; }
    p { color: #adb5bd; font-size: 0.95rem; line-height: 1.5; margin: 0 0 1.25rem; }
    button {
      background: #0d6efd; color: #fff; border: 0; border-radius: 8px;
      padding: 0.65rem 1.25rem; font-size: 0.95rem; font-weight: 600; cursor: pointer;
    }
  </style>
</head>
<body>
  <div class="card">
    <h1>WebPyMoney est hors connexion</h1>
    <p>Impossible de joindre votre serveur WebPyMoney pour le moment. Vérifiez votre connexion réseau puis réessayez.</p>
    <button onclick="window.location.reload()">Réessayer</button>
  </div>
</body>
</html>`;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Serve cached static PWA assets first, refreshing in background
  if (url.pathname.startsWith("/static/") || url.pathname === "/manifest.webmanifest") {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.status === 200) {
            const copy = resp.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, copy));
          }
          return resp;
        });
      })
    );
    return;
  }

  // Never serve stale financial HTML or PDF/API responses; fall back to offline notice on navigate failure
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req).catch(() => new Response(OFFLINE_HTML, {
        status: 503,
        headers: { "Content-Type": "text/html; charset=utf-8" }
      }))
    );
  }
});

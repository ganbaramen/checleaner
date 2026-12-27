/* Service worker for the hosted Checleaner PWA.
   Two jobs: keep the app usable offline once installed, and receive an image
   shared to it from the Android share sheet (Web Share Target). Bump VERSION
   to force clients onto a new app shell. */
const VERSION = "checleaner-v7";
// Pinned exactly: the app hard-codes the same version, and an unpinned runtime
// could change decode behaviour under a cached model without anything here
// noticing. Only these two files are ever fetched -- verified by watching the
// requests, because ORT picks its wasm by feature detection and precaching the
// wrong name would leave the app quietly online-only.
const ORT = "https://cdn.jsdelivr.net/npm/onnxruntime-web@1.17.3/dist/";
const FACE = [ORT + "ort.min.js", ORT + "ort-wasm-simd.wasm"];
const SHELL = ["./", "./index.html", "./manifest.webmanifest",
               "./icon-192.png", "./icon-512.png", "./apple-touch-icon.png",
               "./face_detection_yunet_2023mar.onnx",
               // Focusmerge is a second page of the same app: same scope, same
               // manifest, reached from a shortcut. It shares the icons and needs
               // no runtime -- everything it does is in the file.
               "./focusmerge.html",
               // Glaremerge runs the desktop tool itself, so its Python comes along
               "./glaremerge.html", "./piexif-1.1.3-py2.py3-none-any.whl",
               "./opencv_python-4.11.0.86-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
               "./py/checleaner.py", "./py/tools/focusmerge.py", "./py/tools/glaremerge.py"];
// What glaremerge.html runs that Python on, 9 MB of it. Kept from its first use, not
// fetched for everyone who installs the app, and in a cache of its own so that a new
// VERSION doesn't download it again. The page names the same version.
const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/";
const PYTHON = "pyodide-v314.0.8";

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then(async (c) => {
    await c.addAll(SHELL);
    // The face runtime is ~10.6 MB and comes from another origin. Fetched with
    // mode "cors" so the response is a real one that can be revalidated, not an
    // opaque blob; and *not* awaited into the install's success, so a CDN
    // hiccup can't stop the app installing -- it just means reorientation waits
    // for the next online launch. Same "graceful absence" contract
    // content_rotation() has always had.
    c.addAll(FACE.map(u => new Request(u, { mode: "cors" }))).catch(() => {});
  }).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => ![VERSION, PYTHON, "shared"].includes(k)).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const req = e.request, url = new URL(req.url);

  // Share sheet: Android POSTs the picked image here. Stash it and bounce to
  // the app with ?shared, which the page picks up on load.
  if (req.method === "POST" && url.pathname.endsWith("/share")) {
    e.respondWith((async () => {
      try {
        const file = (await req.formData()).get("image");
        if (file) {
          const cache = await caches.open("shared");
          await cache.put("shared-image", new Response(file, {
            headers: { "content-type": file.type || "image/jpeg",
                       "x-filename": encodeURIComponent(file.name || "shared.jpg") } }));
        }
      } catch (_) { /* fall through to the app either way */ }
      return Response.redirect("./?shared=1", 303);
    })());
    return;
  }

  if (req.method !== "GET") return;
  // The pinned runtime is cross-origin, so it has to be served from the cache
  // explicitly -- the same-origin guard below would hand it to the network and
  // the app would silently stop working offline.
  const kept = req.url.startsWith(ORT) ? VERSION : req.url.startsWith(PYODIDE) ? PYTHON : null;
  if (kept) {
    e.respondWith(caches.match(req).then(r => r || fetch(req).then(resp => {
      const copy = resp.clone();
      if (resp.ok) caches.open(kept).then(c => c.put(req, copy)).catch(() => {});
      return resp;
    })));
    return;
  }
  if (url.origin !== self.location.origin) return;

  /* Navigations network-first (an online visit picks up a new deploy), cache
     offline -- keyed by *which* page, which matters now that several live under this
     worker. Keying every navigation to "./" meant an online visit to focusmerge
     overwrote the cached Checleaner shell with it, and an offline visit to
     focusmerge served Checleaner. Both silently: the app opens, it is simply the
     wrong one. */
  if (req.mode === "navigate") {
    const page = ["./focusmerge.html", "./glaremerge.html"]
      .find(p => url.pathname.endsWith(p.slice(1))) || "./";
    e.respondWith(fetch(req)
      .then(r => { const c = r.clone(); caches.open(VERSION).then(k => k.put(page, c)).catch(() => {}); return r; })
      .catch(() => caches.match(page, { ignoreSearch: true })
        .then(r => r || (page === "./" ? caches.match("./index.html") : undefined))));
    return;
  }

  // The Python is as much a part of its page as the script in it: network-first too, or
  // a deploy would leave a new page running the old tool.
  if (url.pathname.endsWith(".py")) {
    e.respondWith(fetch(req)
      .then(r => { const c = r.clone(); if (r.ok) caches.open(VERSION).then(k => k.put(req, c)).catch(() => {}); return r; })
      .catch(() => caches.match(req)));
    return;
  }

  // Everything else cache-first.
  e.respondWith(caches.match(req).then(r => r || fetch(req).then(resp => {
    const copy = resp.clone();
    caches.open(VERSION).then(c => c.put(req, copy)).catch(() => {});
    return resp;
  })));
});

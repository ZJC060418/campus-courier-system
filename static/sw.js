/* 校园快递代取 · PWA Service Worker
 * 只缓存静态资源（CSS/图标），绝不缓存页面和数据，避免在共享设备上泄露登录态。
 */
const CACHE = "campus-express-v1";
const ASSETS = [
  "/static/style.css",
  "/static/manifest.json",
  "/static/icon-192.png",
  "/static/icon-512.png",
];

self.addEventListener("install", (e) => {
  e.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET") return;
  const url = new URL(e.request.url);
  if (url.origin !== location.origin) return;

  // 页面/接口：网络优先，不缓存（保证数据实时、不残留登录态）
  if (e.request.mode === "navigate" || !url.pathname.startsWith("/static/")) {
    e.respondWith(fetch(e.request));
    return;
  }

  // 静态资源：缓存优先，失败再走网络并回填缓存
  e.respondWith(
    caches.match(e.request).then(
      (hit) =>
        hit ||
        fetch(e.request).then((res) => {
          const clone = res.clone();
          caches.open(CACHE).then((c) => c.put(e.request, clone));
          return res;
        })
    )
  );
});

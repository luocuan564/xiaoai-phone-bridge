/* nekomomo phone PWA service worker — 可安装 + 壳缓存（单项失败不阻断安装） */
const CACHE = 'nekomomo-phone-v6';
const PRECACHE = [
  '/',
  '/index.html',
  '/manifest.webmanifest',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/icon-maskable-192.png',
  '/static/icons/icon-maskable-512.png',
  '/static/icons/icon-180.png',
  '/static/nekomomo/avatar.jpg',
  '/static/nekomomo/frame.png',
  '/static/nekomomo/mic.png',
  '/static/nekomomo/hangup.png',
  '/static/nekomomo/speaker.png',
  '/static/nekomomo/contacts.png',
  '/static/nekomomo/bfly.png',
  // bg.png 较大，安装时单独尝试，失败不阻断
];

const OPTIONAL = [
  '/static/nekomomo/bg.png',
];

async function precacheAll(cache) {
  for (const url of PRECACHE) {
    try {
      await cache.add(url);
    } catch (e) {
      console.warn('[SW] precache failed', url, e);
    }
  }
  for (const url of OPTIONAL) {
    try {
      await cache.add(url);
    } catch (e) {
      console.warn('[SW] optional precache failed', url, e);
    }
  }
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE).then(precacheAll).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  // 不缓存 API / WebSocket
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/ws')) return;
  // 证书/文件下载交给浏览器原生处理，避免被导航缓存劫持导致不弹下载
  if (/\.(crt|pem|cer|der|zip|apk)$/i.test(url.pathname)) return;

  // 导航：网络优先
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req)
        .then((res) => {
          // 只有真正的首页才缓存到 '/',防止把 ca.crt 等响应写坏应用壳
          if (url.pathname === '/' || url.pathname === '/index.html') {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put('/', copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match('/') || caches.match('/index.html'))
    );
    return;
  }

  // 静态资源：缓存优先
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.match(req).then((hit) => {
        if (hit) return hit;
        return fetch(req).then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {});
          }
          return res;
        });
      })
    );
    return;
  }

  // manifest / sw.js：网络优先，配置改动即时生效，不依赖升 SW 版本清缓存
  if (url.pathname === '/manifest.webmanifest' || url.pathname === '/sw.js') {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE).then((c) => c.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(() => caches.match(req))
    );
  }
});

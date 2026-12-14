/* OpenHusbandry service worker
 *
 * Scope: the whole site. Kept deliberately minimal — the app is a
 * server-rendered, session-cookie-driven tool, so we do NOT cache
 * authenticated pages aggressively. We precache the app shell, and at
 * runtime only cache successful same-origin GETs so the app still opens
 * (with stale data) when the network drops.
 *
 * The CACHE name below carries __APP_VERSION__ and __ASSET_V__ placeholders
 * that the /sw.js route substitutes at serve time. __ASSET_V__ is derived
 * from the compiled stylesheet's mtime, so any CSS rebuild rotates the cache
 * name and the activate handler evicts the previous one automatically —
 * stale precached assets can never outlive a deploy.
 */
'use strict';

const CACHE = 'openhusbandry-__APP_VERSION__-__ASSET_V__';
const SHELL = [
  '/',
  '/static/css/app.css',
  '/static/img/logo.svg',
  '/static/img/icon-192.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
      )
      .then(() => self.clients.claim())
  );
});

// Web Push: payload is JSON {title, body, url, icon} from app/webpush.py.
self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (err) {
    data = { body: event.data ? event.data.text() : 'New alert' };
  }
  const title = data.title || 'OpenHusbandry';
  const options = {
    body: data.body || '',
    icon: data.icon || '/static/img/icon-192.png',
    badge: '/static/img/icon-192.png',
    tag: data.tag || 'openhusbandry-alert',
    data: { url: data.url || '/' },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    clients
      .matchAll({ type: 'window', includeUncontrolled: true })
      .then((clientList) => {
        for (const client of clientList) {
          if ('focus' in client) return client.focus();
        }
        if (clients.openWindow) return clients.openWindow(url);
      })
  );
});

// Safe pass-through: network first, cache only as an offline fallback.
self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return; // never touch cross-origin

  event.respondWith(
    fetch(request)
      .then((response) => {
        // Keep a copy of shell + static assets for offline use.
        if (response.ok && (request.mode === 'navigate' || url.pathname.startsWith('/static/'))) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(request, copy));
        }
        return response;
      })
      .catch(() =>
        caches.match(request).then(
          (cached) => cached || (request.mode === 'navigate' ? caches.match('/') : Response.error())
        )
      )
  );
});
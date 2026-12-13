// Family map service worker (docs/CONTRACTS.md §18.13): shows pushes (messages and pings) and opens the map when one
// is tapped. It caches nothing. Push data is {title, body, tag, url}; url is always a path on this site.
"use strict";
self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = {}; }
  const s = (v, n, f) => (typeof v === "string" && v ? v.slice(0, n) : f);
  const url = typeof d.url === "string" && d.url.startsWith("/") && !d.url.startsWith("//") ? d.url : "/";
  e.waitUntil(self.registration.showNotification(s(d.title, 80, "Family map"), {
    body: s(d.body, 300, ""), tag: s(d.tag, 64, "family-map"), renotify: true,
    icon: "apple-touch-icon.png", badge: "icon.svg", data: { url } }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || "/", self.location.origin).href;
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const c of all) {
      if (new URL(c.url).origin === self.location.origin) { await c.focus(); if ("navigate" in c) return c.navigate(url); return; }
    }
    return self.clients.openWindow(url);
  })());
});

// Family map web view (docs/CONTRACTS.md §18.10). Plain JavaScript, no libraries, no outside requests except the
// OpenStreetMap tiles. Reads the Recorder's API through the proxy: GET /api/0/last and /api/0/locations only.
// Saved places and alert settings (§18.12): GET places.json; POST places/save, places/delete, places/settings.
// Everything from the API is treated as untrusted text: it is only ever set with textContent or attributes.
// On the member site (§18.13, config.json says member) the same page signs in with the member's own map password,
// shows only their family (the server filters), places read only, and adds messages, pings and notifications.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const TILE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
  const POLL = 15000, STALE = 60 * 60, KEEP_DAYS = 30;
  const COLORS = ["#e8452c", "#3b4fd8", "#2a9d8f", "#d1495b", "#7b2cbf", "#b35c00", "#0f8b8d", "#c05299"];
  // The signed-in member on the member site (§18.13); ME.on stays false on the admin map.
  const ME = { on: false, user: null, name: "", family: null, push: null };
  const state = { people: [], sel: null, z: 13, lat: 0, lon: 0, fitted: false, track: null, idx: 0, ok: false, last: 0, edit: null };
  // Saved places and alert settings from the accounts service (§18.12); mph until it says otherwise.
  const cfg = { units: "mph", speed: 0, battery: 15, places: [] };
  const ICONS = { pin: "📍", home: "🏠", work: "💼", school: "🏫", shop: "🛒", gym: "🏋️", heart: "❤️", star: "⭐" };
  const MI = 1.609344;
  const fmtSpeed = (kmh) => (cfg.units === "kmh" ? Math.round(kmh) + " km/h" : Math.round(kmh / MI) + " mph");
  const fmtDist = (k) => (cfg.units === "kmh" ? k.toFixed(1) + " km" : (k / MI).toFixed(1) + " mi");
  const fmtLen = (m) => (cfg.units === "kmh" ? Math.round(m) + " m" : (m < 30 ? Math.round(m * 3.28084) : Math.round(m * 3.28084 / 10) * 10) + " ft");

  // ---------- web mercator ----------
  const px = (lat, lon, z) => {
    const s = 256 * 2 ** z, r = Math.PI / 180, y = Math.log(Math.tan(Math.PI / 4 + (lat * r) / 2));
    return { x: ((lon + 180) / 360) * s, y: (0.5 - y / (2 * Math.PI)) * s };
  };
  const ll = (x, y, z) => {
    const s = 256 * 2 ** z, lon = (x / s) * 360 - 180, n = Math.PI - (2 * Math.PI * y) / s;
    return { lat: (180 / Math.PI) * Math.atan(Math.sinh(n)), lon };
  };

  // ---------- map ----------
  const map = $("map");
  const tiles = document.createElement("div"); tiles.className = "tiles";
  const svgNS = "http://www.w3.org/2000/svg";
  const trk = document.createElementNS(svgNS, "svg"); trk.setAttribute("class", "trk"); trk.setAttribute("aria-hidden", "true");
  const ov = document.createElement("div"); ov.className = "ov";
  const zl = document.createElement("div"); zl.className = "zones";
  map.append(tiles, zl, trk, ov);
  const tileCache = new Map();

  function view() {
    const w = map.clientWidth, h = map.clientHeight, c = px(state.lat, state.lon, state.z);
    return { w, h, ox: c.x - w / 2, oy: c.y - h / 2 };
  }
  function render() {
    const v = view(), z = state.z, n = 2 ** z;
    const x0 = Math.floor(v.ox / 256), y0 = Math.floor(v.oy / 256), x1 = Math.floor((v.ox + v.w) / 256), y1 = Math.floor((v.oy + v.h) / 256);
    const want = new Set();
    for (let x = x0; x <= x1; x++) for (let y = y0; y <= y1; y++) {
      if (y < 0 || y >= n) continue;
      const wx = ((x % n) + n) % n, key = `${z}/${wx}/${y}`;
      want.add(key + "@" + x);
      let el = tileCache.get(key + "@" + x);
      if (!el) {
        el = document.createElement("img"); el.alt = ""; el.decoding = "async"; el.referrerPolicy = "no-referrer";
        el.onerror = () => { const d = document.createElement("div"); d.className = "miss"; d.style.cssText = el.style.cssText; el.replaceWith(d); tileCache.set(key + "@" + x, d); };
        el.src = TILE.replace("{z}", z).replace("{x}", wx).replace("{y}", y);
        tileCache.set(key + "@" + x, el); tiles.append(el);
      }
      el.style.left = (x * 256 - v.ox) + "px"; el.style.top = (y * 256 - v.oy) + "px";
    }
    for (const [k, el] of tileCache) if (!want.has(k)) { el.remove(); tileCache.delete(k); }
    drawZones(v); drawMarkers(v); drawTrack(v);
  }
  const mppAt = (lat) => 156543.03 * Math.cos((lat * Math.PI) / 180) / 2 ** state.z;
  // Saved places: a soft circle and a label (tap it to edit). While a place is being edited, it follows the crosshair.
  function drawZones(v) {
    zl.replaceChildren();
    for (const pl of cfg.places) {
      if (state.edit && state.edit.id === pl.id) continue;
      const s = toScreen(pl.lat, pl.lon, v), d = (2 * pl.r) / mppAt(pl.lat);
      const c = el("div", "zone"); c.style.left = s.x + "px"; c.style.top = s.y + "px"; c.style.width = c.style.height = d + "px";
      const n = whoAt(pl).length;
      // The label sits under the circle, clear of the pins (above their point) and name tags (just under it).
      const lab = el("button", "zlabel" + (n ? " busy" : "")); lab.style.left = s.x + "px"; lab.style.top = s.y + (d >= 70 ? d / 2 + 6 : 30) + "px";
      // Zoomed out (a small circle), only the icon, so labels don't pile up.
      lab.append(el("span", "zi", ICONS[pl.icon])); if (d >= 70) lab.append(el("span", "", pl.name)); else lab.classList.add("mini");
      if (n) lab.append(el("b", "zn", String(n)));
      // Only the admin map edits places (members can't change places or alert levels, §18.13).
      lab.setAttribute("aria-label", pl.name + (n ? ", " + n + " here now" : "") + (ME.on ? ". Show on the map" : ". Edit this place"));
      lab.onclick = () => { if (ME.on) centerOn(pl.lat, pl.lon, zoomFor(pl.r, pl.lat)); else if (!state.edit) editPlace(pl.id); };
      zl.append(c, lab);
    }
    if (state.edit) {
      const at = editCenter(), s = toScreen(at.lat, at.lon, v), d = (2 * state.edit.r) / mppAt(at.lat);
      const c = el("div", "zone editing"); c.style.left = s.x + "px"; c.style.top = s.y + "px"; c.style.width = c.style.height = d + "px";
      zl.append(c);
      const x = $("cross"); x.style.left = s.x + "px"; x.style.top = s.y + "px";
    }
  }
  const toScreen = (lat, lon, v) => { const p = px(lat, lon, state.z); return { x: p.x - v.ox, y: p.y - v.oy }; };

  function drawMarkers(v) {
    ov.replaceChildren();
    const now = Date.now() / 1000;
    const list = state.track ? [] : shown();
    for (const p of list) {
      const s = toScreen(p.lat, p.lon, v);
      const b = document.createElement("button");
      const age = now - p.tst;
      b.className = "mk" + (age > STALE ? " stale" : age < 180 ? " fresh" : "") + (state.sel === p.key ? " sel" : "");
      b.style.left = s.x + "px"; b.style.top = s.y + "px"; b.style.setProperty("--c", p.color);
      b.setAttribute("aria-label", `${p.name}, ${ago(p.tst)}`);
      const mpp = 156543.03 * Math.cos((p.lat * Math.PI) / 180) / 2 ** state.z;
      if (p.acc && p.acc / mpp > 30) { const a = document.createElement("span"); a.className = "acc"; const d = 2 * p.acc / mpp; a.style.cssText = `width:${d}px;height:${d}px;background:${p.color}1f;border:1.5px solid ${p.color}66`; b.append(a); }
      const pin = el("span", "pin", p.tid), foot = el("span", "foot");
      const tag = el("span", "tag"); tag.append(el("b", "", p.name));
      const st = status(p); tag.append(el("small", "", st ? st.short : ago(p.tst, true)));
      b.append(pin, foot, tag); b.onclick = () => select(p.key, true);
      ov.append(b);
    }
    if (state.track && state.track.pts.length) {
      const t = state.track, q = t.pts[state.idx], s = toScreen(q.lat, q.lon, v);
      const b = document.createElement("div"); b.className = "mk sel replay"; b.style.left = s.x + "px"; b.style.top = s.y + "px"; b.style.setProperty("--c", t.color);
      b.append(el("span", "pin", t.tid), el("span", "foot")); ov.append(b);
    }
  }
  function drawTrack(v) {
    trk.replaceChildren();
    if (!state.track) return;
    const t = state.track, pts = t.pts.map((q) => toScreen(q.lat, q.lon, v));
    const mk = (tag, a) => { const e = document.createElementNS(svgNS, tag); for (const k in a) e.setAttribute(k, a[k]); trk.append(e); return e; };
    const all = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    mk("polyline", { points: all, fill: "none", stroke: "#0b1433", "stroke-width": 7, "stroke-linecap": "round", "stroke-linejoin": "round", opacity: ".25" });
    mk("polyline", { points: pts.slice(0, state.idx + 1).map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" "), fill: "none", stroke: t.color, "stroke-width": 4, "stroke-linecap": "round", "stroke-linejoin": "round" });
    mk("polyline", { points: pts.slice(state.idx).map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" "), fill: "none", stroke: t.color, "stroke-width": 3, "stroke-dasharray": "2 6", "stroke-linecap": "round", opacity: ".7" });
    if (pts.length) { mk("circle", { cx: pts[0].x, cy: pts[0].y, r: 6, fill: "#fff", stroke: t.color, "stroke-width": 3 }); const e = pts[pts.length - 1]; mk("rect", { x: e.x - 6, y: e.y - 6, width: 12, height: 12, rx: 2, fill: t.color, stroke: "#fff", "stroke-width": 2 }); }
    // Numbered stops, as in the timeline.
    let n = 0;
    for (const sg of t.segs || []) {
      if (sg.kind !== "stop") continue; n++;
      const c = pts[Math.round((sg.a + sg.b) / 2)];
      mk("circle", { cx: c.x, cy: c.y, r: 11, fill: "#fff", stroke: t.color, "stroke-width": 3 });
      const tx = mk("text", { x: c.x, y: c.y + 4, "text-anchor": "middle", "font-size": 12, "font-weight": 800, fill: "#0b1433", stroke: "none" }); tx.textContent = String(n);
    }
  }

  // pan / zoom (mouse, touch, pinch, keyboard)
  const ptrs = new Map(); let pinch = null;
  map.addEventListener("pointerdown", (e) => { if (e.target.closest(".mk,.zlabel")) return; map.setPointerCapture(e.pointerId); ptrs.set(e.pointerId, { x: e.clientX, y: e.clientY }); map.classList.add("drag"); if (ptrs.size === 2) { const [a, b] = [...ptrs.values()]; pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), z: state.z }; } });
  map.addEventListener("pointermove", (e) => {
    const p = ptrs.get(e.pointerId); if (!p) return;
    if (ptrs.size === 2 && pinch) { ptrs.set(e.pointerId, { x: e.clientX, y: e.clientY }); const [a, b] = [...ptrs.values()]; const r = Math.hypot(a.x - b.x, a.y - b.y) / pinch.d; const nz = Math.round(pinch.z + Math.log2(r)); if (nz !== state.z) zoomTo(nz); return; }
    pan(p.x - e.clientX, p.y - e.clientY); ptrs.set(e.pointerId, { x: e.clientX, y: e.clientY });
  });
  const up = (e) => { ptrs.delete(e.pointerId); if (ptrs.size < 2) pinch = null; if (!ptrs.size) map.classList.remove("drag"); };
  map.addEventListener("pointerup", up); map.addEventListener("pointercancel", up);
  map.addEventListener("wheel", (e) => { e.preventDefault(); const r = map.getBoundingClientRect(); zoomAt(state.z + (e.deltaY < 0 ? 1 : -1), e.clientX - r.left, e.clientY - r.top); }, { passive: false });
  map.addEventListener("dblclick", (e) => { const r = map.getBoundingClientRect(); zoomAt(state.z + 1, e.clientX - r.left, e.clientY - r.top); });
  map.addEventListener("keydown", (e) => { const k = { ArrowLeft: [-80, 0], ArrowRight: [80, 0], ArrowUp: [0, -80], ArrowDown: [0, 80] }[e.key]; if (k) { e.preventDefault(); pan(...k); } if (e.key === "+" || e.key === "=") zoomTo(state.z + 1); if (e.key === "-") zoomTo(state.z - 1); });
  function pan(dx, dy) { const c = px(state.lat, state.lon, state.z); const n = ll(c.x + dx, c.y + dy, state.z); state.lat = Math.max(-85, Math.min(85, n.lat)); state.lon = n.lon; render(); }
  function zoomTo(z) { state.z = Math.max(3, Math.min(19, z)); render(); }
  function zoomAt(z, sx, sy) {
    z = Math.max(3, Math.min(19, z)); if (z === state.z) return;
    const v = view(), at = ll(v.ox + sx, v.oy + sy, state.z), p = px(at.lat, at.lon, z), w = map.clientWidth, h = map.clientHeight;
    const c = ll(p.x - sx + w / 2, p.y - sy + h / 2, z); state.z = z; state.lat = c.lat; state.lon = c.lon; render();
  }
  function phone() { return matchMedia("(max-width:820px)").matches; }
  // Sheet heights on a phone, the same sizes as app.css (mini shows only the handle and the tabs).
  function sheetPx(n) { const vh = window.innerHeight; return n === "full" ? vh - 66 : n === "half" ? vh * 0.58 : n === "peek" ? vh * 0.36 : 112; }
  function setSheet(n) {
    if (state.edit && n === "full" && phone()) n = "half";   // the crosshair must stay on the visible map
    $("app").dataset.sheet = n;
    if (state.edit) { render(); setTimeout(render, 320); }  // the crosshair follows the sheet's edge
    $("grab").setAttribute("aria-expanded", String(n === "half" || n === "full"));
    $("grab").setAttribute("aria-label", n === "full" ? "Show less of the list" : "Show more of the list");
  }
  // The part of the map not covered by the floating bar, sheet and replay card.
  function insets() {
    const r = map.getBoundingClientRect(), sc = $("scrub"), sheet = $("app").dataset.sheet;
    // Room for a whole pin: it stands about 80px above its point and its name tag is up to ~140px wide.
    const i = { l: 70, r: 76, t: 150, b: 48 };
    if (phone()) {
      // Use the height the sheet is moving to, not the one it has mid-animation (same sizes as app.css).
      const sh = sheetPx(sheet);
      i.b = sh + 48;
      if (!sc.hidden && sheet !== "full") i.b = sh + 30 + sc.offsetHeight + 30;
    } else {
      i.l = $("panel").getBoundingClientRect().right - r.left + 40;
      if (!sc.hidden) i.b = Math.max(i.b, r.bottom - sc.getBoundingClientRect().top + 30);
    }
    return i;
  }
  function centerOn(lat, lon, z) {
    const i = insets(), w = map.clientWidth, h = map.clientHeight, p = px(lat, lon, z);
    // shift so the point sits in the middle of the uncovered area
    const c = ll(p.x - ((i.l + (w - i.r)) / 2 - w / 2), p.y - ((i.t + (h - i.b)) / 2 - h / 2), z);
    state.z = z; state.lat = c.lat; state.lon = c.lon; render();
  }
  function fit(points) {
    if (!points.length) return;
    const i = insets(), W = Math.max(60, map.clientWidth - i.l - i.r), H = Math.max(60, map.clientHeight - i.t - i.b);
    let z = 17;
    for (; z > 3; z--) {
      const xs = points.map((q) => px(q.lat, q.lon, z));
      const w = Math.max(...xs.map((p) => p.x)) - Math.min(...xs.map((p) => p.x)), h = Math.max(...xs.map((p) => p.y)) - Math.min(...xs.map((p) => p.y));
      if (w < W && h < H) break;
    }
    const xs = points.map((q) => px(q.lat, q.lon, z));
    const c = ll((Math.min(...xs.map((p) => p.x)) + Math.max(...xs.map((p) => p.x))) / 2, (Math.min(...xs.map((p) => p.y)) + Math.max(...xs.map((p) => p.y))) / 2, z);
    centerOn(c.lat, c.lon, z);
  }
  $("zin").onclick = () => zoomTo(state.z + 1); $("zout").onclick = () => zoomTo(state.z - 1);
  $("fit").onclick = () => state.track ? fit(state.track.pts) : fit(shown());
  new ResizeObserver(render).observe(map);

  // ---------- data ----------
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  function ago(tst, short) {
    const s = Math.max(0, Date.now() / 1000 - tst);
    if (short) return s < 60 ? "now" : s < 3600 ? Math.floor(s / 60) + " min" : s < 86400 ? Math.floor(s / 3600) + " h" : Math.floor(s / 86400) + " d";
    if (s < 60) return "just now"; if (s < 3600) return Math.floor(s / 60) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " h ago"; return Math.floor(s / 86400) + " days ago";
  }
  const num = (v) => (typeof v === "number" && isFinite(v) ? v : null);
  const str = (v, n = 40) => (typeof v === "string" ? v.slice(0, n) : "");
  const isColor = (c) => typeof c === "string" && /^#[0-9a-f]{6}$/i.test(c);
  async function getJSON(url) {
    const r = await fetch(url, { credentials: "same-origin", cache: "no-store" });
    if (r.status === 401 && ME.on && ME.user) { ME.user = null; gate("login", "You were signed out. Sign in again."); }
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
  const hm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const dur = (s) => { s = Math.round(s / 60); return s < 60 ? s + " min" : Math.floor(s / 60) + " h" + (s % 60 ? " " + (s % 60) + " min" : ""); };
  const km = (a, b) => { const r = Math.PI / 180, x = (b.lon - a.lon) * r * Math.cos(((a.lat + b.lat) / 2) * r), y = (b.lat - a.lat) * r; return Math.sqrt(x * x + y * y) * 6371; };

  // Families (names, colours, members' chosen names) come from the accounts service when it is on.
  const fams = { list: [], byUser: new Map(), filter: "all" };
  async function loadFamilies() {
    try {
      const j = await getJSON("families.json");
      const list = (Array.isArray(j.families) ? j.families : []).slice(0, 50).map((f) => ({
        id: str(f.id, 20), name: str(f.name, 32) || "Family", color: isColor(f.color) ? f.color : COLORS[0],
        members: (Array.isArray(f.members) ? f.members : []).map((m) => ({ user: str(m.user, 32), name: str(m.name, 24) })).filter((m) => m.user) }));
      fams.list = list; fams.byUser = new Map();
      if (fams.filter !== "all" && !list.some((f) => f.id === fams.filter)) fams.filter = "all";
      for (const f of list) for (const m of f.members) fams.byUser.set(m.user, { fam: f, name: m.name });
    } catch (e) { /* the map works without families */ }
  }

  const famOrder = (p) => (p.fam ? fams.list.indexOf(p.fam) : 999);
  async function poll() {
    try {
      const rows = await getJSON("api/0/last");
      const people = [];
      for (const r of Array.isArray(rows) ? rows : []) {
        const lat = num(r.lat), lon = num(r.lon), tst = num(r.tst), u = str(r.username, 32), d = str(r.device, 32);
        if (lat === null || lon === null || tst === null || !u) continue;
        const regions = Array.isArray(r.inregions) ? r.inregions.filter((x) => typeof x === "string").map((x) => x.slice(0, 40)) : [];
        const info = fams.byUser.get(u), b = num(r.batt);
        const name = (info && info.name) || str(r.name, 40) || cap(u);
        people.push({ key: u + "/" + d, user: u, device: d, name, fam: info ? info.fam : null,
          tid: (str(r.tid, 2) || name.slice(0, 2)).toUpperCase(), lat, lon, tst,
          batt: b !== null && b >= 0 ? b : null, charging: num(r.bs) === 2 || num(r.bs) === 3, acc: num(r.acc), vel: num(r.vel),
          alt: num(r.alt), addr: str(r.addr, 80), regions, color: COLORS[0] });
      }
      people.sort((a, b) => famOrder(a) - famOrder(b) || a.name.localeCompare(b.name));
      // Colours by order among the people present (stable while the family doesn't change), so no two clash.
      [...new Set(people.map((q) => q.user))].sort().forEach((u, i) => people.filter((q) => q.user === u).forEach((q) => { q.color = COLORS[i % COLORS.length]; }));
      state.people = people; state.ok = true; state.last = Date.now();
      if (!state.fitted && people.length) { state.fitted = true; fit(shown()); } else render();
      drawPeople(); fillWho(); if (state.sel) drawDetail(); if (!$("places").hidden && !state.edit) drawPlaces();
    } catch (e) { state.ok = false; }
    liveText();
  }
  const shown = () => state.people.filter((p) => fams.filter === "all" || (p.fam && p.fam.id === fams.filter));
  function liveText() {
    const l = $("live"); l.className = "live " + (state.ok ? "ok" : "bad");
    $("liveText").textContent = state.ok ? "Live, updated " + ago(state.last / 1000) : "Can't reach the server";
  }
  setInterval(liveText, 5000);

  // Who is inside a saved place, and the (smallest) saved place a person is in.
  const inPlace = (p, pl) => km(p, pl) * 1000 <= pl.r;
  const whoAt = (pl) => state.people.filter((p) => inPlace(p, pl));
  const placeOf = (p) => cfg.places.filter((pl) => inPlace(p, pl)).sort((a, b) => a.r - b.r)[0] || null;
  const lowBatt = (p) => p.batt !== null && !p.charging && p.batt <= (cfg.battery || 20);
  function status(p) {
    const moving = p.vel !== null && p.vel > 5, pl = placeOf(p);
    if (pl && !moving) return { cls: "place", text: "At " + pl.name, short: pl.name };
    if (p.regions.length && !moving) return { cls: "place", text: "At " + p.regions[0], short: p.regions[0] };
    if (moving) return { cls: "move", text: (p.vel > 25 ? "Driving, " : "Moving, ") + fmtSpeed(p.vel), short: fmtSpeed(p.vel) };
    return null;
  }
  function battery(p) {
    const bt = el("span", "bat" + (lowBatt(p) ? " low" : "") + (p.charging ? " chg" : ""));
    const i = el("i"); i.style.setProperty("--b", Math.max(0, Math.min(100, p.batt))); bt.append(i, Math.round(p.batt) + "%");
    return bt;
  }

  // ---------- people list, grouped by family ----------
  function drawFamilies() {
    const box = $("fams"); box.replaceChildren(); box.hidden = fams.list.length < 1;
    const chips = [{ id: "all", name: "Everyone", color: null }, ...fams.list];
    for (const f of chips) {
      const b = el("button", "fchip"); b.setAttribute("aria-pressed", fams.filter === f.id);
      if (f.color) { const d = el("i"); d.style.background = f.color; b.append(d); }
      b.append(f.name); b.onclick = () => { fams.filter = f.id; if (state.sel && !shown().some((p) => p.key === state.sel)) { state.sel = null; drawDetail(); } drawFamilies(); drawPeople(); const s = shown(); if (s.length) fit(s); else render(); };
      box.append(b);
    }
    famsEdge();
  }
  // Fade the right edge of the family chips only while more chips are hidden off to the right.
  function famsEdge() { const box = $("fams"); box.classList.toggle("more", box.scrollLeft + box.clientWidth < box.scrollWidth - 2); }
  $("fams").addEventListener("scroll", famsEdge, { passive: true });
  new ResizeObserver(famsEdge).observe($("fams"));
  function drawPeople() {
    const ul = $("peopleList"); ul.replaceChildren();
    const list = shown(); $("empty").hidden = list.length > 0;
    let lastFam;
    for (const p of list) {
      const fk = p.fam ? p.fam.id : "";
      if (fams.list.length && fams.filter === "all" && fk !== lastFam) {
        const h = el("li", "fhd"); const d = el("i"); d.style.background = p.fam ? p.fam.color : "var(--line)";
        h.append(d, p.fam ? p.fam.name : "Not in a family"); ul.append(h); lastFam = fk;
      }
      const li = el("li"), b = el("button", "person"); b.setAttribute("aria-pressed", state.sel === p.key);
      const av = el("span", "av", p.tid); av.style.background = p.color; if (p.fam) av.style.setProperty("--ring", p.fam.color);
      if (Date.now() / 1000 - p.tst > STALE) av.classList.add("old");
      const who = el("span", "who"); const sub = el("span");
      const st = status(p);
      if (st) { sub.append(el("span", "chip " + st.cls, st.text), " "); }
      if (lowBatt(p)) sub.append(el("span", "chip low", "Low battery"), " ");
      sub.append((p.addr ? p.addr + ", " : "") + ago(p.tst));
      who.append(el("b", "", p.name), sub);
      const meta = el("span", "meta");
      if (p.batt !== null) meta.append(battery(p));
      if (p.acc !== null) meta.append("±" + fmtLen(p.acc));
      b.append(av, who, meta); b.onclick = () => select(p.key, true);
      li.append(b); ul.append(li);
    }
  }

  // ---------- one person's card ----------
  function select(key, center) {
    state.sel = key;
    const p = state.people.find((q) => q.key === key);
    if (phone() && $("app").dataset.sheet !== "full") setSheet("half");
    drawPeople(); drawDetail(); tab("people");
    if (p && center) centerOn(p.lat, p.lon, Math.max(state.z, 15)); else render();
  }
  function drawDetail() {
    const p = state.people.find((q) => q.key === state.sel), box = $("detail");
    $("peopleView").hidden = !!p; box.hidden = !p; box.replaceChildren();
    if (!p) return;
    const back = el("button", "back", "‹ Everyone"); back.onclick = () => { state.sel = null; drawDetail(); render(); drawPeople(); };
    const hd = el("div", "dhd"); const av = el("span", "av big", p.tid); av.style.background = p.color; if (p.fam) av.style.setProperty("--ring", p.fam.color);
    const t = el("div"); t.append(el("h2", "", p.name));
    if (p.fam) { const f = el("span", "fam"); const d = el("i"); d.style.background = p.fam.color; f.append(d, p.fam.name); t.append(f); }
    hd.append(av, t);
    const st = status(p), line = el("p", "dstat");
    if (st) line.append(el("span", "chip " + st.cls, st.text), " ");
    if (lowBatt(p)) line.append(el("span", "chip low", "Low battery"), " ");
    line.append(st ? "" : (Date.now() / 1000 - p.tst > STALE ? "Not updated for a while" : "Still"));
    const grid = el("dl", "dgrid");
    const add = (k, v) => { const d = el("div"); d.append(el("dt", "", k)); const dd = el("dd"); if (v instanceof Node) dd.append(v); else dd.textContent = v; d.append(dd); grid.append(d); };
    add("Updated", hm(p.tst) + " (" + ago(p.tst) + ")");
    if (p.batt !== null) { const w = el("span"); w.append(battery(p)); if (p.charging) w.append(" charging"); add("Battery", w); }
    if (p.acc !== null) add("Accuracy", "±" + fmtLen(p.acc));
    if (p.vel !== null) add("Speed", fmtSpeed(p.vel));
    if (p.alt !== null) add("Altitude", fmtLen(p.alt));
    if (p.addr) add("Address", p.addr);
    const coords = p.lat.toFixed(5) + ", " + p.lon.toFixed(5);
    add("Coordinates", coords); grid.lastChild.classList.add("span2");
    const acts = el("div", "acts");
    const today = el("button", "go", "Today's timeline"); today.onclick = () => { $("hWho").value = p.key; $("hDay").value = localDay(new Date()); showDay(); };
    const copy = el("button", "ghost", "Copy coordinates");
    copy.onclick = async () => { try { await navigator.clipboard.writeText(coords); copy.textContent = "Copied"; } catch (e) { copy.textContent = coords; } setTimeout(() => { copy.textContent = "Copy coordinates"; }, 2000); };
    const osm = el("a", "ghost btn", "Open in OpenStreetMap");
    osm.href = `https://www.openstreetmap.org/?mlat=${p.lat.toFixed(5)}&mlon=${p.lon.toFixed(5)}#map=17/${p.lat.toFixed(5)}/${p.lon.toFixed(5)}`;
    osm.target = "_blank"; osm.rel = "noreferrer noopener";
    const dir = el("a", "ghost btn", "Directions");
    dir.href = `https://maps.apple.com/?daddr=${p.lat.toFixed(5)},${p.lon.toFixed(5)}`; dir.target = "_blank"; dir.rel = "noreferrer noopener";
    if (ME.on) {
      if (p.user !== ME.user) {
        const ping = el("button", "go", "Ping " + p.name); ping.onclick = () => sendPing(p.user, p.name, ping);
        const msg = el("button", "ghost", "Message"); msg.onclick = () => openChat(p.user);
        acts.append(ping, msg);
      }
      today.className = "ghost"; acts.append(today, dir, copy, osm);
    } else {
      const mk = el("button", "ghost", placeOf(p) ? "Edit " + placeOf(p).name : "Save as a place");
      mk.onclick = () => { const pl = placeOf(p); editPlace(pl ? pl.id : null, pl ? null : { lat: p.lat, lon: p.lon }); };
      acts.append(today, dir, mk, copy, osm);
    }
    const td = el("div", "today"); td.id = "today";
    box.append(back, hd, line, td, grid, acts);
    drawToday(p, td);
  }
  // A short summary of the person's day so far, kept for a minute (the card redraws on every poll).
  const todayCache = new Map();
  async function drawToday(p, box) {
    const key = p.key + "|" + localDay(new Date());
    let c = todayCache.get(key);
    if (!c || Date.now() - c.t > 60000) {
      c = { t: Date.now(), segs: null }; todayCache.set(key, c);
      try {
        const from = new Date(); from.setHours(0, 0, 0, 0);
        const q = new URLSearchParams({ user: p.user, device: p.device, from: from.toISOString().slice(0, 19), to: new Date(Date.now() + 60000).toISOString().slice(0, 19), format: "json" });
        const j = await getJSON("api/0/locations?" + q);
        const pts = (Array.isArray(j.data) ? j.data : []).map((r) => ({ lat: num(r.lat), lon: num(r.lon), tst: num(r.tst), vel: num(r.vel), regions: [] }))
          .filter((r) => r.lat !== null && r.lon !== null && r.tst !== null).sort((a, b) => a.tst - b.tst);
        c.segs = pts.length ? segment(pts) : []; c.pts = pts;
        for (const sg of c.segs) if (sg.kind === "stop") { const pl = placeOf(pts[Math.round((sg.a + sg.b) / 2)]); if (pl) sg.place = pl.name; }
      } catch (e) { todayCache.delete(key); return; }   // nothing rather than false zeros
      if (state.sel !== p.key) return;
      box = $("today"); if (!box) return;
    }
    if (!c.segs) return;
    box.replaceChildren();
    const moves = c.segs.filter((x) => x.kind === "move"), stops = c.segs.filter((x) => x.kind === "stop");
    const last = c.segs[c.segs.length - 1];
    if (last && last.kind === "stop" && last.place) box.append(el("p", "since", "At " + last.place + " since " + hm(last.t0)));
    const row = el("div", "stats");
    for (const [v, l] of [[fmtDist(moves.reduce((a, x) => a + x.dist, 0)), "today"], [String(stops.length), stops.length === 1 ? "stop" : "stops"], [fmtSpeed(Math.max(0, ...moves.map((x) => x.top))), "top speed"]]) {
      const x = el("span"); x.append(el("b", "", v), l); row.append(x);
    }
    box.append(row);
  }

  // ---------- history ----------
  function fillWho() {
    const s = $("hWho"), cur = s.value, keys = state.people.map((p) => p.key + "|" + p.name).join();
    if (s.dataset.keys === keys) return; s.dataset.keys = keys;
    s.replaceChildren(...state.people.map((p) => { const o = el("option", "", p.name); o.value = p.key; return o; }));
    if (cur) s.value = cur;
  }
  const localDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  function dayBounds() { const n = new Date(); $("hDay").max = localDay(n); $("hDay").min = localDay(new Date(n.getTime() - (KEEP_DAYS - 1) * 864e5)); }
  $("hDay").value = localDay(new Date()); dayBounds(); $("hDay").onfocus = dayBounds;
  function tab(which) {
    if (which !== "places" && state.edit) closeEditor();
    if (phone() && $("app").dataset.sheet === "mini") setSheet("peek");   // a tab tapped while the list is tucked away opens it
    for (const [b, pane, n] of [["tPeople", "people", "people"], ["tHist", "hist", "hist"], ["tPlaces", "places", "places"], ["tMsg", "msgs", "msgs"]]) {
      $(b).setAttribute("aria-selected", which === n); $(pane).hidden = which !== n;
    }
    if (which === "hist") dayBounds();
    if (which === "places") drawPlaces();
    if (which === "msgs") drawChat();
  }
  $("tPeople").onclick = () => tab("people"); $("tHist").onclick = () => tab("hist"); $("tPlaces").onclick = () => tab("places"); $("tMsg").onclick = () => tab("msgs");
  // Arrows step through the kept days.
  function stepDay(n) {
    dayBounds(); const d = new Date(($("hDay").value || localDay(new Date())) + "T12:00:00"); d.setDate(d.getDate() + n);
    const v = localDay(d); if (v < $("hDay").min || v > $("hDay").max) { $("hMsg").textContent = n < 0 ? "Days older than 30 are deleted." : "That's in the future."; return; }
    $("hDay").value = v; showDay();
  }
  $("hPrev").onclick = () => stepDay(-1); $("hNext").onclick = () => stepDay(1);

  const segment = window.FMSegment.segment;   // segment.js
  async function showDay() {
    const p = state.people.find((q) => q.key === $("hWho").value), d = $("hDay").value;
    if (!p) { $("hMsg").textContent = "Pick a person first."; tab("hist"); return; }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) { $("hMsg").textContent = "Pick a day."; tab("hist"); return; }
    // Local midnight to the next local midnight (23 or 25 hours on clock-change days).
    const from = new Date(d + "T00:00:00"), to = new Date(from); to.setDate(to.getDate() + 1);
    const q = new URLSearchParams({ user: p.user, device: p.device, from: from.toISOString().slice(0, 19), to: to.toISOString().slice(0, 19), format: "json" });
    $("hMsg").textContent = "Loading…"; tab("hist");
    try {
      const j = await getJSON("api/0/locations?" + q);
      const pts = (Array.isArray(j.data) ? j.data : []).map((r) => ({ lat: num(r.lat), lon: num(r.lon), tst: num(r.tst), vel: num(r.vel),
        regions: Array.isArray(r.inregions) ? r.inregions.filter((x) => typeof x === "string").map((x) => x.slice(0, 40)) : [] }))
        .filter((r) => r.lat !== null && r.lon !== null && r.tst !== null).sort((a, b) => a.tst - b.tst);
      if (!pts.length) { $("hMsg").textContent = "No points that day."; return; }
      $("hMsg").textContent = "";
      const segs = segment(pts);
      for (const sg of segs) if (sg.kind === "stop" && !sg.place) { const pl = placeOf(pts[Math.round((sg.a + sg.b) / 2)]); if (pl) sg.place = pl.name; }
      state.track = { pts, segs, color: p.color, tid: p.tid, name: p.name }; state.idx = pts.length - 1;
      $("scrub").hidden = false; $("scrubR").max = pts.length - 1; $("scrubR").value = state.idx;
      $("scrubWho").textContent = p.name + ", " + new Date(d + "T12:00:00").toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
      drawSummary(); if (phone()) setSheet("peek");
      scrubTime(); fit(pts);
    } catch (e) { $("hMsg").textContent = "Couldn't load that day."; }
  }
  $("hShow").onclick = showDay;
  function drawSummary() {
    const t = state.track, moves = t.segs.filter((s) => s.kind === "move"), stops = t.segs.filter((s) => s.kind === "stop");
    const dist = moves.reduce((a, s) => a + s.dist, 0), moving = moves.reduce((a, s) => a + s.t1 - s.t0, 0), top = Math.max(0, ...moves.map((s) => s.top));
    const st = $("stats"); st.replaceChildren();
    for (const [v, l] of [[fmtDist(dist), "travelled"], [dur(moving), "on the move"], [String(stops.length), stops.length === 1 ? "stop" : "stops"], [fmtSpeed(top), "top speed"]]) {
      const s = el("span"); s.append(el("b", "", v), l); st.append(s);
    }
    const ul = $("timeline"); ul.replaceChildren(); $("tlWrap").hidden = false;
    t.segs.forEach((s, n) => {
      const li = el("li", s.kind), b = el("button"); b.dataset.n = n;
      const ic = el("span", "ic", s.kind === "stop" ? String(t.segs.slice(0, n + 1).filter((x) => x.kind === "stop").length) : "");
      const tx = el("span", "tx");
      if (s.kind === "stop") { tx.append(el("b", "", s.place ? "At " + s.place : "Stopped"), el("span", "", hm(s.t0) + " to " + hm(s.t1) + ", " + dur(s.t1 - s.t0))); }
      else { tx.append(el("b", "", (s.top > 25 ? "Drove " : "Moved ") + fmtDist(s.dist)), el("span", "", hm(s.t0) + " to " + hm(s.t1) + ", " + dur(s.t1 - s.t0) + ", top speed " + fmtSpeed(s.top))); }
      b.append(ic, tx); b.onclick = () => { state.idx = s.b; $("scrubR").value = s.b; scrubTime(); if (phone()) setSheet("peek"); fit(t.pts.slice(s.a, s.b + 1)); markSeg(n); };
      li.append(b); ul.append(li);
    });
  }
  function markSeg(n) { for (const b of $("timeline").querySelectorAll("button")) b.setAttribute("aria-current", b.dataset.n === String(n)); }
  function scrubTime() {
    const t = state.track, q = t.pts[state.idx]; $("scrubTime").textContent = hm(q.tst) + (q.vel ? ", " + fmtSpeed(q.vel) : "");
    const n = t.segs.findIndex((s) => state.idx >= s.a && state.idx <= s.b); markSeg(n);
  }
  $("scrubR").oninput = (e) => { stopPlay(); state.idx = +e.target.value; scrubTime(); render(); };
  let timer = null;
  function stopPlay() { if (timer) { clearInterval(timer); timer = null; } $("play").textContent = "▶"; $("play").setAttribute("aria-label", "Play the day"); }
  $("play").onclick = () => {
    if (timer) return stopPlay();
    if (state.idx >= state.track.pts.length - 1) state.idx = 0;
    $("play").textContent = "❚❚"; $("play").setAttribute("aria-label", "Pause");
    const step = Math.max(1, Math.round(state.track.pts.length / 120));
    timer = setInterval(() => { state.idx = Math.min(state.track.pts.length - 1, state.idx + step); $("scrubR").value = state.idx; scrubTime(); render(); if (state.idx >= state.track.pts.length - 1) stopPlay(); }, 60);
  };
  $("closeHist").onclick = () => { stopPlay(); state.track = null; $("scrub").hidden = true; $("tlWrap").hidden = true; tab("people"); fit(shown()); };


  // ---------- saved places and alert settings (§18.12) ----------
  async function post(url, data) {
    const r = await fetch(url, { method: "POST", credentials: "same-origin", cache: "no-store", body: new URLSearchParams(data),
      headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" } });
    let j = null; try { j = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) throw new Error((j && typeof j.error === "string" && j.error.slice(0, 120)) || "Couldn't save. Try again.");
    return j;
  }
  const intIn = (v, lo, hi, d) => (Number.isInteger(v) && v >= lo && v <= hi ? v : d);
  function applyPlaces(j) {
    if (!j || typeof j !== "object") return;
    cfg.units = j.units === "kmh" ? "kmh" : "mph"; cfg.speed = intIn(j.speed, 0, 200, 0); cfg.battery = intIn(j.battery, 0, 50, 15);
    cfg.places = (Array.isArray(j.places) ? j.places : []).slice(0, 50).map((p) => ({ id: str(p.id, 12), name: str(p.name, 32) || "Place",
      lat: num(p.lat), lon: num(p.lon), r: num(p.r), icon: Object.prototype.hasOwnProperty.call(ICONS, p.icon) ? p.icon : "pin" }))
      .filter((p) => /^[a-f0-9]{12}$/.test(p.id) && p.lat !== null && p.lon !== null && p.r >= 50 && p.r <= 2000)
      .sort((a, b) => a.name.localeCompare(b.name));
  }
  async function loadPlaces() { try { applyPlaces(await getJSON("places.json")); } catch (e) { /* the map works without places */ } }
  function refreshAll() { render(); drawPeople(); if (state.sel) drawDetail(); if (!$("places").hidden && !state.edit) drawPlaces(); fillAlerts(); }

  let toastT;
  function toast(msg) {
    let t = $("toast"); if (!t) { t = el("div", "toast"); t.id = "toast"; t.setAttribute("role", "status"); $("app").append(t); }
    t.textContent = msg; t.classList.add("on"); clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove("on"), 3200);
  }
  const names = (list) => (list.length < 3 ? list.join(" and ") : list.slice(0, -1).join(", ") + " and " + list[list.length - 1]);
  function drawPlaces() {
    const ul = $("placeList"); ul.replaceChildren(); $("placesEmpty").hidden = cfg.places.length > 0;
    for (const pl of cfg.places) {
      const here = whoAt(pl), li = el("li"), b = el("button", "place");
      const who = el("span", "who"); who.append(el("b", "", pl.name),
        el("span", here.length ? "here" : "", here.length ? names(here.map((p) => p.name)) + (here.length === 1 ? " is here" : " are here") : "Nobody here right now"));
      const faces = el("span", "faces");
      for (const p of here.slice(0, 3)) { const a = el("span", "av sm", p.tid); a.style.background = p.color; faces.append(a); }
      b.append(el("span", "pi", ICONS[pl.icon]), who, faces);
      b.setAttribute("aria-label", pl.name + ". " + (here.length ? names(here.map((p) => p.name)) + " here. " : "") + (ME.on ? "Show on the map" : "Edit"));
      b.onclick = () => (ME.on ? centerOn(pl.lat, pl.lon, zoomFor(pl.r, pl.lat)) : editPlace(pl.id));
      li.append(b); ul.append(li);
    }
  }
  function fillAlerts() {
    const f = $("alertsForm"); if (f.contains(document.activeElement)) return;
    for (const r of f.querySelectorAll("input[name=units]")) r.checked = r.value === cfg.units;
    $("aSpeed").value = cfg.speed; $("aSpeed").dataset.unit = cfg.units; $("aBatt").value = cfg.battery; $("aSpeedUnit").textContent = cfg.units === "kmh" ? "km/h" : "mph";
  }
  $("alertsForm").addEventListener("change", (e) => {
    if (e.target.name !== "units") return;
    const k = e.target.value === "kmh", v = parseInt($("aSpeed").value, 10);
    $("aSpeedUnit").textContent = k ? "km/h" : "mph";
    // Keep the same real speed: 70 mph becomes 113 km/h, not 70 km/h.
    if (v > 0 && $("aSpeed").dataset.unit !== e.target.value) $("aSpeed").value = Math.min(200, Math.round(k ? v * MI : v / MI));
    $("aSpeed").dataset.unit = e.target.value;
  });
  $("alertsForm").onsubmit = async (e) => {
    e.preventDefault(); const f = $("alertsForm"), u = f.querySelector("input[name=units]:checked");
    $("aMsg").textContent = "Saving…";
    try {
      applyPlaces(await post("places/settings", { units: u ? u.value : cfg.units, speed: $("aSpeed").value || "0", speed_units: $("aSpeed").dataset.unit || cfg.units, battery: $("aBatt").value || "0" }));
      $("aMsg").textContent = ""; document.activeElement.blur(); refreshAll();
      toast(cfg.speed ? "Saved. Speeding alerts above " + cfg.speed + (cfg.units === "kmh" ? " km/h." : " mph.") : "Saved.");
    } catch (err) { $("aMsg").textContent = err.message; }
  };

  // The place editor: the crosshair marks the centre; move the map under it, set the size, name and icon.
  function crossXY() {
    const w = map.clientWidth, h = map.clientHeight;
    if (phone()) { const top = $("panel").getBoundingClientRect().top - map.getBoundingClientRect().top; return { x: w / 2, y: Math.max(90, top / 2 + 20) }; }
    const l = $("panel").getBoundingClientRect().right - map.getBoundingClientRect().left;
    return { x: (l + w - 60) / 2, y: h / 2 + 20 };
  }
  function editCenter() { const v = view(), c = crossXY(); return ll(v.ox + c.x, v.oy + c.y, state.z); }
  function moveTo(lat, lon, z) {
    const p = px(lat, lon, z), c = crossXY(), w = map.clientWidth, h = map.clientHeight, n = ll(p.x - c.x + w / 2, p.y - c.y + h / 2, z);
    state.z = z; state.lat = n.lat; state.lon = n.lon; render();
  }
  function zoomFor(r, lat) {
    const span = Math.min(map.clientWidth, map.clientHeight) / 3;
    return Math.max(12, Math.min(18, Math.floor(Math.log2((156543.03 * Math.cos((lat * Math.PI) / 180) * span) / (2 * r)))));
  }
  (function icons() {
    const fs = $("edIcons");
    for (const [k, e] of Object.entries(ICONS)) {
      const l = el("label", "ico"), i = el("input"); i.type = "radio"; i.name = "icon"; i.value = k; i.setAttribute("aria-label", k);
      i.onchange = () => { if (state.edit) state.edit.icon = k; }; l.append(i, el("span", "", e)); fs.append(l);
    }
  })();
  function editPlace(id, at) {
    if (ME.on) return;  // the member site has no place editor (its writes are refused anyway)
    const pl = id ? cfg.places.find((x) => x.id === id) : null;
    const c = at || (pl ? pl : editCenter()), base = pl || { id: "", name: "", icon: "home", r: 150 };
    state.edit = { id: base.id, name: base.name, icon: base.icon, r: base.r };
    if (state.track) $("closeHist").onclick();
    tab("places"); $("placesView").hidden = true; $("editor").hidden = false; $("cross").hidden = false;
    $("edTitle").textContent = pl ? "Edit " + pl.name : "New place"; $("edName").value = base.name; $("edR").value = base.r;
    for (const r of $("edIcons").querySelectorAll("input")) r.checked = r.value === base.icon;
    $("edDel").hidden = !pl; $("edDel").textContent = "Delete"; delete $("edDel").dataset.armed; $("edMsg").textContent = "";
    edSize();
    const jump = $("edJump"); jump.replaceChildren();
    for (const p of shown().slice(0, 8)) {
      const b = el("button", "jp"); b.type = "button"; const a = el("span", "av sm", p.tid); a.style.background = p.color;
      b.append(a, "Where " + p.name + " is"); b.onclick = () => moveTo(p.lat, p.lon, Math.max(state.z, 16)); jump.append(b);
    }
    const go = () => moveTo(c.lat, c.lon, pl ? zoomFor(pl.r, pl.lat) : Math.max(state.z, 16));
    if (phone() && $("app").dataset.sheet !== "half") { setSheet("half"); setTimeout(go, 320); } else go();
    if (!phone()) $("edName").focus();
  }
  function edSize() { const r = +$("edR").value; $("edRText").textContent = fmtLen(r * 2) + " across"; if (state.edit) { state.edit.r = r; render(); } }
  $("edR").oninput = edSize;
  $("edName").oninput = () => { if (state.edit) state.edit.name = $("edName").value; };
  function closeEditor() {
    state.edit = null; $("editor").hidden = true; $("placesView").hidden = false; $("cross").hidden = true; drawPlaces(); render();
  }
  $("edBack").onclick = closeEditor;
  $("addPlace").onclick = () => editPlace(null);
  $("editor").onsubmit = async (e) => {
    e.preventDefault(); if (!state.edit) return;
    const c = editCenter(), name = $("edName").value.trim();
    if (!name) { $("edMsg").textContent = "Give the place a name."; $("edName").focus(); return; }
    $("edMsg").textContent = "Saving…";
    try {
      applyPlaces(await post("places/save", { id: state.edit.id, name, lat: c.lat.toFixed(6), lon: c.lon.toFixed(6), r: String(state.edit.r), icon: state.edit.icon }));
      closeEditor(); refreshAll(); toast("Saved " + name + ". You'll get an alert when someone arrives or leaves.");
    } catch (err) { $("edMsg").textContent = err.message; }
  };
  $("edDel").onclick = async () => {
    const b = $("edDel");
    if (!b.dataset.armed) { b.dataset.armed = "1"; b.textContent = "Tap again to delete"; setTimeout(() => { delete b.dataset.armed; b.textContent = "Delete"; }, 4000); return; }
    try { const name = state.edit.name; applyPlaces(await post("places/delete", { id: state.edit.id })); closeEditor(); refreshAll(); toast("Deleted " + name + "."); }
    catch (err) { $("edMsg").textContent = err.message; }
  };

  // ---------- map style and the phone sheet ----------
  const STYLES = [["standard", "Map style: standard"], ["muted", "Map style: muted, so people stand out"], ["night", "Map style: night"]];
  function setStyle(name) {
    const i = Math.max(0, STYLES.findIndex((x) => x[0] === name));
    $("app").dataset.style = STYLES[i][0]; $("styleBtn").setAttribute("aria-label", STYLES[i][1]); $("styleBtn").title = STYLES[i][1];
    try { localStorage.setItem("fm-style", STYLES[i][0]); } catch (e) { /* private mode */ }
  }
  let saved = null; try { saved = localStorage.getItem("fm-style"); } catch (e) { /* private mode */ }
  setStyle(saved || (matchMedia("(prefers-color-scheme: dark)").matches ? "night" : "standard"));
  $("styleBtn").onclick = () => setStyle(STYLES[(STYLES.findIndex((x) => x[0] === $("app").dataset.style) + 1) % STYLES.length][0]);
  const SHEET = ["mini", "peek", "half", "full"];
  setSheet("peek");
  // iPhone and iPad Safari only (other browsers have their own install menus): a tip to add the map to the Home
  // Screen, until it's hidden or the page already runs from there.
  (function homeScreenTip() {
    const ua = navigator.userAgent, ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
    const safari = /Safari\//.test(ua) && !/CriOS|FxiOS|EdgiOS|OPiOS/.test(ua);
    let hidden = false; try { hidden = localStorage.getItem("fm-a2hs") === "hide"; } catch (e) { /* storage off: show it */ }
    if (!ios || !safari || navigator.standalone || hidden) return;
    $("a2hs").hidden = false;
    $("a2hsX").onclick = () => { $("a2hs").hidden = true; try { localStorage.setItem("fm-a2hs", "hide"); } catch (e) { /* fine */ } };
  })();
  // While a place is being edited the sheet only goes between half and peek (the crosshair needs the map).
  // Drag the handle or the tabs up and down; on release the sheet settles at the nearest size, or the next one
  // in the direction of a quick flick. A tap on the handle still steps through the sizes.
  let dragged = false;
  (function dragSheet() {
    const sh = $("panel"); let d = null;
    const start = (e) => { if (!phone() || e.button > 0) return; d = { id: e.pointerId, el: e.currentTarget, y: e.clientY, h: sh.getBoundingClientRect().height, py: e.clientY, pt: performance.now(), v: 0, moved: false }; };
    const move = (e) => {
      if (!d || e.pointerId !== d.id) return;
      const dy = e.clientY - d.y;
      if (!d.moved) { if (Math.abs(dy) < 6) return; d.moved = true; d.el.setPointerCapture(e.pointerId); sh.classList.add("dragging"); }
      const sizes = (state.edit ? ["peek", "half"] : SHEET).map(sheetPx);
      d.last = Math.max(Math.min(...sizes) - 20, Math.min(Math.max(...sizes) + 20, d.h - dy));
      $("app").style.setProperty("--h", d.last + "px");
      const now = performance.now(); d.v = (e.clientY - d.py) / Math.max(1, now - d.pt); d.py = e.clientY; d.pt = now;
    };
    const end = (e) => {
      if (!d || e.pointerId !== d.id) return;
      const g = d; d = null;
      if (!g.moved) return;
      dragged = true; setTimeout(() => { dragged = false; }, 80);
      sh.classList.remove("dragging"); $("app").style.removeProperty("--h");
      const aim = g.last - Math.max(-1.5, Math.min(1.5, g.v)) * 220;   // a flick carries further
      const list = state.edit ? ["peek", "half"] : SHEET;
      setSheet(list.reduce((a, b) => Math.abs(sheetPx(b) - aim) < Math.abs(sheetPx(a) - aim) ? b : a));
    };
    for (const el of [$("grab"), sh.querySelector(".tabs")]) {
      el.addEventListener("pointerdown", start); el.addEventListener("pointermove", move);
      el.addEventListener("pointerup", end); el.addEventListener("pointercancel", end);
    }
    sh.addEventListener("click", (e) => { if (dragged) { e.stopPropagation(); e.preventDefault(); } }, true);  // a drag is not a tap
  })();
  $("grab").onclick = () => setSheet(state.edit && phone() ? ($("app").dataset.sheet === "half" ? "peek" : "half") : SHEET[(SHEET.indexOf($("app").dataset.sheet) + 1) % SHEET.length]);

  // ---------- member site: sign in, messages, pings, notifications (§18.13) ----------
  // Read marks per conversation ("*" or a user name): the newest message id seen there.
  const MSG = { list: [], seq: 0, chat: "*", seen: {}, timer: null };
  async function postJSON(url, obj) {
    const r = await fetch(url, { method: "POST", credentials: "same-origin", cache: "no-store", body: JSON.stringify(obj),
      headers: { Accept: "application/json", "Content-Type": "application/json" } });
    let j = null; try { j = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) throw new Error((j && typeof j.error === "string" && j.error.slice(0, 160)) || "That didn't work. Try again.");
    return j;
  }
  function setMe(j) {
    if (!j || typeof j.user !== "string") throw new Error("bad");
    ME.user = str(j.user, 16); ME.name = str(j.name, 24) || cap(ME.user);
    ME.family = j.family && typeof j.family === "object" ? { name: str(j.family.name, 32) || "Family" } : { name: "Family" };
    ME.push = typeof j.push === "string" && /^[A-Za-z0-9_-]{87}$/.test(j.push) ? j.push : null;
    $("meName").textContent = "Signed in as " + ME.name + " (" + ME.user + ")";
    MSG.seen = {};
    try {
      const j = JSON.parse(localStorage.getItem("fm-read-" + ME.user) || "{}");
      if (j && typeof j === "object") for (const [k, v] of Object.entries(j)) if (/^(\*|[a-z][a-z0-9]{2,15})$/.test(k) && Number.isInteger(v) && v > 0) MSG.seen[k] = v;
    } catch (e) { MSG.seen = {}; }
  }
  // #start=<token> (a one-time map link) or #chat=<user> (a tapped notification).
  function hashArg(k) { const m = new RegExp("(?:^#|&)" + k + "=([A-Za-z0-9_*-]{1,64})").exec(location.hash); return m ? m[1] : null; }
  let gateMode = "login", gateToken = null;
  function gate(mode, note) {
    gateMode = mode; const start = mode === "start";
    $("gate").hidden = false; $("gUserRow").hidden = start; $("gPw2Row").hidden = !start;
    $("gateT").textContent = start ? "Pick a password for the map" : "Sign in to the family map";
    $("gateText").textContent = note || (start ? "You'll use it to sign in on any phone or computer. At least 10 characters."
      : "Use the user name you picked when you joined, and your map password.");
    $("gPw").autocomplete = start ? "new-password" : "current-password";
    $("gBtn").textContent = start ? "Save and open the map" : "Sign in"; $("gMsg").textContent = ""; $("gHelp").hidden = start;
    setTimeout(() => (start ? $("gPw") : $("gUser")).focus(), 50);
  }
  $("gateForm").onsubmit = async (e) => {
    e.preventDefault(); const pw = $("gPw").value;
    if (gateMode === "start") {
      if (pw.length < 10) { $("gMsg").textContent = "Use at least 10 characters."; return; }
      if (pw !== $("gPw2").value) { $("gMsg").textContent = "The two passwords don't match."; return; }
    }
    $("gBtn").disabled = true; $("gMsg").textContent = gateMode === "start" ? "Saving…" : "Signing in…";
    try {
      const j = gateMode === "start" ? await postJSON("m/start", { token: gateToken, password: pw })
        : await postJSON("m/login", { user: $("gUser").value.trim().toLowerCase(), password: pw });
      setMe(j); $("gate").hidden = true; $("gPw").value = $("gPw2").value = "";
      if (gateMode === "start") { history.replaceState(null, "", location.pathname); toast("You're in. Your user name is " + ME.user + "."); }
      if (!running) run(); else { poll(); pollMsgs(); }
    } catch (err) { $("gMsg").textContent = err.message; } finally { $("gBtn").disabled = false; }
  };
  // Signing out also stops this device's notifications, so the next person on it doesn't get them.
  $("signOut").onclick = async () => {
    try { if (PUSH.sub) { const ep = PUSH.sub.endpoint; await PUSH.sub.unsubscribe(); await postJSON("m/unpush", { endpoint: ep }); } } catch (e) { /* best effort */ }
    try { await postJSON("m/logout", {}); } catch (e) { /* signed out anyway */ }
    location.replace(location.pathname);
  };

  const mates = () => { const seen = new Map(); for (const p of state.people) if (p.user !== ME.user) seen.set(p.user, p.name);
    const f = fams.list[0]; if (f) for (const m of f.members) if (m.user !== ME.user && !seen.has(m.user)) seen.set(m.user, m.name || cap(m.user));
    return [...seen].map(([user, name]) => ({ user, name })).sort((a, b) => a.name.localeCompare(b.name)); };
  const nameOf = (u) => (u === ME.user ? "You" : (mates().find((m) => m.user === u) || { name: cap(u) }).name);
  const inChat = (m, chat) => (chat === "*" ? m.to === "*" : m.to !== "*" && ((m.from === ME.user && m.to === chat) || (m.from === chat && m.to === ME.user)));
  const chatOf = (m) => (m.to === "*" ? "*" : m.from === ME.user ? m.to : m.from);
  const unreadIn = (chat) => MSG.list.filter((m) => m.id > (MSG.seen[chat] || 0) && m.from !== ME.user && inChat(m, chat)).length;
  async function pollMsgs() {
    if (!ME.user) return;
    try {
      const j = await getJSON("m/messages?after=" + MSG.seq);
      for (const m of Array.isArray(j.messages) ? j.messages : []) {
        const id = num(m.id), t = num(m.t);
        if (id === null || t === null || id <= MSG.seq || (m.kind !== "msg" && m.kind !== "ping")) continue;
        MSG.list.push({ id, t, from: str(m.from, 16), to: str(m.to, 16), kind: m.kind, text: str(m.text, 300) });
      }
      MSG.list = MSG.list.slice(-300); if (MSG.list.length) MSG.seq = MSG.list[MSG.list.length - 1].id;
      if (!$("msgs").hidden) drawChat(); else drawUnread();
    } catch (e) { /* the next poll tries again */ }
  }
  function drawUnread() {
    const n = MSG.list.filter((m) => m.from !== ME.user && m.id > (MSG.seen[chatOf(m)] || 0)).length;
    $("unread").hidden = !n; $("unread").textContent = n > 9 ? "9+" : String(n);
    $("tMsg").setAttribute("aria-label", "Messages" + (n ? ", " + n + " new" : ""));
  }
  function markSeen() {
    const mine = MSG.list.filter((m) => inChat(m, MSG.chat)); if (!mine.length) return;
    const top = mine[mine.length - 1].id;
    if (top > (MSG.seen[MSG.chat] || 0)) {
      MSG.seen[MSG.chat] = top;
      try { localStorage.setItem("fm-read-" + ME.user, JSON.stringify(MSG.seen)); } catch (e) { /* fine */ }
    }
  }
  function openChat(chat) { MSG.chat = chat; tab("msgs"); if (phone() && ["mini", "peek"].includes($("app").dataset.sheet)) setSheet("half"); $("mText").focus({ preventScroll: true }); }
  const day = (t) => new Date(t * 1000).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  function drawChat() {
    markSeen();   // the open conversation is read before its chip and the tab count are drawn
    const box = $("chats"); box.replaceChildren();
    for (const c of [{ user: "*", name: ME.family ? ME.family.name : "Family" }, ...mates()]) {
      const b = el("button", "fchip"); b.type = "button"; b.setAttribute("aria-pressed", MSG.chat === c.user); b.append(c.name);
      const n = unreadIn(c.user); if (n) { b.append(el("span", "badge", String(n))); b.setAttribute("aria-label", c.name + ", " + n + " new"); }
      b.onclick = () => { MSG.chat = c.user; drawChat(); }; box.append(b);
    }
    const ul = $("thread"); ul.replaceChildren(); let lastDay = "";
    const list = MSG.list.filter((m) => inChat(m, MSG.chat));
    $("threadEmpty").hidden = list.length > 0;
    for (const m of list) {
      const d = day(m.t); if (d !== lastDay) { ul.append(el("li", "day", d)); lastDay = d; }
      if (m.kind === "ping") { ul.append(el("li", "sys", (m.from === ME.user ? "You pinged " + (m.to === "*" ? "everyone" : nameOf(m.to)) : nameOf(m.from) + " pinged " + (m.to === "*" ? "everyone" : "you")) + ", " + hm(m.t))); continue; }
      const li = el("li", m.from === ME.user ? "me" : "them");
      if (m.from !== ME.user && MSG.chat === "*") li.append(el("b", "", nameOf(m.from)));
      li.append(el("span", "txt", m.text), el("time", "", hm(m.t))); ul.append(li);
    }
    ul.scrollTop = ul.scrollHeight;
    $("mText").placeholder = MSG.chat === "*" ? "Message " + (ME.family ? ME.family.name : "the family") : "Message " + nameOf(MSG.chat);
    drawUnread(); drawPushBox();
  }
  async function send(kind, text) {
    try { await postJSON("m/send", { to: MSG.chat, kind, text: text || "" }); await pollMsgs(); return true; }
    catch (err) { toast(err.message); return false; }
  }
  $("compose").onsubmit = async (e) => {
    e.preventDefault(); const t = $("mText").value.trim(); if (!t) return;
    $("mSend").disabled = true; if (await send("msg", t)) $("mText").value = ""; $("mSend").disabled = false;
  };
  (function quick() {
    for (const [label, text] of [["📍 Ping", null], ["On my way", "On my way"], ["Running late", "Running late"], ["Home safe", "Home safe"], ["Call me", "Call me when you can"]]) {
      const b = el("button", "qchip", label); b.type = "button";
      b.onclick = async () => { b.disabled = true; if (await send(text ? "msg" : "ping", text) && !text) toast("Pinged " + (MSG.chat === "*" ? "everyone" : nameOf(MSG.chat)) + "."); b.disabled = false; };
      $("quick").append(b);
    }
  })();
  async function sendPing(user, name, btn) {
    btn.disabled = true;
    try { await postJSON("m/send", { to: user, kind: "ping" }); toast("Pinged " + name + ". They'll get a notification."); pollMsgs(); }
    catch (err) { toast(err.message); } finally { btn.disabled = false; }
  }

  // Notifications: a service worker plus a push subscription with the server's key. iPhone needs the map on the
  // Home Screen first (Safari tabs can't get pushes).
  const pushable = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const PUSH = { sub: null, busy: false };
  const b64u = (s) => { const b = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)); return Uint8Array.from(b, (c) => c.charCodeAt(0)); };
  async function pushState() {
    if (!ME.push || !pushable()) return;
    try {
      const reg = await navigator.serviceWorker.register("sw.js");
      PUSH.sub = await reg.pushManager.getSubscription();
      if (PUSH.sub && Notification.permission === "granted") await saveSub(PUSH.sub);   // keeps the server's copy fresh
    } catch (e) { PUSH.sub = null; }
    drawPushBox();
  }
  async function saveSub(sub) { const j = sub.toJSON(); await postJSON("m/push", { endpoint: j.endpoint, p256dh: j.keys.p256dh, auth: j.keys.auth }); }
  function drawPushBox() {
    const box = $("pushBox"); if (!ME.on || !ME.push) { box.hidden = true; return; }
    box.hidden = false; const ios = /iPhone|iPad|iPod/.test(navigator.userAgent);
    if (!pushable()) { $("pushText").textContent = ios ? "To get messages and pings as notifications, add the map to your Home Screen and open it from there." : "This browser can't show notifications."; $("pushBtn").hidden = true; return; }
    $("pushBtn").hidden = false;
    if (Notification.permission === "denied") { $("pushText").textContent = "Notifications are blocked for the map. Turn them on in Settings, then come back."; $("pushBtn").hidden = true; return; }
    $("pushText").textContent = PUSH.sub ? "Notifications are on for this device." : "Get messages and pings even when the map is closed.";
    $("pushBtn").textContent = PUSH.sub ? "Turn off" : "Turn on notifications";
  }
  $("pushBtn").onclick = async () => {
    if (PUSH.busy) return; PUSH.busy = true; $("pushBtn").disabled = true;
    try {
      const reg = await navigator.serviceWorker.register("sw.js");
      if (PUSH.sub) {
        const ep = PUSH.sub.endpoint; await PUSH.sub.unsubscribe(); PUSH.sub = null;
        try { await postJSON("m/unpush", { endpoint: ep }); } catch (e) { /* gone server side next time it's used */ }
        toast("Notifications are off on this device.");
      } else {
        if (await Notification.requestPermission() !== "granted") throw new Error("Notifications weren't allowed.");
        PUSH.sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64u(ME.push) });
        await saveSub(PUSH.sub); toast("Notifications are on. You'll get messages and pings here.");
      }
    } catch (err) { toast(err.message || "Couldn't change notifications."); }
    finally { PUSH.busy = false; $("pushBtn").disabled = false; drawPushBox(); }
  };
  window.addEventListener("hashchange", () => { const c = hashArg("chat"); if (ME.user && c) openChat(c); });

  // ---------- start ----------
  let running = false;
  function run() {
    running = true;
    Promise.all([loadFamilies(), loadPlaces()]).then(() => { drawFamilies(); fillAlerts(); poll(); });
    setInterval(poll, POLL);
    setInterval(() => Promise.all([loadFamilies(), loadPlaces()]).then(() => { drawFamilies(); if (!state.edit) refreshAll(); }), 5 * 60 * 1000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) { poll(); pollMsgs(); } });
    if (ME.on) {
      pollMsgs(); setInterval(pollMsgs, POLL); pushState();
      const c = hashArg("chat"); if (c) openChat(c);
    }
  }
  state.lat = 39.5; state.lon = -98.35; state.z = 4; render();
  (async function boot() {
    let c = null; try { c = await getJSON("config.json"); } catch (e) { /* the admin map works without it */ }
    if (c && Number.isInteger(c.adminPort)) { const a = $("adminLink"); a.href = `https://${location.hostname}:${c.adminPort}/admin/`; a.hidden = false; }
    if (c && c.member === true) {
      ME.on = true; $("app").dataset.member = "1"; $("tMsg").hidden = false;
      const m = document.createElement("link"); m.rel = "manifest"; m.href = "manifest.webmanifest"; document.head.append(m);
      gateToken = hashArg("start");
      if (gateToken) return gate("start");
      try { setMe(await getJSON("m/me")); } catch (e) { return gate("login"); }
    }
    run();
  })();
})();

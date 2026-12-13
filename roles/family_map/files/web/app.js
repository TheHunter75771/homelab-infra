// Family map web view (docs/CONTRACTS.md §18.10). Plain JavaScript, no libraries, no outside requests except the
// OpenStreetMap tiles. Reads the Recorder's API through the proxy: GET /api/0/last and /api/0/locations only.
// Everything from the API is treated as untrusted text: it is only ever set with textContent or attributes.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const TILE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
  const POLL = 15000, STALE = 60 * 60, KEEP_DAYS = 30;
  const COLORS = ["#e8452c", "#3b4fd8", "#2a9d8f", "#d1495b", "#7b2cbf", "#f4a261", "#0f8b8d", "#c05299"];
  const state = { people: [], sel: null, z: 13, lat: 0, lon: 0, fitted: false, track: null, idx: 0, ok: false, last: 0 };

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
  map.append(tiles, trk, ov);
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
    drawMarkers(v); drawTrack(v);
  }
  const toScreen = (lat, lon, v) => { const p = px(lat, lon, state.z); return { x: p.x - v.ox, y: p.y - v.oy }; };

  function drawMarkers(v) {
    ov.replaceChildren();
    const now = Date.now() / 1000;
    const list = state.track ? [] : state.people;
    for (const p of list) {
      const s = toScreen(p.lat, p.lon, v);
      const b = document.createElement("button");
      b.className = "mk" + (now - p.tst > STALE ? " stale" : "") + (state.sel === p.key ? " sel" : "");
      b.style.left = s.x + "px"; b.style.top = s.y + "px";
      b.setAttribute("aria-label", `${p.name}, ${ago(p.tst)}`);
      const mpp = 156543.03 * Math.cos((p.lat * Math.PI) / 180) / 2 ** state.z;
      if (p.acc && p.acc / mpp > 24) { const a = document.createElement("span"); a.className = "acc"; const d = 2 * p.acc / mpp; a.style.cssText = `width:${d}px;height:${d}px;background:${p.color}22;border:1.5px solid ${p.color}88`; b.append(a); }
      const dot = document.createElement("span"); dot.className = "dot"; dot.style.background = p.color; dot.textContent = p.tid;
      const nm = document.createElement("span"); nm.className = "nm"; nm.textContent = p.name;
      b.append(dot, nm); b.onclick = () => select(p.key, true);
      ov.append(b);
    }
    if (state.track && state.track.pts.length) {
      const t = state.track, q = t.pts[state.idx], s = toScreen(q.lat, q.lon, v);
      const b = document.createElement("div"); b.className = "mk sel"; b.style.left = s.x + "px"; b.style.top = s.y + "px";
      const dot = document.createElement("span"); dot.className = "dot"; dot.style.background = t.color; dot.textContent = t.tid;
      b.append(dot); ov.append(b);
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
  }

  // pan / zoom (mouse, touch, pinch, keyboard)
  const ptrs = new Map(); let pinch = null;
  map.addEventListener("pointerdown", (e) => { if (e.target.closest(".mk")) return; map.setPointerCapture(e.pointerId); ptrs.set(e.pointerId, { x: e.clientX, y: e.clientY }); map.classList.add("drag"); if (ptrs.size === 2) { const [a, b] = [...ptrs.values()]; pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), z: state.z }; } });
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
  function fit(points, pad = 70) {
    if (!points.length) return;
    let z = 17;
    for (; z > 3; z--) {
      const xs = points.map((q) => px(q.lat, q.lon, z));
      const w = Math.max(...xs.map((p) => p.x)) - Math.min(...xs.map((p) => p.x)), h = Math.max(...xs.map((p) => p.y)) - Math.min(...xs.map((p) => p.y));
      if (w < map.clientWidth - pad * 2 && h < map.clientHeight - pad * 2) break;
    }
    const xs = points.map((q) => px(q.lat, q.lon, z));
    const c = ll((Math.min(...xs.map((p) => p.x)) + Math.max(...xs.map((p) => p.x))) / 2, (Math.min(...xs.map((p) => p.y)) + Math.max(...xs.map((p) => p.y))) / 2, z);
    state.z = z; state.lat = c.lat; state.lon = c.lon; render();
  }
  $("zin").onclick = () => zoomTo(state.z + 1); $("zout").onclick = () => zoomTo(state.z - 1);
  $("fit").onclick = () => state.track ? fit(state.track.pts) : fit(state.people);
  new ResizeObserver(render).observe(map);

  // ---------- data ----------
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  function ago(tst) {
    const s = Math.max(0, Date.now() / 1000 - tst);
    if (s < 60) return "just now"; if (s < 3600) return Math.floor(s / 60) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " h ago"; return Math.floor(s / 86400) + " days ago";
  }
  const num = (v) => (typeof v === "number" && isFinite(v) ? v : null);
  const str = (v, n = 40) => (typeof v === "string" ? v.slice(0, n) : "");
  async function getJSON(url) { const r = await fetch(url, { credentials: "same-origin", cache: "no-store" }); if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }

  async function poll() {
    try {
      const rows = await getJSON("api/0/last");
      const people = [];
      for (const r of Array.isArray(rows) ? rows : []) {
        const lat = num(r.lat), lon = num(r.lon), tst = num(r.tst), u = str(r.username, 32), d = str(r.device, 32);
        if (lat === null || lon === null || tst === null || !u) continue;
        const regions = Array.isArray(r.inregions) ? r.inregions.filter((x) => typeof x === "string").map((x) => x.slice(0, 40)) : [];
        people.push({ key: u + "/" + d, user: u, device: d, name: str(r.name, 40) || cap(u), tid: (str(r.tid, 2) || u.slice(0, 2)).toUpperCase(), lat, lon, tst,
          batt: num(r.batt) !== null && num(r.batt) >= 0 ? num(r.batt) : null, acc: num(r.acc), vel: num(r.vel), addr: str(r.addr, 80), regions, color: COLORS[0] });
      }
      people.sort((a, b) => a.name.localeCompare(b.name));
      // Colours by order among the people present (stable while the family doesn't change), so no two clash.
      [...new Set(people.map((q) => q.user))].sort().forEach((u, i) => people.filter((q) => q.user === u).forEach((q) => { q.color = COLORS[i % COLORS.length]; }));
      state.people = people; state.ok = true; state.last = Date.now();
      if (!state.fitted && people.length) { state.fitted = true; fit(people); } else render();
      drawPeople(); fillWho();
    } catch (e) { state.ok = false; }
    liveText();
  }
  function liveText() {
    const l = $("live"); l.className = "live " + (state.ok ? "ok" : "bad");
    $("liveText").textContent = state.ok ? "Live · " + ago(state.last / 1000) : "Can't reach the server";
  }
  setInterval(liveText, 5000);

  function drawPeople() {
    const ul = $("peopleList"); ul.replaceChildren(); $("empty").hidden = state.people.length > 0;
    for (const p of state.people) {
      const li = document.createElement("li"), b = document.createElement("button");
      b.className = "person"; b.setAttribute("aria-pressed", state.sel === p.key);
      const av = document.createElement("span"); av.className = "av"; av.style.background = p.color; av.textContent = p.tid;
      const who = document.createElement("span"); who.className = "who";
      const nb = document.createElement("b"); nb.textContent = p.name;
      const sub = document.createElement("span");
      const moving = p.vel !== null && p.vel > 5;
      if (p.regions.length) { const c = document.createElement("span"); c.className = "chip place"; c.textContent = "At " + p.regions[0]; sub.append(c, " "); }
      else if (moving) { const c = document.createElement("span"); c.className = "chip move"; c.textContent = Math.round(p.vel) + " km/h"; sub.append(c, " "); }
      sub.append((p.addr ? p.addr + " · " : "") + ago(p.tst));
      who.append(nb, sub);
      const meta = document.createElement("span"); meta.className = "meta";
      if (p.batt !== null) { const bt = document.createElement("span"); bt.className = "bat" + (p.batt < 20 ? " low" : ""); const i = document.createElement("i"); i.style.setProperty("--b", Math.max(0, Math.min(100, p.batt))); bt.append(i, Math.round(p.batt) + "%"); meta.append(bt); }
      if (p.acc !== null) meta.append("±" + Math.round(p.acc) + " m");
      b.append(av, who, meta); b.onclick = () => select(p.key, true);
      li.append(b); ul.append(li);
    }
  }
  function select(key, center) {
    state.sel = state.sel === key && !center ? null : key;
    const p = state.people.find((q) => q.key === key);
    if (p && center) { state.lat = p.lat; state.lon = p.lon; if (state.z < 15) state.z = 15; }
    render(); drawPeople();
  }

  // ---------- history ----------
  function fillWho() {
    const s = $("hWho"), cur = s.value, keys = state.people.map((p) => p.key + "|" + p.name).join();
    if (s.dataset.keys === keys) return; s.dataset.keys = keys;
    s.replaceChildren(...state.people.map((p) => { const o = document.createElement("option"); o.value = p.key; o.textContent = p.name; return o; }));
    if (cur) s.value = cur;
  }
  const today = new Date();
  const localDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  function dayBounds() { const n = new Date(); $("hDay").max = localDay(n); $("hDay").min = localDay(new Date(n.getTime() - (KEEP_DAYS - 1) * 864e5)); }
  $("hDay").value = localDay(today); dayBounds(); $("hDay").onfocus = dayBounds; $("tHist").addEventListener("click", dayBounds);
  function tab(which) {
    $("tPeople").setAttribute("aria-selected", which === "people"); $("tHist").setAttribute("aria-selected", which === "hist");
    $("people").hidden = which !== "people"; $("hist").hidden = which !== "hist";
  }
  $("tPeople").onclick = () => tab("people"); $("tHist").onclick = () => tab("hist");
  const km = (a, b) => { const r = Math.PI / 180, x = (b.lon - a.lon) * r * Math.cos(((a.lat + b.lat) / 2) * r), y = (b.lat - a.lat) * r; return Math.sqrt(x * x + y * y) * 6371; };
  const hm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  $("hShow").onclick = async () => {
    const p = state.people.find((q) => q.key === $("hWho").value), d = $("hDay").value;
    if (!p) { $("hMsg").textContent = "Pick a person first."; return; }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) { $("hMsg").textContent = "Pick a day."; return; }
    // Local midnight to the next local midnight (23 or 25 hours on clock-change days).
    const from = new Date(d + "T00:00:00"), to = new Date(from); to.setDate(to.getDate() + 1);
    const q = new URLSearchParams({ user: p.user, device: p.device, from: from.toISOString().slice(0, 19), to: to.toISOString().slice(0, 19), format: "json" });
    $("hMsg").textContent = "Loading…";
    try {
      const j = await getJSON("api/0/locations?" + q);
      const pts = (Array.isArray(j.data) ? j.data : []).map((r) => ({ lat: num(r.lat), lon: num(r.lon), tst: num(r.tst), vel: num(r.vel) }))
        .filter((r) => r.lat !== null && r.lon !== null && r.tst !== null).sort((a, b) => a.tst - b.tst);
      if (!pts.length) { $("hMsg").textContent = "No points that day."; return; }
      $("hMsg").textContent = "";
      state.track = { pts, color: p.color, tid: p.tid, name: p.name }; state.idx = pts.length - 1;
      let dist = 0; for (let i = 1; i < pts.length; i++) dist += km(pts[i - 1], pts[i]);
      $("scrub").hidden = false; $("scrubR").max = pts.length - 1; $("scrubR").value = state.idx;
      $("scrubWho").textContent = p.name + " · " + new Date(d + "T12:00:00").toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
      const st = $("stats"); st.replaceChildren();
      for (const [v, l] of [[dist.toFixed(1) + " km", "distance"], [String(pts.length), "points"], [hm(pts[0].tst) + " to " + hm(pts[pts.length - 1].tst), "first to last"]]) { const s = document.createElement("span"); const b = document.createElement("b"); b.textContent = v; s.append(b, l); st.append(s); }
      document.querySelector(".layout").classList.add("hist"); if (matchMedia("(max-width:820px)").matches) tab("people");
      scrubTime(); fit(pts);
    } catch (e) { $("hMsg").textContent = "Couldn't load that day."; }
  };
  function scrubTime() { const q = state.track.pts[state.idx]; $("scrubTime").textContent = hm(q.tst) + (q.vel ? " · " + Math.round(q.vel) + " km/h" : ""); }
  $("scrubR").oninput = (e) => { state.idx = +e.target.value; scrubTime(); render(); };
  $("closeHist").onclick = () => { state.track = null; $("scrub").hidden = true; document.querySelector(".layout").classList.remove("hist"); fit(state.people); };

  // ---------- admin link (config from the proxy) ----------
  getJSON("config.json").then((c) => { if (c && Number.isInteger(c.adminPort)) { const a = $("adminLink"); a.href = `https://${location.hostname}:${c.adminPort}/admin/`; a.hidden = false; } }).catch(() => {});

  state.lat = 39.5; state.lon = -98.35; state.z = 4; render();
  poll(); setInterval(poll, POLL);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
})();

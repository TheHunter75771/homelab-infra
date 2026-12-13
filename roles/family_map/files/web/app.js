// Family map web view (docs/CONTRACTS.md §18.10). Plain JavaScript, no libraries, no outside requests except the
// OpenStreetMap tiles. Reads the Recorder's API through the proxy: GET /api/0/last and /api/0/locations only.
// Everything from the API is treated as untrusted text: it is only ever set with textContent or attributes.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const TILE = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
  const POLL = 15000, STALE = 60 * 60, KEEP_DAYS = 30;
  const COLORS = ["#e8452c", "#3b4fd8", "#2a9d8f", "#d1495b", "#7b2cbf", "#b35c00", "#0f8b8d", "#c05299"];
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
  function phone() { return matchMedia("(max-width:820px)").matches; }
  function setSheet(n) {
    $("app").dataset.sheet = n;
    $("grab").setAttribute("aria-expanded", String(n !== "peek"));
    $("grab").setAttribute("aria-label", n === "full" ? "Show less of the list" : "Show more of the list");
  }
  // The part of the map not covered by the floating bar, sheet and replay card.
  function insets() {
    const r = map.getBoundingClientRect(), sc = $("scrub"), sheet = $("app").dataset.sheet;
    // Room for a whole pin: it stands about 80px above its point and its name tag is up to ~140px wide.
    const i = { l: 70, r: 76, t: 150, b: 48 };
    if (phone()) {
      // Use the height the sheet is moving to, not the one it has mid-animation (same sizes as app.css).
      const vh = window.innerHeight, sh = sheet === "full" ? vh - 66 : sheet === "half" ? vh * 0.58 : vh * 0.36;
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
  async function getJSON(url) { const r = await fetch(url, { credentials: "same-origin", cache: "no-store" }); if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }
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
      drawPeople(); fillWho(); if (state.sel) drawDetail();
    } catch (e) { state.ok = false; }
    liveText();
  }
  const shown = () => state.people.filter((p) => fams.filter === "all" || (p.fam && p.fam.id === fams.filter));
  function liveText() {
    const l = $("live"); l.className = "live " + (state.ok ? "ok" : "bad");
    $("liveText").textContent = state.ok ? "Live, updated " + ago(state.last / 1000) : "Can't reach the server";
  }
  setInterval(liveText, 5000);

  function status(p) {
    const moving = p.vel !== null && p.vel > 5;
    if (p.regions.length) return { cls: "place", text: "At " + p.regions[0], short: p.regions[0] };
    if (moving) return { cls: "move", text: (p.vel > 25 ? "Driving, " : "Moving, ") + Math.round(p.vel) + " km/h", short: Math.round(p.vel) + " km/h" };
    return null;
  }
  function battery(p) {
    const bt = el("span", "bat" + (p.batt < 20 ? " low" : "") + (p.charging ? " chg" : ""));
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
      sub.append((p.addr ? p.addr + ", " : "") + ago(p.tst));
      who.append(el("b", "", p.name), sub);
      const meta = el("span", "meta");
      if (p.batt !== null) meta.append(battery(p));
      if (p.acc !== null) meta.append("±" + Math.round(p.acc) + " m");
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
    line.append(st ? "" : (Date.now() / 1000 - p.tst > STALE ? "Not updated for a while" : "Still"));
    const grid = el("dl", "dgrid");
    const add = (k, v) => { const d = el("div"); d.append(el("dt", "", k)); const dd = el("dd"); if (v instanceof Node) dd.append(v); else dd.textContent = v; d.append(dd); grid.append(d); };
    add("Updated", hm(p.tst) + " (" + ago(p.tst) + ")");
    if (p.batt !== null) { const w = el("span"); w.append(battery(p)); if (p.charging) w.append(" charging"); add("Battery", w); }
    if (p.acc !== null) add("Accuracy", "±" + Math.round(p.acc) + " m");
    if (p.vel !== null) add("Speed", Math.round(p.vel) + " km/h");
    if (p.alt !== null) add("Altitude", Math.round(p.alt) + " m");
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
    acts.append(today, copy, osm);
    box.append(back, hd, line, grid, acts);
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
    $("tPeople").setAttribute("aria-selected", which === "people"); $("tHist").setAttribute("aria-selected", which === "hist");
    $("people").hidden = which !== "people"; $("hist").hidden = which !== "hist";
    if (which === "hist") dayBounds();
  }
  $("tPeople").onclick = () => tab("people"); $("tHist").onclick = () => tab("hist");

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
    for (const [v, l] of [[dist.toFixed(1) + " km", "travelled"], [dur(moving), "on the move"], [String(stops.length), stops.length === 1 ? "stop" : "stops"], [Math.round(top) + " km/h", "top speed"]]) {
      const s = el("span"); s.append(el("b", "", v), l); st.append(s);
    }
    const ul = $("timeline"); ul.replaceChildren(); $("tlWrap").hidden = false;
    t.segs.forEach((s, n) => {
      const li = el("li", s.kind), b = el("button"); b.dataset.n = n;
      const ic = el("span", "ic", s.kind === "stop" ? String(t.segs.slice(0, n + 1).filter((x) => x.kind === "stop").length) : "");
      const tx = el("span", "tx");
      if (s.kind === "stop") { tx.append(el("b", "", s.place ? "At " + s.place : "Stopped"), el("span", "", hm(s.t0) + " to " + hm(s.t1) + ", " + dur(s.t1 - s.t0))); }
      else { tx.append(el("b", "", (s.top > 25 ? "Drove " : "Moved ") + s.dist.toFixed(1) + " km"), el("span", "", hm(s.t0) + " to " + hm(s.t1) + ", " + dur(s.t1 - s.t0) + ", top speed " + Math.round(s.top) + " km/h")); }
      b.append(ic, tx); b.onclick = () => { state.idx = s.b; $("scrubR").value = s.b; scrubTime(); if (phone()) setSheet("peek"); fit(t.pts.slice(s.a, s.b + 1)); markSeg(n); };
      li.append(b); ul.append(li);
    });
  }
  function markSeg(n) { for (const b of $("timeline").querySelectorAll("button")) b.setAttribute("aria-current", b.dataset.n === String(n)); }
  function scrubTime() {
    const t = state.track, q = t.pts[state.idx]; $("scrubTime").textContent = hm(q.tst) + (q.vel ? ", " + Math.round(q.vel) + " km/h" : "");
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
  const SHEET = ["peek", "half", "full"];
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
  $("grab").onclick = () => setSheet(SHEET[(SHEET.indexOf($("app").dataset.sheet) + 1) % SHEET.length]);

  // ---------- admin link (config from the proxy) ----------
  getJSON("config.json").then((c) => { if (c && Number.isInteger(c.adminPort)) { const a = $("adminLink"); a.href = `https://${location.hostname}:${c.adminPort}/admin/`; a.hidden = false; } }).catch(() => {});

  state.lat = 39.5; state.lon = -98.35; state.z = 4; render();
  loadFamilies().then(() => { drawFamilies(); poll(); });
  setInterval(poll, POLL); setInterval(() => loadFamilies().then(drawFamilies), 5 * 60 * 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
})();

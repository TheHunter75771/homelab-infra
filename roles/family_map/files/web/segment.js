// Family map web view (docs/CONTRACTS.md §18.11): split one person's day into stops and the trips between them.
// Plain JavaScript, no DOM: tests/test_segment.js runs it under node.
"use strict";
(function (root) {
  const km = (a, b) => { const r = Math.PI / 180, x = (b.lon - a.lon) * r * Math.cos(((a.lat + b.lat) / 2) * r), y = (b.lat - a.lat) * r; return Math.sqrt(x * x + y * y) * 6371; };
  // pts: sorted by tst, each {lat, lon, tst, vel|null, regions: []}.
  // A stop: points within `radius` km of its first point for at least `minStay` seconds. One stray fix in the middle
  // (GPS jitter) doesn't end it. A trip: everything between two stops, from the last point of one to the first of
  // the next, so no hop is lost; trips under 50 m are dropped.
  function segment(pts, radius = 0.15, minStay = 300) {
    const n = pts.length, stops = [];
    let i = 0;
    while (i < n) {
      let j = i + 1, last = i;
      while (j < n) {
        if (km(pts[i], pts[j]) < radius) { last = j; j++; continue; }
        // A lone stray fix between two in-stop fixes at most 10 minutes apart is jitter, not a trip.
        if (j + 1 < n && km(pts[i], pts[j + 1]) < radius && pts[j + 1].tst - pts[j - 1].tst <= 2 * minStay) { last = j + 1; j += 2; continue; }
        break;
      }
      if (pts[last].tst - pts[i].tst >= minStay) {
        const regs = pts.slice(i, last + 1).flatMap((q) => q.regions || []);
        stops.push({ kind: "stop", a: i, b: last, place: regs[0] || "" });
        i = last + 1;
      } else i++;
    }
    const segs = [];
    let end = 0;
    for (const s of stops) {
      if (s.a > end) segs.push({ kind: "move", a: end, b: s.a });
      segs.push(s); end = s.b;
    }
    if (end < n - 1) segs.push({ kind: "move", a: end, b: n - 1 });
    for (const s of segs) {
      s.t0 = pts[s.a].tst; s.t1 = pts[s.b].tst; s.dist = 0; s.top = 0;
      if (s.kind === "stop") continue;
      for (let k = s.a + 1; k <= s.b; k++) {
        const d = km(pts[k - 1], pts[k]), dt = pts[k].tst - pts[k - 1].tst;
        s.dist += d;
        s.top = Math.max(s.top, typeof pts[k].vel === "number" && pts[k].vel > 0 ? pts[k].vel : dt > 0 ? (d / dt) * 3600 : 0);
      }
    }
    return segs.filter((s) => s.kind === "stop" || s.dist >= 0.05);
  }
  root.FMSegment = { segment, km };
})(typeof window !== "undefined" ? window : globalThis);

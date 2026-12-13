// Unit test for files/web/segment.js (docs/CONTRACTS.md §18.11). Run: node tests/test_segment.js
"use strict";
const assert = require("assert");
require("../files/web/segment.js");
const { segment } = globalThis.FMSegment;
const P = (lat, lon, tst, vel = null, regions = []) => ({ lat, lon, tst, vel, regions });
const kinds = (s) => s.map((x) => `${x.kind}:${x.a}-${x.b}`).join(" ");
// a point 0.001 deg of latitude is about 111 m
const stay = (lat, lon, t0, mins, reg, jitter = 0.0003) => Array.from({ length: mins / 5 + 1 }, (_, k) => P(lat + (k % 2) * jitter, lon, t0 + k * 300, 0, reg ? [reg] : []));
const drive = (a, b, t0, n) => Array.from({ length: n }, (_, k) => P(a[0] + ((b[0] - a[0]) * (k + 1)) / (n + 1), a[1] + ((b[1] - a[1]) * (k + 1)) / (n + 1), t0 + (k + 1) * 60, 40));
let ok = 0;
const t = (name, fn) => { fn(); ok++; };

t("empty and one point", () => { assert.deepStrictEqual(segment([]), []); assert.deepStrictEqual(segment([P(0, 0, 0)]), []); });
t("all one stop", () => { const s = segment(stay(40, -105, 0, 60, "Home")); assert.strictEqual(kinds(s), "stop:0-12"); assert.strictEqual(s[0].place, "Home"); });
t("short stay is not a stop", () => assert.deepStrictEqual(segment(stay(40, -105, 0, 0).concat([P(40, -105, 100)])), []));
t("move stop move keeps every hop", () => {
  const A = [40, -105], B = [40.1, -105];
  const pts = [...drive([39.9, -105], A, 0, 9), ...stay(...A, 600, 45, "", 0), ...drive(A, B, 600 + 45 * 60, 9)];
  const s = segment(pts);
  assert.strictEqual(kinds(s), "move:0-9 stop:9-18 move:18-27");
  const total = s.filter((x) => x.kind === "move").reduce((a, x) => a + x.dist, 0);
  let all = 0; for (let k = 1; k < pts.length; k++) all += globalThis.FMSegment.km(pts[k - 1], pts[k]);
  assert.ok(Math.abs(total - all) < 0.2, `trips ${total} vs whole day ${all}`);
});
t("stop then stop across a gap has a trip", () => {
  const s = segment([P(0, 0, 0), P(0, 0, 1000), P(0, 1, 11800), P(0, 1, 13000)]);
  assert.strictEqual(kinds(s), "stop:0-1 move:1-2 stop:2-3");
  assert.ok(s[1].dist > 100);
});
t("one stray fix does not split a stop", () => {
  const pts = stay(40, -105, 0, 60);
  pts[6] = P(40.003, -105, pts[6].tst);          // 330 m off
  assert.strictEqual(kinds(segment(pts)), "stop:0-12");
});
t("two stray fixes in a row do", () => {
  const pts = stay(40, -105, 0, 60);
  pts[5] = P(40.003, -105, pts[5].tst); pts[6] = P(40.003, -105, pts[6].tst);
  assert.ok(segment(pts).length > 1);
});
t("top speed from vel, else from distance and time", () => {
  const s = segment([P(0, 0, 0), P(0, 0, 400), P(0, 0.01, 460), P(0, 0.02, 520), P(0, 0.02, 1000)]);
  const m = s.find((x) => x.kind === "move");
  assert.ok(m.top > 60 && m.top < 70, String(m.top));   // 1.11 km a minute
});
t("a real out-and-back with one fix away is a trip, not part of the stop", () => {
  const s = segment([P(0, 0, 0), P(0, 0, 1000), P(0.5, 0, 5000), P(0, 0, 12000), P(0, 0, 13000)]);
  assert.ok(s.some((x) => x.kind === "move" && x.dist > 50), JSON.stringify(s.map((x) => [x.kind, x.a, x.b])));
});
console.log(`test_segment: ${ok} passed`);

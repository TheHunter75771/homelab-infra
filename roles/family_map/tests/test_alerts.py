"""Unit tests for files/family_map_alerts.py (docs/CONTRACTS.md §18.8). Run: python3 -m unittest (from this dir)."""
import http.server
import importlib.util
import json
import os
import pathlib
import re
import tempfile
import threading
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("alerts", HERE.parent / "files" / "family_map_alerts.py")
alerts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alerts)

NOW = 1797046800.0
TOKEN = "t" * 40


def tline(tst, event="enter", desc="Home", user="alice"):
    msg = {"_type": "transition", "event": event, "desc": desc, "tst": tst, "lat": 1.5, "lon": 2.5, "t": "c"}
    return "2026-12-12T03:40:00Z\t%-18s\t%s\n" % ("*", json.dumps(msg))


def loc(tst):
    return "2026-12-12T03:40:00Z\t%-18s\t%s\n" % ("*", json.dumps({"_type": "location", "tst": tst, "lat": 1, "lon": 2}))


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = pathlib.Path(self.tmp.name)
        for u in ("alice", "bob"):
            (self.store / "rec" / u / "phone").mkdir(parents=True)
        self.w = alerts.Watcher(str(self.store), ["alice"], 900, now=lambda: NOW)

    def tearDown(self):
        self.tmp.cleanup()

    def f(self, name="2026-12.rec", user="alice"):
        return self.store / "rec" / user / "phone" / name

    def append(self, text, **kw):
        with open(self.f(**kw), "a") as fh:
            fh.write(text)

    def test_existing_history_never_replayed(self):
        self.append(tline(NOW - 10))
        self.assertEqual(self.w.poll(), [])
        self.assertEqual(self.w.poll(), [])

    def test_appended_transition_alerts_once(self):
        self.append(loc(NOW - 60))
        self.w.poll()
        self.append(tline(NOW - 5) + loc(NOW - 4) + tline(NOW - 5))
        self.assertEqual(self.w.poll(), [("alice", "enter", "Home", int(NOW - 5))])
        self.assertEqual(self.w.counts["duplicate"], 1)
        self.assertEqual(self.w.poll(), [])

    def test_new_file_after_start_read_from_start(self):
        self.w.poll()
        self.append(tline(NOW - 5, "leave", "Work"), name="2027-01.rec")
        self.assertEqual(self.w.poll(), [("alice", "leave", "Work", int(NOW - 5))])

    def test_stale_and_future_dropped(self):
        self.w.poll()
        self.append(tline(NOW - 3600) + tline(NOW + 3600))
        self.assertEqual(self.w.poll(), [])
        self.assertEqual((self.w.counts["stale"], self.w.counts["future"]), (1, 1))

    def test_only_opted_in_users(self):
        self.w.poll()
        self.append(tline(NOW - 5), user="bob")
        self.assertEqual(self.w.poll(), [])

    def test_partial_line_waits_for_its_end(self):
        self.w.poll()
        whole = tline(NOW - 5)
        self.append(whole[:30])
        self.assertEqual(self.w.poll(), [])
        self.append(whole[30:])
        self.assertEqual(self.w.poll(), [("alice", "enter", "Home", int(NOW - 5))])

    def test_prune_rewrite_reanchors_without_replay(self):
        self.append(tline(NOW - 5000) + tline(NOW - 5))
        self.w.poll()
        p = self.f()
        tmp = p.with_name(".x")
        tmp.write_text(tline(NOW - 5))
        os.replace(tmp, p)
        self.assertEqual(self.w.poll(), [])
        self.append(tline(NOW - 1, "leave"))
        self.assertEqual(self.w.poll(), [("alice", "leave", "Home", int(NOW - 1))])

    def test_symlinked_file_ignored(self):
        target = self.store / "elsewhere.rec"
        target.write_text("")
        self.w.poll()
        os.symlink(target, self.f("2026-11.rec"))
        target.write_text(tline(NOW - 5))
        self.assertEqual(self.w.poll(), [])

    def test_large_growth_read_in_chunks(self):
        self.w.poll()
        filler = loc(NOW) * (alerts.MAX_READ // len(loc(NOW)) + 10)
        self.append(filler + tline(NOW - 5))
        self.assertEqual(self.w.poll(), [])
        self.assertEqual(self.w.poll(), [("alice", "enter", "Home", int(NOW - 5))])

    def test_overlong_partial_line_recovers(self):
        self.w.poll()
        self.append("x" * (alerts.MAX_LINE + 10))
        self.w.poll()
        self.append("\n" + tline(NOW - 5))
        self.assertEqual(self.w.poll(), [("alice", "enter", "Home", int(NOW - 5))])

    def test_inode_change_same_size_reanchors(self):
        self.append(tline(NOW - 5000))
        self.w.poll()
        p = self.f()
        tmp = p.with_name(".x")
        tmp.write_text(tline(NOW - 5001) + tline(NOW - 5))
        os.replace(tmp, p)
        self.assertEqual(self.w.poll(), [])

    def test_infinite_or_nan_tst_ignored(self):
        self.w.poll()
        raw = '{"_type":"transition","event":"enter","desc":"Home","tst":%s}'
        self.append("a\tb\t%s\na\tb\t%s\n" % (raw % "1e400", raw % "NaN"))
        self.assertEqual(self.w.poll(), [])

    def test_malformed_lines_ignored(self):
        self.w.poll()
        bad = [
            "garbage\n",
            "a\tb\t{not json\n",
            "a\tb\t%s\n" % json.dumps({"_type": "transition", "event": "enter", "desc": 5, "tst": NOW}),
            "a\tb\t%s\n" % json.dumps({"_type": "transition", "event": "boom", "desc": "x", "tst": NOW}),
            "a\tb\t%s\n" % json.dumps({"_type": "transition", "event": "enter", "desc": "x", "tst": True}),
            "a\tb\t%s\n" % json.dumps({"_type": "transition", "event": "enter", "desc": "‮​", "tst": NOW}),
        ]
        self.append("".join(bad))
        self.assertEqual(self.w.poll(), [])


def lline(tst, lat=40.0, lon=-105.0, **kw):
    msg = dict({"_type": "location", "tst": tst, "lat": lat, "lon": lon, "acc": 10}, **kw)
    return "2026-12-12T03:40:00Z\t%-18s\t%s\n" % ("*", json.dumps(msg))


HOME = {"id": "a" * 12, "name": "Home", "lat": 40.0, "lon": -105.0, "r": 100, "icon": "home"}
AWAY = (40.01, -105.0)          # about 1.1 km north


class RulesTest(unittest.TestCase):
    """§18.12: saved places, speeding and low battery from location points."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = pathlib.Path(self.tmp.name)
        (self.store / "rec" / "alice" / "phone").mkdir(parents=True)
        self.rules_path = self.store / "rules.json"
        self.write_rules()
        self.rules = alerts.Rules(str(self.rules_path))
        self.w = alerts.Watcher(str(self.store), ["alice"], 900, now=lambda: NOW, rules=self.rules)
        self.w.poll()
        self.t = NOW - 300

    def tearDown(self):
        self.tmp.cleanup()

    def write_rules(self, places=(HOME,), units="mph", speed=70, battery=15, names=None):
        body = {"v": 1, "units": units, "speed": speed, "battery": battery, "places": list(places),
                "names": names or {"alice": "Ally"}}
        self.rules_path.write_text(json.dumps(body))
        st = self.rules_path.stat()
        os.utime(self.rules_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))

    def point(self, *a, **kw):
        self.t += 30
        with open(self.store / "rec" / "alice" / "phone" / "2026-12.rec", "a") as fh:
            fh.write(lline(self.t, *a, **kw))
        return [(e, d) for _, e, d, _ in self.w.poll()]

    def test_arrive_and_leave_with_margin(self):
        self.assertEqual(self.point(*AWAY), [])                       # first point: state only
        self.assertEqual(self.point(40.0005, -105.0), [("enter", "Home")])   # ~55 m from the centre
        self.assertEqual(self.point(40.0005, -105.0), [])
        self.assertEqual(self.point(40.0011, -105.0), [])             # ~122 m: past the edge, inside the margin
        self.assertEqual(self.point(*AWAY), [("leave", "Home")])
        self.assertEqual(self.rules.names, {"alice": "Ally"})

    def test_first_point_and_new_place_do_not_alert(self):
        self.assertEqual(self.point(40.0, -105.0), [])                # starts at home: no "arrived"
        self.assertEqual(self.point(*AWAY), [("leave", "Home")])
        work = dict(HOME, id="b" * 12, name="Work", lat=AWAY[0], lon=AWAY[1])
        self.write_rules(places=(HOME, work))
        self.assertEqual(self.point(*AWAY), [])                       # Work was just added while she was there
        self.assertEqual(self.point(40.0, -105.0), [("leave", "Work"), ("enter", "Home")])

    def test_jittery_indoor_fixes_do_not_flap(self):
        small = dict(HOME, r=50)
        self.write_rules(places=(small,))
        self.point(40.0, -105.0, acc=100)
        got = []
        for m in (10, 90, 10, 95, 5, 100, 0):
            got += self.point(40.0 + m / 111195.0, -105.0, acc=100)
        self.assertEqual(got, [])
        self.assertEqual(self.point(*AWAY, acc=100), [("leave", "Home")])

    def test_one_wild_fix_does_not_flap_but_two_leave(self):
        small = dict(HOME, r=50)
        self.write_rules(places=(small,))
        self.point(40.0, -105.0, acc=30)
        got = []
        for m in (110, 0, 110, 0):
            got += self.point(40.0 + m / 111195.0, -105.0, acc=30)
        self.assertEqual(got, [])
        self.point(40.0 + 120 / 111195.0, -105.0, acc=10)
        self.assertEqual(self.point(40.0 + 130 / 111195.0, -105.0, acc=10), [("leave", "Home")])

    def test_arriving_elsewhere_leaves_the_last_place(self):
        school = dict(HOME, id="c" * 12, name="School", lat=40.0054, lon=-105.0)          # ~600 m north
        self.write_rules(places=(HOME, school))
        self.point(40.0, -105.0)
        self.assertEqual(self.point(40.0054, -105.0, acc=480), [("leave", "Home"), ("enter", "School")])

    def test_nested_or_overlapping_place_keeps_the_accuracy_guard(self):
        small = dict(HOME, r=50)
        town = dict(HOME, id="d" * 12, name="Town", r=2000)
        self.write_rules(places=(small, town))
        self.point(40.0, -105.0, acc=10)
        self.assertEqual(self.point(40.0 + 90 / 111195.0, -105.0, acc=60), [])     # d - acc = 30 m: still home
        self.assertEqual(self.point(40.0, -105.0, acc=10), [])
        near = dict(HOME, id="e" * 12, name="Neighbor", r=50, lat=40.0 + 70 / 111195.0)
        self.write_rules(places=(small, near))
        self.point(40.0, -105.0, acc=10)
        self.assertEqual(self.point(40.0 + 80 / 111195.0, -105.0, acc=40), [("enter", "Neighbor")])

    def test_nested_or_overlapping_place_past_the_radius_needs_two_points(self):
        small = dict(HOME, r=50)
        near = dict(HOME, id="e" * 12, name="N", r=50, lat=40.0 + 90 / 111195.0)   # overlaps Home
        self.write_rules(places=(small, near))
        self.point(40.0, -105.0, acc=10)
        self.assertEqual(self.point(40.0 + 90 / 111195.0, -105.0, acc=10), [("enter", "N")])
        self.assertEqual(self.point(40.0 + 90 / 111195.0, -105.0, acc=10), [("leave", "Home")])
        town = dict(HOME, id="d" * 12, name="Town", r=2000)                         # Home nested in Town
        self.write_rules(places=(small, town))
        self.point(40.0, -105.0, acc=10)
        self.point(40.0, -105.0, acc=10)
        # 60 m past the centre: past the radius (50) but inside the margin (75). Town doesn't count as "elsewhere".
        self.assertEqual(self.point(40.0 + 65 / 111195.0, -105.0, acc=5), [])
        self.assertEqual(self.point(40.0 + 65 / 111195.0, -105.0, acc=5), [])
        self.assertEqual(self.point(40.0 + 90 / 111195.0, -105.0, acc=5), [])
        self.assertEqual(self.point(40.0 + 90 / 111195.0, -105.0, acc=5), [("leave", "Home")])

    def test_moved_place_starts_as_new(self):
        self.point(*AWAY)
        self.point(*AWAY)
        self.write_rules(places=(dict(HOME, lat=AWAY[0], lon=AWAY[1]),))
        self.assertEqual(self.point(*AWAY), [])                       # Home moved onto her: no "arrived"
        self.write_rules(places=(HOME,))
        self.assertEqual(self.point(*AWAY), [])                       # and moved away again: no "left"

    def test_next_drive_rearms_even_if_its_first_point_is_fast(self):
        self.t = NOW - 880
        self.point(*AWAY, vel=40)
        self.assertEqual(self.point(*AWAY, vel=120), [("speed", "75 mph")])
        self.t += 650                                                 # parked, no points
        self.assertEqual(self.point(*AWAY, vel=120), [("speed", "75 mph")])

    def test_vague_points_ignored_for_places(self):
        self.point(*AWAY)
        self.assertEqual(self.point(40.0, -105.0, acc=900), [])
        self.assertEqual(self.point(40.0, -105.0, acc=40), [("enter", "Home")])

    def test_deleted_place_forgotten(self):
        self.point(*AWAY)
        self.point(40.0, -105.0)
        self.write_rules(places=())
        self.assertEqual(self.point(*AWAY), [])

    def test_speeding_once_per_drive(self):
        self.t = NOW - 880
        self.point(*AWAY, vel=40)
        self.assertEqual(self.point(*AWAY, vel=120), [("speed", "75 mph")])
        self.assertEqual(self.point(*AWAY, vel=130), [])
        self.assertEqual(self.point(*AWAY, vel=0), [])                # a red light: not a new drive yet
        self.assertEqual(self.point(*AWAY, vel=125), [])
        self.t += 700
        self.point(*AWAY, vel=0)
        self.assertEqual(self.point(*AWAY, vel=125), [("speed", "78 mph")])

    def test_speed_in_kmh_and_off(self):
        self.write_rules(units="kmh", speed=100)
        self.point(*AWAY, vel=40)
        self.assertEqual(self.point(*AWAY, vel=104), [("speed", "104 km/h")])
        self.write_rules(speed=0)
        self.t += 700
        self.point(*AWAY, vel=0)
        self.assertEqual(self.point(*AWAY, vel=300), [])

    def test_low_battery_once_not_while_charging(self):
        self.point(*AWAY, batt=60, bs=1)
        self.assertEqual(self.point(*AWAY, batt=15, bs=1), [("battery", "15%")])
        self.assertEqual(self.point(*AWAY, batt=12, bs=1), [])
        self.assertEqual(self.point(*AWAY, batt=11, bs=2), [])        # plugged in: re-armed, no alert
        self.assertEqual(self.point(*AWAY, batt=10, bs=1), [("battery", "10%")])
        self.assertEqual(self.point(*AWAY, batt=30, bs=1), [])
        self.assertEqual(self.point(*AWAY, batt=14, bs=3), [])

    def test_old_points_update_state_but_do_not_alert(self):
        self.t = NOW - 7000
        self.point(*AWAY)
        self.t = NOW - 5000                                           # an offline phone catching up
        self.assertEqual(self.point(40.0, -105.0), [])
        self.t = NOW - 60
        self.assertEqual(self.point(40.0, -105.0), [])                # already known to be home
        self.t = NOW - 6000
        self.assertEqual(self.point(*AWAY), [])                       # out of order: ignored

    def test_bad_rules_keep_the_last_good(self):
        self.point(*AWAY)
        self.rules_path.write_text("{not json")
        st = self.rules_path.stat()
        os.utime(self.rules_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2 * 10 ** 9))
        self.assertEqual(self.point(40.0, -105.0), [("enter", "Home")])
        self.assertEqual(self.rules.counts["bad_rules"], 1)
        for bad in ({"v": 2}, {"v": 1, "units": "mph", "speed": 70, "battery": 15, "places": [dict(HOME, id="x")]},
                    {"v": 1, "units": "mph", "speed": 70, "battery": 15, "places": [dict(HOME, r=10)]},
                    {"v": 1, "units": "mph", "speed": True, "battery": 15, "places": []}):
            with self.assertRaises(ValueError):
                alerts.parse_rules(json.dumps(bad))

    def test_missing_rules_means_none(self):
        self.rules_path.unlink()
        self.point(*AWAY, vel=200)
        self.assertEqual(self.point(40.0, -105.0, vel=250, batt=1), [])

    def test_hostile_location_lines(self):
        for msg in ('{"_type":"location","tst":1e400,"lat":1,"lon":1}', '{"_type":"location","tst":1,"lat":"1","lon":1}',
                    '{"_type":"location","tst":1,"lat":95,"lon":1}', '["location"]', '{"_type":"location"'):
            self.assertIsNone(alerts.parse_location("x\t*\t" + msg), msg)
        p = alerts.parse_location("x\t*\t" + json.dumps({"_type": "location", "tst": 5, "lat": 1, "lon": 1, "vel": -3,
                                                          "batt": 400, "acc": "x", "bs": 2}))
        self.assertEqual((p["vel"], p["batt"], p["acc"], p["charging"]), (None, None, None, True))


class MessageTest(unittest.TestCase):
    def test_wording_and_tag(self):
        m = alerts.message("alice", {}, "enter", "Home", NOW)
        self.assertEqual((m["title"], m["tag"], m["url"]), ("Alice arrived at Home", "family-alice", "/"))
        self.assertRegex(m["body"], r"^at \d\d:\d\d$")
        self.assertEqual(alerts.message("bob", {"bob": "Dad"}, "leave", "Work", NOW)["title"], "Dad left Work")

    def test_body_uses_the_units_time_zone(self):
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            # 2026-12-12T03:40:00Z is 22:40 the evening before in New York (EST).
            self.assertEqual(alerts.message("alice", {}, "enter", "Home", NOW)["body"], "at 22:40")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_two_arrivals_differ_for_mission_controls_dedupe(self):
        a = alerts.message("alice", {}, "enter", "Home", NOW)
        b = alerts.message("alice", {}, "enter", "Home", NOW + 600)
        self.assertNotEqual((a["title"], a["body"]), (b["title"], b["body"]))

    def test_messages_fit_mission_controls_rules(self):
        # notify.parse_message: title 1-80 one line, body <= 300, tag [a-z0-9][a-z0-9._-]{0,63}, url "/".
        tag_re = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
        for place in ("Home", "x" * 200, "\u202eevil\u200b\nline", "\U0001F3E0 Home"):
            t = alerts.parse_transition(tline(NOW, desc=place).rstrip("\n"))
            if t is None:
                continue
            m = alerts.message("a" * 32, {}, "leave", t[2], NOW)
            self.assertTrue(1 <= len(m["title"]) <= 80 and "\n" not in m["title"])
            self.assertLessEqual(len(m["body"]), 300)
            self.assertTrue(tag_re.fullmatch(m["tag"]))

    def test_role_name_rule_matches_daemon(self):
        spec2 = importlib.util.spec_from_file_location("fmtp", HERE.parent / "test_plugins" / "family_map.py")
        plug = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(plug)
        for s in ("Dad", "Ally ", " Ally", "Al  ly", "Al\u200bly", "\u202eMom", "Mom\x85", "M\u00e9m\u00e9", "x" * 24):
            self.assertEqual(plug._clean_text(s, 24), alerts.clean_text(s, 24), s)

    def test_speed_and_battery_wording(self):
        m = alerts.message("bob", {"bob": "Dad"}, "speed", "81 mph", NOW)
        self.assertEqual((m["title"], m["tag"]), ("Dad is going 81 mph", "family-bob-speed"))
        m = alerts.message("bob", {}, "battery", "9%", NOW)
        self.assertEqual((m["title"], m["tag"]), ("Bob's phone is at 9%", "family-bob-battery"))
        self.assertLessEqual(len(alerts.message("a" * 32, {}, "battery", "9%", NOW)["tag"]), 64)

    def test_hostile_place_cleaned(self):
        t = alerts.parse_transition(tline(NOW, desc="Ho‮me\nFAKE\x07" + "x" * 100).split("\n")[0])
        self.assertEqual(t[2], "Home FAKE" + "x" * 31)
        self.assertLessEqual(len(alerts.message("a" * 32, {}, "enter", t[2], NOW)["title"]), 80)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        (self.dir / "token").write_text(TOKEN + "\n")
        self.good = {"url": "http://127.0.0.1:8097/api/notify", "token_file": str(self.dir / "token"),
                     "users": ["alice", "bob"], "names": {"bob": "Dad"}}

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, **over):
        p = self.dir / "c.json"
        p.write_text(json.dumps(self.good | over))
        return alerts.load_config(str(p))

    def test_good(self):
        self.assertEqual(self.load(), ("http://127.0.0.1:8097/api/notify", TOKEN, ["alice", "bob"], {"bob": "Dad"}))

    def test_refusals(self):
        for over in ({"url": "http://192.0.2.1:8097/api/notify"}, {"url": "https://127.0.0.1:8097/api/notify"},
                     {"url": "http://127.0.0.1:8097/api/notify?x"}, {"users": []}, {"users": ["Alice"]},
                     {"names": {"carol": "C"}}, {"names": {"bob": "a\nb"}}, {"token_file": "token"}):
            with self.subTest(over=over), self.assertRaises(alerts.ConfigError):
                self.load(**over)
        (self.dir / "token").write_text("short")
        with self.assertRaises(alerts.ConfigError):
            self.load()

    def test_extra_key_refused(self):
        with self.assertRaises(alerts.ConfigError):
            self.load(extra=1)


class SendTest(unittest.TestCase):
    def serve(self, codes):
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                got.append((self.headers["Authorization"], json.loads(self.rfile.read(n))))
                self.send_response(codes.pop(0))
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/api/notify" % srv.server_port, got

    def test_sent_with_bearer(self):
        url, got = self.serve([202])
        self.assertEqual(alerts.send(url, TOKEN, {"title": "t", "tag": "x"}, sleep=lambda s: None), "sent")
        self.assertEqual(got, [("Bearer " + TOKEN, {"title": "t", "tag": "x"})])

    def test_retries_5xx_then_sends(self):
        url, got = self.serve([503, 202])
        self.assertEqual(alerts.send(url, TOKEN, {"title": "t", "tag": "x"}, sleep=lambda s: None), "sent")
        self.assertEqual(len(got), 2)

    def test_429_not_retried(self):
        url, got = self.serve([429, 202])
        self.assertEqual(alerts.send(url, TOKEN, {"title": "t", "tag": "x"}, sleep=lambda s: None), "refused")
        self.assertEqual(len(got), 1)

    def test_check_refuses_missing_token_file(self):
        with tempfile.TemporaryDirectory() as d:
            c = pathlib.Path(d) / "c.json"
            c.write_text(json.dumps({"url": "http://127.0.0.1:8097/api/notify", "token_file": d + "/nope",
                                     "users": ["alice"], "names": {}}))
            self.assertEqual(alerts.main(["--check", "--config", str(c), "--store", d]), 2)

    def test_4xx_not_retried(self):
        url, got = self.serve([401, 202])
        self.assertEqual(alerts.send(url, TOKEN, {"title": "t", "tag": "x"}, sleep=lambda s: None), "refused")
        self.assertEqual(len(got), 1)

    def test_gives_up(self):
        url, got = self.serve([500, 500, 500])
        self.assertEqual(alerts.send(url, TOKEN, {"title": "t", "tag": "x"}, sleep=lambda s: None), "failed")
        self.assertEqual(len(got), 3)


if __name__ == "__main__":
    unittest.main()

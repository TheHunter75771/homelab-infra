"""Unit tests for files/family_map_alerts.py (docs/CONTRACTS.md §18.8). Run: python3 -m unittest (from this dir)."""
import http.server
import importlib.util
import json
import os
import pathlib
import tempfile
import threading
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
        self.assertEqual(self.w.poll(), [("alice", "enter", "Home")])
        self.assertEqual(self.w.counts["duplicate"], 1)
        self.assertEqual(self.w.poll(), [])

    def test_new_file_after_start_read_from_start(self):
        self.w.poll()
        self.append(tline(NOW - 5, "leave", "Work"), name="2027-01.rec")
        self.assertEqual(self.w.poll(), [("alice", "leave", "Work")])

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
        self.assertEqual(self.w.poll(), [("alice", "enter", "Home")])

    def test_prune_rewrite_reanchors_without_replay(self):
        self.append(tline(NOW - 5000) + tline(NOW - 5))
        self.w.poll()
        p = self.f()
        tmp = p.with_name(".x")
        tmp.write_text(tline(NOW - 5))
        os.replace(tmp, p)
        self.assertEqual(self.w.poll(), [])
        self.append(tline(NOW - 1, "leave"))
        self.assertEqual(self.w.poll(), [("alice", "leave", "Home")])

    def test_symlinked_file_ignored(self):
        target = self.store / "elsewhere.rec"
        target.write_text("")
        self.w.poll()
        os.symlink(target, self.f("2026-11.rec"))
        target.write_text(tline(NOW - 5))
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


class MessageTest(unittest.TestCase):
    def test_wording_and_tag(self):
        self.assertEqual(alerts.message("alice", {}, "enter", "Home"),
                         {"title": "Alice arrived at Home", "tag": "family-alice", "url": "/"})
        self.assertEqual(alerts.message("bob", {"bob": "Dad"}, "leave", "Work")["title"], "Dad left Work")

    def test_hostile_place_cleaned(self):
        t = alerts.parse_transition(tline(NOW, desc="Ho‮me\nFAKE\x07" + "x" * 100).split("\n")[0])
        self.assertEqual(t[2], "Home FAKE" + "x" * 31)
        self.assertLessEqual(len(alerts.message("a" * 32, {}, "enter", t[2])["title"]), 80)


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

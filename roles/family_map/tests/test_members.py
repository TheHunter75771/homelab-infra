"""Unit tests for files/family_members.py and files/family_map_push.py (docs/CONTRACTS.md §18.13).
Run: python3 -m unittest (from this dir)."""
import hashlib
import http.client
import importlib.util
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
FILES = HERE.parent / "files"


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, FILES / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


acc = load("accounts_m", "family_accounts.py")
acc.SCRYPT = {"n": 2 ** 4, "r": 8, "p": 1, "dklen": 32}
mem = load("family_members", "family_members.py")
push = load("family_map_push", "family_map_push.py")

URL = "https://box.example.ts.net:8451/pub"
MURL = "https://box.example.ts.net:8454"
KEY = "ab" * 32
VAPID_PUB = "B" + "A" * 86
APPLE = "https://web.push.apple.com/QGuQyavXutnMH5Hd5cw5AvrfYMXCYq0D"
P256 = "B" + "C" * 86
AUTH = "D" * 22
SAME = {"Sec-Fetch-Site": "same-origin"}


class Clock:
    def __init__(self):
        self.t = 1797046800.0

    def __call__(self):
        return self.t


class FakeRecorder:
    def __init__(self):
        self.calls = []
        self.last = [
            {"username": "sammy", "device": "phone", "lat": 1, "lon": 2, "tst": 1},
            {"username": "alex", "device": "phone", "lat": 3, "lon": 4, "tst": 1},
            {"username": "zed", "device": "phone", "lat": 5, "lon": 6, "tst": 1},      # another family
            {"username": "sammy", "device": "tablet", "lat": 7, "lon": 8, "tst": 1},
        ]

    def __call__(self, path):
        self.calls.append(path)
        if path == "/api/0/last":
            return 200, json.dumps(self.last).encode()
        return 200, json.dumps({"data": [{"lat": 1, "lon": 2, "tst": 3}]}).encode()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.clock = Clock()
        self.store = acc.Store(str(self.dir / "accounts.json"), str(self.dir / "friends.wanted"), now=self.clock)
        self.app = acc.App(self.store, URL, KEY, now=self.clock)
        self.rec = FakeRecorder()
        self.m = mem.MemberApp(acc, self.store, str(self.dir), "http://172.29.17.2:8083", VAPID_PUB, now=self.clock,
                               fetch=self.rec)
        self.app.members, self.app.member_url = self.m, MURL
        self.fid = self.add_family("Hunters")
        self.other = self.add_family("Neighbours")
        self.member("sammy", "Sam", self.fid)
        self.member("alex", "Alex", self.fid)
        self.member("zed", "Zed", self.other)

    def tearDown(self):
        self.tmp.cleanup()

    def add_family(self, name):
        self.assertEqual(self.app.admin_post("family", {"name": name})[0], 303)
        return [k for k, v in self.store.s["families"].items() if v["name"] == name][0]

    def member(self, user, display, fid):
        self.store.s["members"][user] = {"family": fid, "display": display, "pw": acc.hash_password("x"),
                                         "created": self.clock()}

    def link_token(self, user):
        st, body, _ = self.app.admin_post("maplink", {"user": user})
        self.assertEqual(st, 200)
        return re.search(re.escape(MURL) + r"/#start=([A-Za-z0-9_-]+)", body).group(1)

    def signed_in(self, user, pw="correct horse battery"):
        st, me, cookie = self.m.start({"token": self.link_token(user), "password": pw})
        self.assertEqual(st, 200, me)
        return cookie.split(";")[0]


class SignInTest(Base):
    def test_map_link_sets_password_once_and_signs_in(self):
        tok = self.link_token("sammy")
        self.assertNotIn(tok, json.dumps(self.store.s))                # only its hash is kept
        st, me, cookie = self.m.start({"token": tok, "password": "correct horse battery"})
        self.assertEqual((st, me["user"], me["family"]["name"], me["push"]), (200, "sammy", "Hunters", VAPID_PUB))
        for part in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/", "Max-Age=7776000"):
            self.assertIn(part, cookie)
        self.assertEqual(self.m.session_user(cookie.split(";")[0]), "sammy")
        self.assertEqual(self.m.start({"token": tok, "password": "another good one"})[0], 404)

    def test_map_link_expires_and_a_new_one_replaces_it(self):
        old = self.link_token("sammy")
        new = self.link_token("sammy")
        self.assertEqual(self.m.start({"token": old, "password": "correct horse battery"})[0], 404)
        self.clock.t += mem.START_TTL + 1
        self.assertEqual(self.m.start({"token": new, "password": "correct horse battery"})[0], 404)

    def test_weak_passwords_refused(self):
        tok = self.link_token("sammy")
        for pw in ("short", "aaaaaaaaaaaa", "x" * 129):
            self.assertEqual(self.m.start({"token": tok, "password": pw})[0], 400, pw)
        self.assertEqual(self.m.start({"token": tok, "password": "correct horse battery"})[0], 200)

    def test_login_and_wrong_password(self):
        self.signed_in("sammy")
        st, me, cookie = self.m.login({"user": " Sammy ", "password": "correct horse battery"})
        self.assertEqual((st, me["user"]), (200, "sammy"))
        self.assertEqual(self.m.login({"user": "sammy", "password": "wrong password!"})[0], 401)
        self.assertEqual(self.m.login({"user": "alex", "password": "correct horse battery"})[0], 401)   # no map password yet
        self.assertEqual(self.m.login({"user": "nobody", "password": "correct horse battery"})[0], 401)

    def test_throttle_after_five_wrong(self):
        self.signed_in("sammy")
        for _ in range(5):
            self.assertEqual(self.m.login({"user": "sammy", "password": "wrong password!"})[0], 401)
        self.assertEqual(self.m.login({"user": "sammy", "password": "correct horse battery"})[0], 429)
        self.clock.t += mem.FAIL_GAP
        self.assertEqual(self.m.login({"user": "sammy", "password": "correct horse battery"})[0], 200)

    def test_new_password_signs_out_other_browsers(self):
        c1 = self.signed_in("sammy")
        c2 = self.signed_in("sammy", "a different password")
        self.assertIsNone(self.m.session_user(c1))
        self.assertEqual(self.m.session_user(c2), "sammy")

    def test_session_expiry_slides_and_logout(self):
        c = self.signed_in("sammy")
        self.clock.t += mem.SESSION_TTL - 10
        self.assertEqual(self.m.session_user(c), "sammy")            # renewed on use
        self.clock.t += mem.SESSION_TTL - 10
        self.assertEqual(self.m.session_user(c), "sammy")
        self.clock.t += mem.SESSION_TTL + 1
        self.assertIsNone(self.m.session_user(c))
        c = self.signed_in("sammy")
        st, _, gone = self.m.logout(c)
        self.assertIn("Max-Age=0", gone)
        self.assertIsNone(self.m.session_user(c))

    def test_session_cap_per_user(self):
        cookies = []
        self.signed_in("sammy")
        for _ in range(mem.SESSIONS_PER_USER + 2):
            cookies.append(self.m.login({"user": "sammy", "password": "correct horse battery"})[2].split(";")[0])
            self.clock.t += 1
        self.assertEqual(sum(1 for v in self.store.s["sessions"].values() if v[0] == "sammy"), mem.SESSIONS_PER_USER)
        self.assertIsNone(self.m.session_user(cookies[0]))
        self.assertEqual(self.m.session_user(cookies[-1]), "sammy")

    def test_removing_a_member_ends_everything(self):
        c = self.signed_in("sammy")
        self.assertEqual(self.m.push("sammy", {"endpoint": APPLE, "p256dh": P256, "auth": AUTH})[0], 200)
        self.link_token("sammy")
        self.assertEqual(self.app.admin_post("remove", {"user": "sammy"})[0], 303)
        self.assertIsNone(self.m.session_user(c))
        self.assertNotIn("sammy", self.store.s["subs"])
        self.assertFalse(any(v[0] == "sammy" for v in self.store.s["mapstart"].values()))

    def test_renewal_resends_the_cookie(self):
        c = self.signed_in("sammy")
        self.assertEqual(self.m.session(c), ("sammy", None))           # fresh: nothing to resend
        self.clock.t += mem.SESSION_RENEW + 1
        user, cookie = self.m.session(c)
        self.assertEqual(user, "sammy")
        self.assertTrue(cookie.startswith(c + ";") and "Max-Age=7776000" in cookie)

    def test_reused_user_name_cant_read_old_messages(self):
        self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "secret for alex"})
        self.m.send("alex", {"to": "*", "kind": "msg", "text": "family note"})
        self.assertEqual(self.app.admin_post("remove", {"user": "alex"})[0], 303)
        self.member("alex", "Other Alex", self.other)
        self.assertEqual(self.m.messages("alex", "")[1]["messages"], [])
        self.assertEqual(self.m.messages("sammy", "")[1]["messages"], [])
        self.assertEqual(self.store.s["messages"], [])

    def test_removed_while_site_off_then_name_reused(self):
        c = self.signed_in("alex")
        self.assertEqual(self.m.push("alex", {"endpoint": APPLE, "p256dh": P256, "auth": AUTH})[0], 200)
        self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "old"})
        tok = self.link_token("alex")
        self.app.members = None                                         # member site off
        self.assertEqual(self.app.admin_post("remove", {"user": "alex"})[0], 303)
        self.clock.t += 1
        self.member("alex", "Other Alex", self.other)                   # the name is taken again
        self.app.members = self.m
        with self.store.lock:
            self.m.expire()
        self.assertIsNone(self.m.session_user(c))
        self.assertEqual(self.m.start({"token": tok, "password": "correct horse battery"})[0], 404)
        self.assertNotIn("alex", self.store.s["subs"])
        self.assertEqual(self.m.messages("alex", "")[1]["messages"], [])

    def test_removed_while_site_off_drops_queued_pushes(self):
        self.assertEqual(self.m.push("alex", {"endpoint": APPLE, "p256dh": P256, "auth": AUTH})[0], 200)
        self.m.send("sammy", {"to": "alex", "kind": "ping"})
        self.app.members = None
        self.app.admin_post("remove", {"user": "alex"})
        self.assertEqual(os.listdir(self.dir / "outbox"), [])

    def test_stale_session_or_subscription_never_matches_a_new_member(self):
        c = self.signed_in("alex")
        self.assertEqual(self.m.push("alex", {"endpoint": APPLE, "p256dh": P256, "auth": AUTH})[0], 200)
        self.store.s["members"]["alex"]["created"] += 1                 # same name, a different member
        self.assertIsNone(self.m.session_user(c))
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "ping"})[1]["pushed"], 0)

    def test_removal_drops_queued_pushes(self):
        self.assertEqual(self.m.push("alex", {"endpoint": APPLE, "p256dh": P256, "auth": AUTH})[0], 200)
        self.m.send("sammy", {"to": "alex", "kind": "ping"})
        self.assertEqual(len(os.listdir(self.dir / "outbox")), 1)
        self.app.admin_post("remove", {"user": "alex"})
        self.assertEqual(os.listdir(self.dir / "outbox"), [])

    def test_throttle_table_full_of_fresh_failures(self):
        self.signed_in("sammy")
        for i in range(mem.FAILS_MAX):
            self.m._failed("x%05d" % i)
        self.assertTrue(self.m._throttled("sammy"))                     # untracked names wait while it's full
        self.clock.t += mem.FAIL_WINDOW + 1
        self.assertEqual(self.m.login({"user": "sammy", "password": "wrong password!"})[0], 401)
        self.assertIn("sammy", self.m.fails)                            # stale entries made room

    def test_bad_cookies(self):
        for c in ("", "fm=", "fm=short", "fm=" + "A" * 43, "fm=\"bad", "x=1; fm=" + "!" * 30):
            self.assertIsNone(self.m.session_user(c), c)

    def test_setup_page_offers_a_map_link(self):
        code = None
        self.assertEqual(self.app.admin_post("invite", {"family": self.fid, "days": "7", "uses": "5"})[0], 303)
        code = list(self.store.s["invites"])[0]
        st, _, loc = self.app.join_post(code, {"username": "newbie", "display": "New"})
        rid = [k for k, r in self.store.s["requests"].items() if r["username"] == "newbie"][0]
        self.app.admin_post("approve", {"id": rid})
        st, body = self.app.status(loc.rsplit("/", 1)[1], reveal=True)
        tok = re.search(re.escape(MURL) + r"/#start=([A-Za-z0-9_-]+)", body).group(1)
        self.assertEqual(self.m.start({"token": tok, "password": "correct horse battery"})[1]["user"], "newbie")

    def test_admin_page_has_map_link_buttons_only_when_on(self):
        self.assertIn("/admin/maplink", self.app.admin_get("/admin/")[1])
        self.app.members = None
        self.assertNotIn("/admin/maplink", self.app.admin_get("/admin/")[1])
        self.assertEqual(self.app.admin_post("maplink", {"user": "sammy"})[0], 404)


class DataTest(Base):
    def test_last_shows_only_my_family_phones(self):
        st, rows = self.m.last("sammy")
        self.assertEqual(sorted(r["username"] for r in rows), ["alex", "sammy"])
        self.assertTrue(all(r["device"] == "phone" for r in rows))
        st, rows = self.m.last("zed")
        self.assertEqual([r["username"] for r in rows], ["zed"])

    def test_last_when_recorder_fails(self):
        self.m.fetch = lambda p: (_ for _ in ()).throw(OSError("down"))
        self.assertEqual(self.m.last("sammy")[0], 502)

    def test_locations_only_for_family(self):
        q = "user=alex&device=phone&from=2026-12-13T05:00:00&to=2026-12-14T05:00:00&format=json"
        st, data = self.m.locations("sammy", q)
        data.release()
        self.assertEqual((st, json.loads(data.data)), (200, {"data": [{"lat": 1, "lon": 2, "tst": 3}]}))
        for _ in range(6):                                              # slots come back after each answer
            self.m.locations("sammy", q)[1].release()
        import http.client
        def broken(path):
            raise http.client.IncompleteRead(b"{")
        self.m.fetch = broken
        for _ in range(6):                                              # a failing Recorder doesn't leak slots
            self.assertEqual(self.m.locations("sammy", q)[0], 502)
        self.m.fetch = self.rec
        st, data = self.m.locations("sammy", q)
        data.release()
        self.assertEqual(st, 200)
        self.assertEqual(self.rec.calls[-1], "/api/0/locations?user=alex&device=phone&from=2026-12-13T05%3A00%3A00"
                                             "&to=2026-12-14T05%3A00%3A00&format=json")
        n = len(self.rec.calls)
        for bad in ("user=zed&from=2026-12-13T05:00:00&to=2026-12-14T05:00:00",
                    "user=alex&device=tablet&from=2026-12-13T05:00:00&to=2026-12-14T05:00:00",
                    "user=alex&from=2026-12-13&to=2026-12-14T05:00:00",
                    "user=alex&user=sammy&from=2026-12-13T05:00:00&to=2026-12-14T05:00:00",
                    "user=alex&from=2026-12-13T05:00:00&to=2026-12-14T05:00:00%26user%3Dzed",
                    "&".join("k%d=1" % i for i in range(9)),
                    "user=alex&from=2026-02-30T00:00:00&to=2026-03-01T00:00:00"):
            self.assertEqual(self.m.locations("sammy", bad)[0], 404, bad)
        for big in ("user=alex&from=2026-12-01T00:00:00&to=2026-12-14T00:00:00",
                    "user=alex&from=2026-12-14T00:00:00&to=2026-12-13T00:00:00"):
            self.assertEqual(self.m.locations("sammy", big)[0], 400, big)
        self.assertEqual(self.m.messages("sammy", "&".join("k%d=1" % i for i in range(9)))[0], 400)
        self.assertEqual(len(self.rec.calls), n)                     # never reached the Recorder

    def test_families_and_places(self):
        st, f = self.m.families("sammy")
        self.assertEqual([x["user"] for x in f["families"][0]["members"]], ["alex", "sammy"])
        self.assertEqual(len(f["families"]), 1)
        st, p = self.m.places("sammy")
        self.assertEqual((p["units"], p["readonly"], p["settings"]), ("mph", False, False))


class MessageTest(Base):
    def sub(self, user, ep=APPLE):
        self.assertEqual(self.m.push(user, {"endpoint": ep, "p256dh": P256, "auth": AUTH})[0], 200)

    def outbox(self):
        return [json.loads((self.dir / "outbox" / n).read_text()) for n in sorted(os.listdir(self.dir / "outbox"))]

    def test_message_to_one_person_and_push(self):
        self.sub("alex")
        st, r = self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "On my way‮\x07"})
        self.assertEqual((st, r["pushed"]), (200, 1))
        item = self.outbox()[0]
        self.assertEqual((item["endpoint"], item["note"]["title"], item["note"]["body"], item["note"]["url"]),
                         (APPLE, "Sam", "On my way", "/#chat=sammy"))
        self.assertEqual(self.m.messages("alex", "after=0")[1]["messages"][0]["text"], "On my way")
        self.assertEqual(self.m.messages("sammy", "")[1]["messages"][0]["to"], "alex")
        self.assertEqual(self.m.messages("zed", "")[1]["messages"], [])

    def test_family_message_reaches_everyone_but_me(self):
        self.member("kim", "Kim", self.fid)
        self.sub("alex")
        self.sub("kim", APPLE + "x")
        self.sub("sammy", APPLE + "y")
        st, r = self.m.send("sammy", {"to": "*", "kind": "msg", "text": "Dinner at 6"})
        self.assertEqual(r["pushed"], 2)
        self.assertEqual({i["note"]["title"] for i in self.outbox()}, {"Sam to Hunters"})
        self.assertEqual(len(self.m.messages("kim", "")[1]["messages"]), 1)
        self.assertEqual(self.m.messages("zed", "")[1]["messages"], [])

    def test_not_to_other_families_or_myself(self):
        self.assertEqual(self.m.send("sammy", {"to": "zed", "kind": "msg", "text": "hi"})[0], 404)
        self.assertEqual(self.m.send("sammy", {"to": "sammy", "kind": "msg", "text": "hi"})[0], 404)
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "  "})[0], 400)
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "shout", "text": "x"})[0], 400)
        self.assertEqual(self.store.s["messages"], [])

    def test_ping_gap_and_hourly_cap(self):
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "ping"})[0], 200)
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "ping"})[0], 429)
        self.clock.t += mem.PING_GAP
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "ping"})[0], 200)
        for i in range(mem.SEND_PER_HOUR - 2):
            self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "msg", "text": str(i)})[0], 200)
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "x"})[0], 429)
        self.clock.t += 3601
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "x"})[0], 200)

    def test_messages_expire_and_after(self):
        self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "one"})
        self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "two"})
        r = self.m.messages("alex", "after=1")[1]
        self.assertEqual([x["text"] for x in r["messages"]], ["two"])
        self.clock.t += mem.MSG_KEEP + 1
        with self.store.lock:
            self.m.expire()
        self.assertEqual(self.m.messages("alex", "")[1]["messages"], [])

    def test_subscription_rules(self):
        for ep in ("http://web.push.apple.com/x" + "a" * 20, "https://evil.example.com/" + "a" * 20,
                   "https://web.push.apple.com.evil.com/" + "a" * 20, "https://127.0.0.1/" + "a" * 20,
                   "https://web.push.apple.com:8443/" + "a" * 20, "https://user@web.push.apple.com/" + "a" * 20):
            self.assertEqual(self.m.push("sammy", {"endpoint": ep, "p256dh": P256, "auth": AUTH})[0], 400, ep)
        self.assertEqual(self.m.push("sammy", {"endpoint": APPLE, "p256dh": "x", "auth": AUTH})[0], 400)
        for i in range(mem.SUBS_PER_USER + 2):
            self.sub("sammy", APPLE + str(i))
        self.assertEqual(len(self.store.s["subs"]["sammy"]), mem.SUBS_PER_USER)
        self.sub("alex", APPLE + "6")                                  # the same browser moves to another member
        self.assertNotIn(APPLE + "6", [x["endpoint"] for x in self.store.s["subs"]["sammy"]])
        self.assertEqual(self.m.unpush("alex", {"endpoint": APPLE + "6"})[1]["devices"], 0)

    def test_push_off_without_key(self):
        self.m.vapid_public = None
        self.assertEqual(self.m.push("sammy", {"endpoint": APPLE, "p256dh": P256, "auth": AUTH})[0], 404)

    def test_gone_files_drop_subscriptions(self):
        self.sub("alex")
        (self.dir / "gone" / hashlib.sha256(APPLE.encode()).hexdigest()).touch()
        with self.store.lock:
            self.m.expire()
        self.assertEqual(self.store.s["subs"]["alex"], [])
        self.assertEqual(os.listdir(self.dir / "gone"), [])

    def test_outbox_cap(self):
        self.sub("alex")
        for i in range(mem.OUTBOX_MAX):
            (self.dir / "outbox" / ("%d-%012x.json" % (i, i))).write_text("{}")
        self.assertEqual(self.m.send("sammy", {"to": "alex", "kind": "msg", "text": "x"})[1]["pushed"], 0)


class HttpTest(Base):
    def serve(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), mem.make_member_handler(self.m, acc))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_port

    def req(self, port, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h = dict(headers or {})
        if body is not None and not isinstance(body, str):
            body = json.dumps(body)
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read().decode()
        c.close()
        return r.status, dict(r.getheaders()), data

    def test_flow_over_http(self):
        p = self.serve()
        self.assertEqual(self.req(p, "GET", "/m/last")[0], 401)
        tok = self.link_token("sammy")
        st, hdr, _ = self.req(p, "POST", "/m/start", {"token": tok, "password": "correct horse battery"}, SAME)
        self.assertEqual(st, 200)
        cookie = {"Cookie": hdr["Set-Cookie"].split(";")[0]}
        st, _, body = self.req(p, "GET", "/m/last", headers=cookie)
        self.assertEqual(sorted(r["username"] for r in json.loads(body)), ["alex", "sammy"])
        st, _, body = self.req(p, "POST", "/m/send", {"to": "alex", "kind": "msg", "text": "hi"}, dict(SAME, **cookie))
        self.assertEqual(st, 200)
        self.assertEqual(self.req(p, "GET", "/m/nope", headers=cookie)[0], 404)
        self.assertEqual(self.req(p, "GET", "/m/me", headers=cookie)[0], 200)

    def test_posts_need_same_origin_and_json(self):
        p = self.serve()
        c = {"Cookie": self.signed_in("sammy")}
        for h in ({}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            self.assertEqual(self.req(p, "POST", "/m/send", {"to": "alex", "kind": "ping"}, dict(c, **h))[0], 403, h)
        st, _, _ = self.req(p, "POST", "/m/send", "to=alex&kind=ping",
                            dict(c, **SAME, **{"Content-Type": "application/x-www-form-urlencoded"}))
        self.assertEqual(st, 400)
        self.assertEqual(self.req(p, "POST", "/m/send", "[1]", dict(c, **SAME, **{"Content-Type": "application/json"}))[0], 400)
        self.assertEqual(self.store.s["messages"], [])


class PushSenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        (self.dir / "outbox").mkdir()
        (self.dir / "gone").mkdir()
        self.t = 1797046800.0
        self.sent, self.reply = [], 201
        self.s = push.Sender(str(self.dir), self.send, now=lambda: self.t)

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, endpoint, keys, payload, ttl):
        self.sent.append((endpoint, json.loads(payload), ttl))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def item(self, name="1-aaaaaaaaaaaa.json", **kw):
        it = {"v": 1, "t": int(self.t), "ttl": 3600, "endpoint": APPLE, "keys": {"p256dh": P256, "auth": AUTH},
              "note": {"title": "Sam", "body": "hi", "tag": "fm-msg-sammy", "url": "/#chat=sammy"}}
        it.update(kw)
        (self.dir / "outbox" / name).write_text(json.dumps(it))

    def test_sends_and_deletes(self):
        self.item()
        self.s.run_once()
        self.assertEqual(self.sent[0][1]["body"], "hi")
        self.assertEqual(os.listdir(self.dir / "outbox"), [])

    def test_gone_marks_the_subscription(self):
        self.reply = 410
        self.item()
        self.s.run_once()
        self.assertEqual(os.listdir(self.dir / "gone"), [hashlib.sha256(APPLE.encode()).hexdigest()])
        self.assertEqual(os.listdir(self.dir / "outbox"), [])

    def test_retries_with_backoff_then_drops_old(self):
        self.reply = 503
        self.item()
        self.s.run_once()
        self.s.run_once()
        self.assertEqual(len(self.sent), 1)                           # waiting
        self.t += 15
        self.s.run_once()
        self.assertEqual(len(self.sent), 2)
        self.reply = OSError("network")
        self.t += 30
        self.s.run_once()
        self.assertEqual(len(self.sent), 3)
        self.t += 3600
        self.s.run_once()
        self.assertEqual((len(self.sent), os.listdir(self.dir / "outbox")), (3, []))

    def test_odd_entries_dont_stop_the_loop(self):
        (self.dir / "outbox" / "1-aaaaaaaaaaaf.json").mkdir()
        os.mkfifo(self.dir / "outbox" / "1-aaaaaaaaaab0.json")
        self.item("2-aaaaaaaaaaaa.json")
        self.s.run_once()
        self.s.run_once()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(sorted(os.listdir(self.dir / "outbox")), ["1-aaaaaaaaaaaf.json"])

    def test_refuses_bad_items(self):
        self.item("1-aaaaaaaaaaab.json", endpoint="https://127.0.0.1/" + "a" * 30)
        self.item("1-aaaaaaaaaaac.json", note={"title": "x", "body": "y", "tag": "z", "url": "https://evil"})
        self.item("1-aaaaaaaaaaad.json", ttl=10 ** 6)
        self.item("1-aaaaaaaaaab1.json", note={"title": "x", "body": "y", "tag": "z", "url": "/\\evil.com"})
        (self.dir / "outbox" / "1-aaaaaaaaaaae.json").write_text("not json")
        self.item(".tmp-in-progress")                                  # the writer's temporary name: left alone
        self.s.run_once()
        self.assertEqual(self.sent, [])
        self.assertEqual(os.listdir(self.dir / "outbox"), [".tmp-in-progress"])

    def test_permanent_refusal_dropped(self):
        self.reply = 413
        self.item()
        self.s.run_once()
        self.assertEqual(os.listdir(self.dir / "outbox"), [])
        self.assertEqual(os.listdir(self.dir / "gone"), [])

    def test_same_endpoint_rule_as_the_service(self):
        for ep in (APPLE, "https://fcm.googleapis.com/fcm/send/abcdefghijkl", "https://evil.com/" + "a" * 20,
                   "https://updates.push.services.mozilla.com/wpush/v2/abcdef", "http://fcm.googleapis.com/aaaaaaaaaaaaaaa"):
            self.assertEqual(push.endpoint_ok(ep), mem.push_endpoint_ok(ep), ep)
        self.assertEqual(push.PUSH_HOSTS, mem.PUSH_HOSTS)


if __name__ == "__main__":
    sys.exit(unittest.main())

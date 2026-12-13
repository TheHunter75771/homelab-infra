"""Unit tests for files/family_accounts.py (docs/CONTRACTS.md §18.9). Run: python3 -m unittest (from this dir)."""
import base64
import http.client
import importlib.util
import json
import pathlib
import re
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("accounts", HERE.parent / "files" / "family_accounts.py")
acc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acc)
acc.SCRYPT = {"n": 2 ** 4, "r": 8, "p": 1, "dklen": 32}   # fast for tests; the real cost is checked separately

URL = "https://box.example.ts.net:8451/pub"
KEY = "ab" * 32
ADMIN_HDR = {"X-FM-Admin": KEY}


class Clock:
    def __init__(self):
        self.t = 1797046800.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.clock = Clock()
        self.store = acc.Store(str(self.dir / "accounts.json"), str(self.dir / "friends.wanted"), now=self.clock)
        self.app = acc.App(self.store, URL, KEY, now=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def family(self, name="Family"):
        self.assertEqual(self.app.admin_post("family", {"name": name})[0], 303)
        return [k for k, v in self.store.s["families"].items() if v["name"] == name][0]

    def invite(self, fid, days="7", uses="5"):
        self.assertEqual(self.app.admin_post("invite", {"family": fid, "days": days, "uses": uses})[0], 303)
        return [c for c, i in self.store.s["invites"].items() if i["family"] == fid][-1]

    def join(self, code, user="sammy", display="Sam"):
        return self.app.join_post(code, {"username": user, "display": display})

    def approve_flow(self, user="sammy", display="Sam", fid=None):
        fid = fid or self.family()
        code = self.invite(fid)
        st, _, loc = self.join(code, user, display)
        self.assertEqual(st, 303)
        rid = [k for k, r in self.store.s["requests"].items() if r["username"] == user][0]
        self.assertEqual(self.app.admin_post("approve", {"id": rid})[0], 303)
        st, body = self.app.status(loc.rsplit("/", 1)[1], reveal=True)
        self.assertEqual(st, 200)
        link = re.search(r"href='(owntracks:///config\?inline=[^']+)'", body).group(1)
        cfg = json.loads(base64.b64decode(link.split("inline=", 1)[1]))
        return fid, loc, cfg


class JoinTest(Base):
    def test_full_flow_gives_a_working_login(self):
        _, loc, cfg = self.approve_flow()
        self.assertEqual((cfg["_type"], cfg["mode"], cfg["url"], cfg["username"], cfg["deviceId"], cfg["tid"],
                          cfg["auth"]), ("configuration", 3, URL, "sammy", "phone", "SA", True))
        hdr = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(self.app.auth(hdr), (200, "sammy"))
        self.assertEqual(self.app.auth("Basic " + base64.b64encode(b"sammy:wrong").decode())[0], 401)

    def test_setup_link_shown_once_and_password_not_kept(self):
        _, loc, cfg = self.approve_flow()
        st, body = self.app.status(loc.rsplit("/", 1)[1], reveal=True)
        self.assertIn("already opened", body)
        saved = (self.dir / "accounts.json").read_text()
        self.assertNotIn(cfg["password"], saved)

    def test_pending_shows_waiting_and_nothing_else(self):
        fid = self.family()
        st, _, loc = self.join(self.invite(fid))
        st, body = self.app.status(loc.rsplit("/", 1)[1])
        self.assertIn("Waiting", body)
        self.assertNotIn("owntracks://", body)

    def test_denied(self):
        fid = self.family()
        st, _, loc = self.join(self.invite(fid))
        rid = list(self.store.s["requests"])[0]
        self.app.admin_post("deny", {"id": rid})
        self.assertIn("wasn't approved", self.app.status(loc.rsplit("/", 1)[1])[1])
        self.assertNotIn("sammy", self.store.s["members"])

    def test_user_name_rules(self):
        code = self.invite(self.family())
        for bad in ("ab", "1sam", "sam-my", "admin", "x" * 17, "sam my", "säm"):
            st, body, loc = self.join(code, bad)
            self.assertIsNone(loc, bad)
            self.assertIn("won&#x27;t work", body, bad)

    def test_name_taken_by_member_or_pending(self):
        fid, _, _ = self.approve_flow()
        code = self.invite(fid)
        self.assertIn("taken", self.join(code, "sammy")[1])
        self.join(code, "robin")
        self.assertIn("taken", self.join(code, "robin")[1])

    def test_invite_uses_and_expiry(self):
        fid = self.family()
        code = self.invite(fid, uses="1")
        self.assertEqual(self.join(code, "first")[0], 303)
        self.assertEqual(self.join(code, "second")[0], 404)
        code = self.invite(fid, days="1")
        self.clock.t += 86401
        self.assertEqual(self.app.join_get(code)[0], 404)

    def test_unknown_or_malformed_invite(self):
        self.assertEqual(self.app.join_get("x")[0], 404)
        self.assertEqual(self.app.join_get("A" * 22)[0], 404)
        self.assertEqual(self.app.status("../../etc")[0], 404)

    def test_display_name_cleaned_and_escaped(self):
        fid = self.family()
        code = self.invite(fid)
        self.join(code, "sammy", "<b>Sam</b>‮\n")
        r = list(self.store.s["requests"].values())[0]
        self.assertEqual(r["display"], "<b>Sam</b>")
        self.assertNotIn("<b>Sam</b>", self.app.admin_get("/admin/")[1])

    def test_join_rate_limit(self):
        fid = self.family()
        code = self.invite(fid, uses="20")
        for i in range(acc.JOIN_PER_HOUR):
            self.store.s["invites"][code]["uses_left"] = 20
            self.store.s["requests"].clear()
            self.join(code, "user%03d" % i)
        self.store.s["requests"].clear()
        self.assertEqual(self.join(code, "late")[0], 429)

    def test_pending_requests_expire(self):
        code = self.invite(self.family())
        self.join(code)
        self.clock.t += acc.REQUEST_TTL + 1
        self.app.admin_get("/admin/")
        self.assertEqual(self.store.s["requests"], {})


class AuthTest(Base):
    def test_no_lockout_and_no_member_oracle(self):
        _, _, cfg = self.approve_flow()
        bad = "Basic " + base64.b64encode(b"sammy:nope").decode()
        ghost = "Basic " + base64.b64encode(b"ghost:nope").decode()
        for _ in range(50):
            self.assertEqual(self.app.auth(bad)[0], 401)
            self.assertEqual(self.app.auth(ghost)[0], 401)     # same answer for a member and a stranger
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(self.app.auth(good), (200, "sammy"))   # never locked out

    def test_cache_extends_on_use(self):
        _, _, cfg = self.approve_flow()
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(self.app.auth(good)[0], 200)
        calls = []
        real = acc.check_password
        acc.check_password = lambda pw, stored: calls.append(1) or real(pw, stored)
        self.addCleanup(setattr, acc, "check_password", real)
        for _ in range(3):
            self.clock.t += acc.AUTH_CACHE_TTL - 60
            self.assertEqual(self.app.auth(good), (200, "sammy"))
        self.assertEqual(calls, [])                             # still cached three TTLs later

    def test_login_cache_survives_restart(self):
        _, _, cfg = self.approve_flow()
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(self.app.auth(good)[0], 200)
        self.assertNotIn(cfg["password"], (self.dir / "accounts.json").read_text())
        store2 = acc.Store(str(self.dir / "accounts.json"), str(self.dir / "friends.wanted"), now=self.clock)
        app2 = acc.App(store2, URL, KEY, now=self.clock)
        real = acc.check_password
        acc.check_password = lambda *a: self.fail("scrypt after a restart for a known login")
        self.addCleanup(setattr, acc, "check_password", real)
        self.assertEqual(app2.auth(good), (200, "sammy"))
        acc.check_password = real
        app2.admin_post("relink", {"user": "sammy"})
        self.assertEqual(app2.auth(good)[0], 401)
        self.assertEqual(store2.s["logins"], {})

    def test_expire_prunes_logins(self):
        _, _, cfg = self.approve_flow("sammy", "Sam")
        _, _, cfg2 = self.approve_flow("tina", "Tina")
        _, _, cfg3 = self.approve_flow("umar", "Umar")
        for u, c in (("sammy", cfg), ("tina", cfg2), ("umar", cfg3)):
            self.assertEqual(self.app.auth("Basic " + base64.b64encode(("%s:%s" % (u, c["password"])).encode()).decode())[0], 200)
        self.assertEqual(len(self.store.s["logins"]), 3)
        self.store.s["members"]["tina"]["pw"] = "scrypt$x$y"          # hash changed under it
        del self.store.s["members"]["umar"]                          # member gone
        with self.store.lock:
            self.store.expire()
        self.assertEqual([v[0] for v in self.store.s["logins"].values()], ["sammy"])
        self.clock.t += acc.AUTH_CACHE_TTL
        with self.store.lock:
            self.store.expire()                                      # until == now counts as expired
        self.assertEqual(self.store.s["logins"], {})

    def test_one_cache_entry_per_login(self):
        _, _, cfg = self.approve_flow()
        raw = ("sammy:" + cfg["password"]).encode()
        b64 = base64.b64encode(raw).decode()
        self.assertEqual(self.app.auth("Basic " + b64)[0], 200)
        if b64.endswith("="):                                        # same bytes, different spare bits
            alt = b64.rstrip("=")
            last = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
            i = last.index(alt[-1])
            alt = alt[:-1] + last[i ^ 1] + b64[len(alt):]
            if base64.b64decode(alt) == raw:
                self.assertEqual(self.app.auth("Basic " + alt)[0], 200)
        self.assertEqual(len(self.store.s["logins"]), 1)

    def test_waiters_capped_but_real_logins_wait(self):
        _, _, cfg = self.approve_flow()
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        real = acc.check_password
        gate = threading.Event()

        def held(pw, stored):
            gate.wait(5)
            return real(pw, stored)
        acc.check_password = held
        self.addCleanup(setattr, acc, "check_password", real)
        ts = [threading.Thread(target=self.app.auth, args=("Basic " + base64.b64encode(b"g%d:x" % i).decode(),))
              for i in range(acc.HASH_SLOTS)]
        for t in ts:
            t.start()
        threading.Event().wait(0.2)                         # both scrypt slots busy
        out = []
        w = threading.Thread(target=lambda: out.append(self.app.auth(good)))
        w.start()
        threading.Event().wait(0.2)
        gate.set()                                          # the attackers finish: the waiting member gets a slot
        w.join(5)
        for t in ts:
            t.join(5)
        self.assertEqual(out, [(200, "sammy")])

    def test_unknown_names_cost_a_hash_and_leave_no_state(self):
        calls = []
        real = acc.check_password
        acc.check_password = lambda pw, stored: calls.append(stored) or real(pw, stored)
        self.addCleanup(setattr, acc, "check_password", real)
        for i in range(50):
            self.assertEqual(self.app.auth("Basic " + base64.b64encode(b"ghost%d:x" % i).decode())[0], 401)
        self.assertEqual(len(calls), 50)                   # same work as a member: no timing oracle

    def test_parallel_burst_is_bounded(self):
        _, _, cfg = self.approve_flow()
        bad = "Basic " + base64.b64encode(b"sammy:nope").decode()
        live, peak, lock = [0], [0], threading.Lock()
        real = acc.check_password

        def slow(pw, stored):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            try:
                threading.Event().wait(0.05)
                return real(pw, stored)
            finally:
                with lock:
                    live[0] -= 1
        acc.check_password = slow
        self.addCleanup(setattr, acc, "check_password", real)
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.app.auth(bad)[0])) for _ in range(24)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertLessEqual(peak[0], acc.HASH_SLOTS)
        self.assertEqual(len(out), 24)
        self.assertEqual(set(out) - {401, 429}, set())
        self.assertGreater(out.count(429), 0)               # past the waiter cap: refused at once

    def test_garbage_headers(self):
        for h in ("", "Bearer x", "Basic !!!", "Basic " + base64.b64encode(b"nocolon").decode(),
                  "Basic " + base64.b64encode(b"\xff\xfe:x").decode(), "Basic " + base64.b64encode(b"a/b:x").decode()):
            self.assertEqual(self.app.auth(h)[0], 401, h)

    def test_remove_and_relink_end_old_login_at_once(self):
        fid, _, cfg = self.approve_flow()
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(self.app.auth(good)[0], 200)      # now cached
        st, body, _ = self.app.admin_post("relink", {"user": "sammy"})
        self.assertEqual(st, 200)
        self.assertEqual(self.app.auth(good)[0], 401)
        token = re.search(r"/join/s/([A-Za-z0-9_-]+)", body).group(1)
        link = re.search(r"inline=([^']+)'", self.app.status(token, reveal=True)[1]).group(1)
        new = json.loads(base64.b64decode(link))["password"]
        good2 = "Basic " + base64.b64encode(("sammy:" + new).encode()).decode()
        self.assertEqual(self.app.auth(good2)[0], 200)
        self.app.admin_post("remove", {"user": "sammy"})
        self.assertEqual(self.app.auth(good2)[0], 401)


class FriendsTest(Base):
    def test_family_members_see_each_other_only(self):
        a = self.family("A")
        b = self.family("B")
        self.approve_flow("anna", "Anna", a)
        self.approve_flow("andy", "Andy", a)
        self.approve_flow("bert", "Bert", b)
        lines = (self.dir / "friends.wanted").read_text().splitlines()
        self.assertEqual(lines, ['andy-phone ["andy/phone","anna/phone"]',
                                 'anna-phone ["andy/phone","anna/phone"]',
                                 'bert-phone ["bert/phone"]'])
        self.app.admin_post("remove", {"user": "andy"})
        self.assertEqual((self.dir / "friends.wanted").read_text().splitlines(),
                         ['anna-phone ["anna/phone"]', 'bert-phone ["bert/phone"]'])

    def test_state_survives_restart(self):
        fid, _, cfg = self.approve_flow()
        store2 = acc.Store(str(self.dir / "accounts.json"), str(self.dir / "friends.wanted"), now=self.clock)
        app2 = acc.App(store2, URL, KEY, now=self.clock)
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(app2.auth(good), (200, "sammy"))


class AdminTest(Base):
    def test_bad_admin_input(self):
        fid = self.family()
        for action, form in (("invite", {"family": fid, "days": "0", "uses": "1"}),
                             ("invite", {"family": fid, "days": "31", "uses": "1"}),
                             ("invite", {"family": fid, "days": "x", "uses": "1"}),
                             ("invite", {"family": "nope", "days": "1", "uses": "1"}),
                             ("family", {"name": "\n"}), ("approve", {"id": "x"}), ("remove", {"user": "x"}),
                             ("revoke", {"code": "x"}), ("bogus", {})):
            self.assertIn(self.app.admin_post(action, form)[0], (400, 404), (action, form))

    def test_approve_twice_is_refused(self):
        code = self.invite(self.family())
        self.join(code)
        rid = list(self.store.s["requests"])[0]
        self.assertEqual(self.app.admin_post("approve", {"id": rid})[0], 303)
        self.assertEqual(self.app.admin_post("approve", {"id": rid})[0], 404)


class FamilyLookTest(Base):
    """§18.9 + §18.10: family names and colours, families.json for the web map, the join and setup pages."""
    IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
    ANDROID = "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
    DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"

    def test_rename_and_colour(self):
        fid = self.family("Hunters")
        self.assertEqual(self.app.admin_post("rename", {"family": fid, "name": "The Hunters", "color": "3"})[0], 303)
        self.assertEqual((self.store.s["families"][fid]["name"], self.store.s["families"][fid]["color"]),
                         ("The Hunters", 3))
        for form in ({"family": fid, "name": "x", "color": "8"}, {"family": fid, "name": "x", "color": "-1"},
                     {"family": fid, "name": "x", "color": "red"}, {"family": fid, "name": "\n", "color": "1"},
                     {"family": "nope", "name": "x", "color": "1"}):
            self.assertIn(self.app.admin_post("rename", form)[0], (400, 404), form)
        self.assertEqual(self.store.s["families"][fid]["name"], "The Hunters")
        self.assertEqual(self.app.admin_post("family", {"name": "Other", "color": "9"})[0], 400)

    def test_old_family_without_colour_still_renders(self):
        fid = self.family()
        del self.store.s["families"][fid]["color"]
        self.assertEqual(self.app.admin_get("/admin/")[0], 200)
        self.assertEqual(json.loads(self.app.families_json()[1])["families"][0]["color"], acc.FAMILY_COLORS[0])

    def test_families_json(self):
        fid, _, _ = self.approve_flow(display="<b>Sam</b>")
        self.app.admin_post("rename", {"family": fid, "name": "Hunters & co", "color": "2"})
        st, body = self.app.families_json()
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body), {"families": [{"id": fid, "name": "Hunters & co",
                         "color": acc.FAMILY_COLORS[2], "members": [{"user": "sammy", "name": "<b>Sam</b>"}]}]})
        self.assertNotIn("pw", body)

    def test_family_names_escaped_everywhere(self):
        fid = self.family("<script>x</script>")
        code = self.invite(fid)
        for body in (self.app.admin_get("/admin/")[1], self.app.join_get(code)[1]):
            self.assertNotIn("<script>x", body)
            self.assertIn("&lt;script&gt;x", body)

    def test_join_shows_initials_not_names(self):
        fid, _, _ = self.approve_flow(user="kayanna", display="Kayanna")
        body = self.app.join_get(self.invite(fid))[1]
        self.assertIn(">KA<", body)
        self.assertIn("1 person is already here", body)
        self.assertNotIn("Kayanna", body)

    def test_store_links_follow_the_phone(self):
        code = self.invite(self.family())
        ios, android, other = (self.app.join_get(code, ua)[1] for ua in (self.IPHONE, self.ANDROID, self.DESKTOP))
        self.assertIn(acc.APP_STORE, ios)
        self.assertNotIn(acc.PLAY_STORE, ios)
        self.assertIn(acc.PLAY_STORE, android)
        self.assertNotIn(acc.APP_STORE, android)
        self.assertIn(acc.APP_STORE, other)
        self.assertIn(acc.PLAY_STORE, other)

    def test_waiting_page_shows_home_screen_steps_by_phone(self):
        code = self.invite(self.family())
        self.assertIn("Home Screen", self.app.join_get(code, self.IPHONE)[1])
        self.assertNotIn("Home Screen", self.app.join_get(code, self.DESKTOP)[1])
        st, _, loc = self.join(code)
        token = loc.rsplit("/", 1)[1]
        ios, android, other = (self.app.status(token, ua)[1] for ua in (self.IPHONE, self.ANDROID, self.DESKTOP))
        self.assertIn("Add to Home Screen", ios)
        self.assertIn("Share", ios)
        self.assertIn("Add to Home", android)
        self.assertNotIn("Share</b> button", other)

    def test_get_never_spends_the_setup_link(self):
        fid = self.family()
        st, _, loc = self.join(self.invite(fid))
        rid = list(self.store.s["requests"])[0]
        self.app.admin_post("approve", {"id": rid})
        token = loc.rsplit("/", 1)[1]
        for ua in (self.DESKTOP, self.IPHONE, None, "WhatsApp/2.23", "TelegramBot (like TwitterBot)"):
            st, body = self.app.status(token, ua)
            self.assertIn("Show my setup button", body)
            self.assertNotIn("owntracks://", body)
            self.assertIn("deliver", self.store.s["requests"][rid])
        self.assertIn("looks like a computer", self.app.status(token, self.DESKTOP)[1])
        self.assertNotIn("looks like a computer", self.app.status(token, self.IPHONE)[1])
        st, body = self.app.status(token, self.IPHONE, reveal=True)
        self.assertIn("owntracks://", body)
        self.assertIn("Always Allow", body)
        self.assertNotIn("Unrestricted", body)
        self.assertIn("What gets shared", body)
        self.assertNotIn("deliver", self.store.s["requests"][rid])

    def test_rename_without_colour_keeps_it(self):
        fid = self.family()
        self.app.admin_post("rename", {"family": fid, "name": "A", "color": "5"})
        self.assertEqual(self.app.admin_post("rename", {"family": fid, "name": "B"})[0], 303)
        self.assertEqual(self.store.s["families"][fid]["color"], 5)


class PlacesTest(Base):
    """§18.12: saved places and alert settings, kept in accounts.json and mirrored to rules.json for the alerts."""

    def rules(self):
        return json.loads((self.dir / "rules.json").read_text())

    def test_defaults_and_rules_file(self):
        r = self.rules()
        self.assertEqual((r["v"], r["units"], r["speed"], r["battery"], r["places"]), (1, "mph", 0, 15, []))
        self.approve_flow(display="Sam")
        self.assertEqual(self.rules()["names"], {"sammy": "Sam"})
        self.assertNotIn("pw", (self.dir / "rules.json").read_text())

    def test_save_edit_delete_place(self):
        st, body, _ = self.app.admin_post("placesave", {"name": " Home ", "lat": "39.74", "lon": "-104.99", "r": "120",
                                                        "icon": "home"}, True)
        self.assertEqual(st, 200)
        p = json.loads(body)["places"][0]
        self.assertEqual((p["name"], p["lat"], p["lon"], p["r"], p["icon"]), ("Home", 39.74, -104.99, 120, "home"))
        self.assertEqual(self.rules()["places"][0]["id"], p["id"])
        st, body, _ = self.app.admin_post("placesave", {"id": p["id"], "name": "House", "lat": "39.74", "lon": "-104.99",
                                                        "r": "300", "icon": "nope"}, True)
        q = json.loads(body)["places"][0]
        self.assertEqual((q["id"], q["name"], q["r"], q["icon"]), (p["id"], "House", 300, "pin"))
        self.assertEqual(len(self.store.s["places"]), 1)
        self.assertEqual(self.app.admin_post("placedel", {"id": p["id"]}, True)[0], 200)
        self.assertEqual(self.rules()["places"], [])
        st, body, _ = self.app.admin_post("placedel", {"id": p["id"]}, True)
        self.assertEqual(st, 404)
        self.assertIn("error", json.loads(body))

    def test_bad_places_are_refused(self):
        good = {"name": "Work", "lat": "40", "lon": "-105", "r": "100"}
        for k, v in (("name", "  "), ("lat", "91"), ("lat", "nan"), ("lon", "inf"), ("lon", "x"), ("r", "49"),
                     ("r", "2001"), ("r", "1e400"), ("r", "2000.9"), ("lat", "1_0"), ("lon", "１２"), ("lat", "1e1")):
            st, body, _ = self.app.admin_post("placesave", dict(good, **{k: v}), True)
            self.assertEqual(st, 400, (k, v))
        self.assertEqual(self.app.admin_post("placesave", dict(good, id="ffffffffffff"), True)[0], 404)
        self.assertEqual(self.store.s["places"], {})
        for n in range(acc.PLACES_MAX):
            self.assertEqual(self.app.admin_post("placesave", dict(good, name="P%d" % n), True)[0], 200)
        self.assertEqual(self.app.admin_post("placesave", good, True)[0], 400)

    def test_settings(self):
        st, body, _ = self.app.admin_post("settings", {"units": "kmh", "speed": "120", "battery": "20"}, True)
        self.assertEqual((st, json.loads(body)["speed"]), (200, 120))
        self.assertEqual((self.rules()["units"], self.rules()["battery"]), ("kmh", 20))
        self.assertEqual(self.app.admin_post("settings", {"speed": "0"}, True)[0], 200)
        self.assertEqual((self.rules()["speed"], self.rules()["units"]), (0, "kmh"))
        for bad in ({"units": "knots"}, {"speed": "201"}, {"speed": "-1"}, {"battery": "51"}, {"battery": "x"},
                    {"speed": "1_0"}, {"battery": "١٠"}):
            self.assertEqual(self.app.admin_post("settings", bad, True)[0], 400, bad)

    def test_unit_change_keeps_the_real_speed(self):
        self.app.admin_post("settings", {"units": "mph", "speed": "70"}, True)
        # The admin form: the number is in the old unit (hidden speed_units), the unit radio changed.
        self.app.admin_post("settings", {"units": "kmh", "speed": "70", "speed_units": "mph", "battery": "15"}, True)
        self.assertEqual(self.rules()["speed"], 113)
        # The map converts in the field first and says so: no second conversion.
        self.app.admin_post("settings", {"units": "mph", "speed": "70", "speed_units": "mph"}, True)
        self.assertEqual(self.rules()["speed"], 70)
        # Retyping the same number in the new unit on purpose is kept.
        self.app.admin_post("settings", {"units": "kmh", "speed": "70", "speed_units": "kmh"}, True)
        self.assertEqual((self.rules()["units"], self.rules()["speed"]), ("kmh", 70))
        self.assertEqual(self.app.admin_post("settings", {"speed_units": "knots"}, True)[0], 400)
        self.assertIn("name='speed_units' value='kmh'", self.app.admin_get("/admin/")[1])

    def test_admin_page_forms_redirect_and_list(self):
        st, _, loc = self.app.admin_post("placesave", {"name": "<b>Gym</b>", "lat": "40", "lon": "-105", "r": "80"})
        self.assertEqual((st, loc), (303, "/admin/#places"))
        body = self.app.admin_get("/admin/")[1]
        self.assertIn("&lt;b&gt;Gym&lt;/b&gt;", body)
        self.assertIn("160 m across", body)
        st, body, _ = self.app.admin_post("settings", {"speed": "999"})
        self.assertEqual(st, 400)
        self.assertIn("0 to 200", body)

    def test_places_json_keeps_names_out(self):
        self.approve_flow()
        self.assertNotIn("names", json.loads(self.app.places_json()[1]))


class HttpTest(Base):
    """The two listeners over real HTTP: the public one never serves admin paths, the admin one never public ones."""

    def serve(self, admin):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), acc.make_handler(self.app, admin))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_port

    def req(self, port, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        h = dict(headers or {})
        if body is not None:
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
            body = urllib.parse.urlencode(body)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read().decode()
        c.close()
        return r.status, dict(r.getheaders()), data

    def test_split_listeners(self):
        pub, adm = self.serve(False), self.serve(True)
        self.assertEqual(self.req(pub, "GET", "/admin/")[0], 404)
        self.assertEqual(self.req(pub, "POST", "/admin/family", {"name": "x"})[0], 404)
        self.assertEqual(self.req(adm, "GET", "/auth", headers=ADMIN_HDR)[0], 404)
        self.assertEqual(self.req(adm, "GET", "/join/" + "A" * 22, headers=ADMIN_HDR)[0], 404)
        self.assertEqual(self.req(adm, "GET", "/admin/", headers=ADMIN_HDR)[0], 200)

    def test_families_json_over_http(self):
        self.approve_flow()
        pub, adm = self.serve(False), self.serve(True)
        st, hdr, body = self.req(adm, "GET", "/admin/families.json", headers=ADMIN_HDR)
        self.assertEqual((st, hdr["Content-Type"]), (200, "application/json"))
        self.assertEqual(json.loads(body)["families"][0]["members"][0]["user"], "sammy")
        self.assertEqual(self.req(adm, "GET", "/admin/families.json")[0], 403)
        self.assertEqual(self.req(pub, "GET", "/admin/families.json")[0], 404)

    def test_only_post_reveals_the_setup_link(self):
        fid = self.family()
        st, _, loc = self.join(self.invite(fid))
        self.app.admin_post("approve", {"id": list(self.store.s["requests"])[0]})
        pub = self.serve(False)
        desk = {"User-Agent": FamilyLookTest.DESKTOP}
        self.assertNotIn("owntracks://", self.req(pub, "GET", loc, headers=desk)[2])
        self.assertNotIn("owntracks://", self.req(pub, "GET", loc + "?here=1", headers=desk)[2])
        self.assertIn("owntracks://", self.req(pub, "POST", loc, {}, headers=desk)[2])
        self.assertIn("already opened", self.req(pub, "POST", loc, {}, headers=desk)[2])

    def test_places_over_http(self):
        adm = self.serve(True)
        post = dict(ADMIN_HDR, **{"Sec-Fetch-Site": "same-origin", "Accept": "application/json"})
        st, hdr, body = self.req(adm, "POST", "/admin/placesave", {"name": "Home", "lat": "40", "lon": "-105", "r": "100"},
                                 post)
        self.assertEqual((st, hdr["Content-Type"]), (200, "application/json"))
        self.assertEqual(json.loads(body)["places"][0]["name"], "Home")
        st, hdr, body = self.req(adm, "GET", "/admin/places.json", headers=ADMIN_HDR)
        self.assertEqual((st, len(json.loads(body)["places"])), (200, 1))
        self.assertEqual(self.req(adm, "GET", "/admin/places.json")[0], 403)
        st, _, _ = self.req(adm, "POST", "/admin/settings", {"speed": "70"}, dict(post, **{"Sec-Fetch-Site": "same-site"}))
        self.assertEqual(st, 403)                          # the map's POSTs come from its own origin, through Caddy

    def test_admin_needs_the_key(self):
        adm = self.serve(True)
        self.assertEqual(self.req(adm, "GET", "/admin/")[0], 403)
        self.assertEqual(self.req(adm, "GET", "/admin/", headers={"X-FM-Admin": "cd" * 32})[0], 403)
        st, _, _ = self.req(adm, "POST", "/admin/family", {"name": "x"}, {"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(st, 403)
        self.assertEqual(self.store.s["families"], {})

    def test_admin_post_refuses_cross_site(self):
        adm = self.serve(True)
        for h in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {}):
            st, _, _ = self.req(adm, "POST", "/admin/family", {"name": "x"}, dict(ADMIN_HDR, **h))
            self.assertEqual(st, 403, h)                   # a POST without Sec-Fetch-Site is refused too
        st, hdr, _ = self.req(adm, "POST", "/admin/family", {"name": "x"}, dict(ADMIN_HDR, **{"Sec-Fetch-Site": "same-origin"}))
        self.assertEqual((st, hdr["Location"]), (303, "/admin/"))

    def test_auth_over_http_sets_user_header(self):
        _, _, cfg = self.approve_flow()
        pub = self.serve(False)
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        st, hdr, _ = self.req(pub, "GET", "/auth", headers={"Authorization": good})
        self.assertEqual((st, hdr.get("X-FM-User")), (200, "sammy"))
        st, hdr, _ = self.req(pub, "GET", "/auth", headers={"Authorization": "Basic eDp5"})
        self.assertEqual(st, 401)
        self.assertNotIn("X-FM-User", hdr)

    def test_cached_phone_survives_unknown_name_flood(self):
        _, _, cfg = self.approve_flow()
        good = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
        self.assertEqual(self.app.auth(good)[0], 200)
        real = acc.check_password

        def slow(pw, stored):
            threading.Event().wait(0.2)
            return real(pw, stored)
        acc.check_password = slow
        self.addCleanup(setattr, acc, "check_password", real)
        srv = acc.Server(("127.0.0.1", 0), acc.make_handler(self.app, False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        stop = threading.Event()

        def flood(i):
            while not stop.is_set():
                h = "Basic " + base64.b64encode(b"ghost%d:x" % i).decode()
                try:
                    self.req(srv.server_port, "GET", "/auth", headers={"Authorization": h})
                except OSError:
                    pass
        ts = [threading.Thread(target=flood, args=(i,), daemon=True) for i in range(acc.MAX_CONN + 16)]
        for t in ts:
            t.start()
        threading.Event().wait(0.3)
        got = []
        for _ in range(20):
            try:
                got.append(self.req(srv.server_port, "GET", "/auth", headers={"Authorization": good})[0])
            except OSError:
                got.append(0)
        stop.set()
        for t in ts:
            t.join(5)
        self.assertGreaterEqual(got.count(200), 16, got)

    def test_slow_body_is_cut_off(self):
        code = self.invite(self.family())
        pub = self.serve(False)
        import socket
        import time as _t
        s = socket.create_connection(("127.0.0.1", pub), timeout=10)
        s.sendall(("POST /join/%s HTTP/1.0\r\nContent-Type: application/x-www-form-urlencoded\r\n"
                   "Content-Length: 100\r\n\r\n" % code).encode())
        t0 = _t.monotonic()
        import select
        try:
            for _ in range(20):
                s.sendall(b"x")
                if select.select([s], [], [], 0.5)[0]:
                    break                                   # the server answered
        except OSError:
            pass
        data = s.recv(4096)
        s.close()
        self.assertLess(_t.monotonic() - t0, acc.BODY_DEADLINE + 3)
        self.assertIn(b" 400 ", data.split(b"\r\n")[0] + b" ")

    def test_join_over_http_and_headers(self):
        code = self.invite(self.family())
        pub = self.serve(False)
        st, hdr, body = self.req(pub, "GET", "/join/" + code)
        self.assertEqual(st, 200)
        self.assertIn("frame-ancestors 'none'", hdr["Content-Security-Policy"])
        self.assertEqual(hdr["Cache-Control"], "no-store")
        st, hdr, _ = self.req(pub, "POST", "/join/" + code, {"display": "Sam", "username": "sammy"})
        self.assertEqual(st, 303)
        self.assertTrue(hdr["Location"].startswith("/join/s/"))
        self.assertEqual(self.req(pub, "POST", "/join/" + code, None, {"Content-Type": "text/plain"})[0], 400)


class ServerTest(unittest.TestCase):
    def test_connection_cap(self):
        gate = threading.Event()

        class H(acc.BaseHTTPRequestHandler):
            def do_GET(self):
                gate.wait(5)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass
        old = acc.MAX_CONN
        acc.MAX_CONN = 2
        self.addCleanup(setattr, acc, "MAX_CONN", old)
        srv = acc.Server(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        conns = [http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5) for _ in range(3)]
        for c in conns[:2]:
            c.request("GET", "/")
        threading.Event().wait(0.3)
        conns[2].request("GET", "/")
        with self.assertRaises((ConnectionError, http.client.HTTPException, OSError)):
            conns[2].getresponse()
        gate.set()
        self.assertEqual([c.getresponse().status for c in conns[:2]], [204, 204])

    def test_key_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "k"
            p.write_text(KEY + "\n")
            self.assertEqual(acc.read_key(str(p)), KEY)
            p.write_text("short")
            with self.assertRaises(SystemExit):
                acc.read_key(str(p))


class CostTest(unittest.TestCase):
    def test_real_scrypt_cost(self):
        spec2 = importlib.util.spec_from_file_location("acc2", HERE.parent / "files" / "family_accounts.py")
        real = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(real)
        self.assertGreaterEqual(real.SCRYPT["n"], 2 ** 14)
        h = real.hash_password("pw")
        self.assertTrue(real.check_password("pw", h) and not real.check_password("px", h))


if __name__ == "__main__":
    unittest.main()

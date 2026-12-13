"""Family map member site (docs/CONTRACTS.md §18.13): each member's own map login, messages and pings.
Python standard library only. Loaded by family_accounts.py, which passes itself in as `fa` (shared Store, password
hashing, limits) and runs this listener as its third one (--member-port). Reached only through the proxy's member
site, which maps the map page's calls onto these paths:

  POST /m/start      {token, password}   a one-time map link (made on the admin page or the setup page) sets the
                                         member's map password and signs this browser in
  POST /m/login      {user, password}    signs in (the cookie lasts 90 days from its last use)
  POST /m/logout
  GET  /m/me                             who is signed in, their family, the push key
  GET  /m/last                           the Recorder's /api/0/last, only the member's own family
  GET  /m/locations?user&device&from&to  the Recorder's /api/0/locations for one member of the same family
  GET  /m/families  /m/places            the member's own family; saved places and units (read only)
  GET  /m/messages?after=<id>            messages to, from, or to the whole family of the member
  POST /m/send       {to, kind, text}    a message or a ping to one family member or to the family ("*")
  POST /m/push       {endpoint, p256dh, auth}   saves this browser's push subscription
  POST /m/unpush     {endpoint}

Every POST must be JSON and carry Sec-Fetch-Site: same-origin (browsers send it; the cookie is also SameSite=Strict).
A push is a file in <data>/outbox/; the host's family-map-push service sends it and drops subscriptions the push
service says are gone (it writes <data>/gone/<sha256 of the endpoint>).
"""
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler

COOKIE = "fm"
SESSION_TTL = 90 * 86400          # since last use
SESSION_RENEW = 86400             # a session's expiry moves (and is saved) at most once a day
SESSIONS_PER_USER = 10
START_TTL = 7 * 86400
PW_MIN, PW_MAX = 10, 128
FAIL_FREE, FAIL_WINDOW, FAIL_GAP = 5, 900, 60    # after 5 wrong passwords in 15 min: one try a minute
MSG_LEN = 300
MSG_KEEP = 30 * 86400
MSG_MAX = 3000
MSG_PAGE = 200
SEND_PER_HOUR = 60
PING_GAP = 120                    # seconds between pings from one person to another
SUBS_PER_USER = 5
OUTBOX_MAX = 500
PUSH_TTL = 3600
MEMBER_PLACES_MAX = 20                # places one member may add for their family
FAILS_MAX = 10000                 # user names tracked for wrong passwords; when full of fresh entries, new names wait
RANGE_MAX = 26 * 3600             # /m/locations: the page asks for one local day at most (25 h on clock-change days)
RECORDER_MAX = 2 * 1024 * 1024    # bytes read from the Recorder per answer
_RECORDER_SLOTS = threading.BoundedSemaphore(2)
# A location answer holds its slot until it is written to the client, so at most 4 x 2 MB are in memory at once.
_ANSWER_SLOTS = threading.BoundedSemaphore(4)
# Map sign-ins get their own scrypt slot, so a flood here can't hold the phones' (§18.9) slots.
_LOGIN_SLOTS = threading.BoundedSemaphore(1)
_LOGIN_WAITERS = threading.BoundedSemaphore(4)
TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\Z")
B64U_RE = re.compile(r"[A-Za-z0-9_-]+\Z")
# Push services the browsers use. Nothing else is accepted as an endpoint (the sender runs on the host).
PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com")
DEVICE = "phone"


def push_endpoint_ok(endpoint):
    """https, default port, a known push service. Shared with the host sender (family_map_push.py has a copy)."""
    if not isinstance(endpoint, str) or not 20 <= len(endpoint) <= 1024 or endpoint != endpoint.strip():
        return False
    try:
        u = urllib.parse.urlsplit(endpoint)
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or port not in (None, 443) or u.username or u.password or u.fragment or "\\" in endpoint:
        return False
    return any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def _b64u_len(s, n):
    """True when s is unpadded base64url of exactly n bytes."""
    return isinstance(s, str) and len(s) == (4 * n + 2) // 3 and B64U_RE.match(s) is not None


class Raw:
    """A JSON answer passed through as the Recorder sent it; release() frees its answer slot once written."""

    def __init__(self, data, release):
        self.data, self.release = data, release


class MemberApp:
    def __init__(self, fa, store, data_dir, recorder, vapid_public=None, now=time.time, fetch=None):
        self.fa, self.store, self.now = fa, store, now
        self.outbox, self.gone = os.path.join(data_dir, "outbox"), os.path.join(data_dir, "gone")
        for d in (self.outbox, self.gone):
            os.makedirs(d, mode=0o700, exist_ok=True)
        self.recorder = recorder.rstrip("/")
        self.vapid_public = vapid_public
        self.fetch = fetch or self._fetch
        self.fails = {}                     # user -> deque of failure times (memory only)
        self.sends = {}                     # user -> deque of send times
        self.pings = {}                     # (from, to) -> time of the last ping
        s = store.s
        for k in ("sessions", "mapstart", "subs"):
            s.setdefault(k, {})
        s.setdefault("messages", [])
        s.setdefault("msgseq", 0)

    # ---- helpers ----
    def _fetch(self, path):
        req = urllib.request.Request(self.recorder + path, headers={"Accept": "application/json"})
        if not _RECORDER_SLOTS.acquire(timeout=5):
            raise OSError("busy")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:    # the Recorder on the internal network
                raw = r.read(RECORDER_MAX + 1)
                n = r.headers.get("Content-Length")
                if n is not None and n.isdigit() and int(n) != len(raw) and len(raw) <= RECORDER_MAX:
                    raise OSError("short answer")                  # cut off: never passed on as a 200
                return r.status, raw
        finally:
            _RECORDER_SLOTS.release()

    def _same(self, user, created):
        """True while `user` is still the member a session, link or subscription was made for: a user name can be
        removed (also while this site is off) and taken again later by someone else."""
        m = self.store.s["members"].get(user)
        return m is not None and m.get("created") == created

    def mates(self, user):
        """The member's own family, themselves included."""
        m = self.store.s["members"].get(user)
        if not m:
            return set()
        return {u for u, x in self.store.s["members"].items() if x["family"] == m["family"]}

    def session(self, cookie_header):
        """(user, Set-Cookie to send or None). A renewed session also renews the browser's cookie, so the 90 days
        count from the last use on both sides."""
        if not cookie_header or len(cookie_header) > 4096:
            return None, None
        try:
            c = SimpleCookie()
            c.load(cookie_header)
        except CookieError:
            return None, None
        tok = c.get(COOKIE)
        if tok is None or not self.fa.TOKEN_RE.match(tok.value):
            return None, None
        key, now = self.fa.sha(tok.value), self.now()
        with self.store.lock:
            sess = self.store.s["sessions"].get(key)
            if not sess or sess[1] <= now or not self._same(sess[0], sess[2] if len(sess) > 2 else None):
                return None, None
            if sess[1] - now < SESSION_TTL - SESSION_RENEW:
                sess[1] = now + SESSION_TTL
                self.store.save()
                return sess[0], self._cookie(tok.value)
            return sess[0], None

    def session_user(self, cookie_header):
        return self.session(cookie_header)[0]

    @staticmethod
    def _cookie(tok):
        return "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Strict" % (COOKIE, tok, SESSION_TTL)

    def _new_session(self, user):
        """Returns the Set-Cookie value. Caller holds the lock."""
        s, now = self.store.s, self.now()
        mine = sorted((v[1], k) for k, v in s["sessions"].items() if v[0] == user)
        for _, k in mine[:max(0, len(mine) - SESSIONS_PER_USER + 1)]:
            del s["sessions"][k]
        tok = secrets.token_urlsafe(32)
        s["sessions"][self.fa.sha(tok)] = [user, now + SESSION_TTL, s["members"][user].get("created")]
        return self._cookie(tok)

    def drop_user(self, user):
        """A member was removed: their sessions, map links and push subscriptions go. Caller holds the lock."""
        s = self.store.s
        for k in [k for k, v in s["sessions"].items() if v[0] == user]:
            del s["sessions"][k]
        for k in [k for k, v in s["mapstart"].items() if v[0] == user]:
            del s["mapstart"][k]
        # Their messages go too: a user name can be taken again later, by someone in another family.
        s["messages"] = [m for m in s["messages"] if m["from"] != user and m["to"] != user]
        self.fails.pop(user, None)
        self.sends.pop(user, None)
        for k in [k for k in self.pings if user in k]:
            del self.pings[k]
        gone = {x["endpoint"] for x in s["subs"].pop(user, [])}
        self._unqueue(gone)
        drop_places(s, user)

    def _unqueue(self, endpoints):
        """Drops queued pushes to these endpoints (a removed member's devices). Caller holds the lock."""
        self.fa._drop_queued(self.outbox, endpoints)

    def map_link_token(self, user):
        """A new one-time map link for a member (older unused ones stop working). Caller holds the lock and saves."""
        s = self.store.s
        for k in [k for k, v in s["mapstart"].items() if v[0] == user]:
            del s["mapstart"][k]
        tok = secrets.token_urlsafe(24)
        s["mapstart"][self.fa.sha(tok)] = [user, self.now() + START_TTL, s["members"][user].get("created")]
        return tok

    def expire(self):
        """Old sessions, map links and messages. Caller holds the lock; returns True when something changed."""
        s, now, changed = self.store.s, self.now(), False
        for d in (s["sessions"], s["mapstart"]):
            for k in [k for k, v in d.items() if v[1] <= now or not self._same(v[0], v[2] if len(v) > 2 else None)]:
                del d[k]
                changed = True
        keep = [m for m in s["messages"] if m["t"] > now - MSG_KEEP][-MSG_MAX:]
        if len(keep) != len(s["messages"]):
            s["messages"], changed = keep, True
        for u in list(s["subs"]):
            keep = [x for x in s["subs"][u] if self._same(u, x.get("c"))]
            if len(keep) != len(s["subs"][u]):
                self._unqueue({x["endpoint"] for x in s["subs"][u]} - {x["endpoint"] for x in keep})
                changed = True
            if keep:
                s["subs"][u] = keep
            else:
                del s["subs"][u]
        return changed | self.collect_gone()

    def collect_gone(self):
        """Subscriptions the push service said are gone (files from the host sender). Caller holds the lock."""
        try:
            names = os.listdir(self.gone)
        except OSError:
            return False
        if not names:
            return False
        gone = {n for n in names if re.fullmatch(r"[a-f0-9]{64}", n)}
        for subs in self.store.s["subs"].values():
            subs[:] = [x for x in subs if hashlib.sha256(x["endpoint"].encode()).hexdigest() not in gone]
        for n in names:
            try:
                os.unlink(os.path.join(self.gone, n))
            except OSError:
                pass
        return True

    # ---- sign in ----
    def _throttled(self, user):
        q = self.fails.get(user)
        now = self.now()
        if q is None and len(self.fails) >= FAILS_MAX:
            self._prune()
            if len(self.fails) >= FAILS_MAX:
                return True          # a flood of wrong passwords under many names: nobody untracked gets a free guess
        if not q:
            return False
        while q and q[0] < now - FAIL_WINDOW:
            q.popleft()
        return len(q) >= FAIL_FREE and now - q[-1] < FAIL_GAP

    def _prune(self):
        old = self.now() - FAIL_WINDOW
        for k in [k for k, q in self.fails.items() if not q or q[-1] < old]:
            del self.fails[k]

    def _failed(self, user):
        if user not in self.fails and len(self.fails) >= FAILS_MAX:
            self._prune()
        if user not in self.fails and len(self.fails) >= FAILS_MAX:
            return               # every tracked name failed recently: new names wait (see _throttled)
        self.fails.setdefault(user, deque(maxlen=50)).append(self.now())

    def _check(self, pw, stored):
        fa = self.fa
        if not _LOGIN_WAITERS.acquire(blocking=False):
            return None
        try:
            if not _LOGIN_SLOTS.acquire(timeout=fa.HASH_WAIT):
                return None
            try:
                return fa.check_password(pw, stored if stored is not None else fa.dummy_hash())
            finally:
                _LOGIN_SLOTS.release()
        finally:
            _LOGIN_WAITERS.release()

    def login(self, body):
        user, pw = body.get("user"), body.get("password")
        if not isinstance(user, str) or not isinstance(pw, str) or len(pw) > PW_MAX:
            return 400, {"error": "Enter your user name and password."}, None
        user = user.strip().lower()
        if not self.fa.USER_RE.match(user):
            user = "-"
        with self.store.lock:
            if self._throttled(user):
                return 429, {"error": "Too many wrong passwords. Wait a minute and try again."}, None
            m = self.store.s["members"].get(user)
            stored = m.get("mpw") if m else None
        ok = self._check(pw, stored)
        if ok is None:
            return 429, {"error": "Busy. Try again in a moment."}, None
        with self.store.lock:
            m = self.store.s["members"].get(user)
            if not ok or stored is None or not m or m.get("mpw") != stored:
                self._failed(user)
                return 401, {"error": "That user name and password don't match."}, None
            self.fails.pop(user, None)
            cookie = self._new_session(user)
            self.store.save()
            return 200, self._me(user), cookie

    def start(self, body):
        tok, pw = body.get("token"), body.get("password")
        if not isinstance(tok, str) or not self.fa.TOKEN_RE.match(tok):
            return 404, {"error": "This map link isn't valid. Ask for a new one."}, None
        if not isinstance(pw, str) or not PW_MIN <= len(pw) <= PW_MAX:
            return 400, {"error": "Use %d to %d characters." % (PW_MIN, PW_MAX)}, None
        if len(set(pw)) < 4:
            return 400, {"error": "Pick a password that's harder to guess."}, None
        key = self.fa.sha(tok)
        with self.store.lock:
            ent = self.store.s["mapstart"].get(key)
            if not ent or ent[1] <= self.now() or not self._same(ent[0], ent[2] if len(ent) > 2 else None):
                return 404, {"error": "This map link has expired or was already used. Ask for a new one."}, None
        h = self.fa.hash_password(pw)
        with self.store.lock:
            ent = self.store.s["mapstart"].pop(key, None)     # used once, even if two tabs race
            if not ent or ent[1] <= self.now() or not self._same(ent[0], ent[2] if len(ent) > 2 else None):
                return 404, {"error": "This map link has expired or was already used. Ask for a new one."}, None
            user = ent[0]
            self.store.s["members"][user]["mpw"] = h
            for k in [k for k, v in self.store.s["sessions"].items() if v[0] == user]:
                del self.store.s["sessions"][k]          # a new password signs out every other browser
            cookie = self._new_session(user)
            self.store.save()
            return 200, self._me(user), cookie

    def logout(self, cookie_header):
        c = SimpleCookie()
        try:
            c.load(cookie_header or "")
        except CookieError:
            pass
        tok = c.get(COOKIE)
        if tok is not None:
            with self.store.lock:
                if self.store.s["sessions"].pop(self.fa.sha(tok.value), None):
                    self.store.save()
        return 200, {"ok": True}, "%s=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict" % COOKIE

    # ---- reading ----
    def _me(self, user):
        s = self.store.s
        m = s["members"][user]
        f = s["families"].get(m["family"], {"name": "Family"})
        return {"user": user, "name": m["display"], "family": {"id": m["family"], "name": f["name"],
                                                                "color": self.fa.family_color(f)},
                "push": self.vapid_public, "devices": len(s["subs"].get(user, []))}

    def me(self, user):
        with self.store.lock:
            if self.expire():
                self.store.save()
            return 200, self._me(user)

    def families(self, user):
        with self.store.lock:
            s = self.store.s
            m = s["members"][user]
            f = s["families"].get(m["family"], {"name": "Family"})
            mem = sorted(({"user": u, "name": s["members"][u]["display"]} for u in self.mates(user)),
                         key=lambda x: x["name"].lower())
            return 200, {"families": [{"id": m["family"], "name": f["name"], "color": self.fa.family_color(f),
                                       "members": mem}]}

    def _place_visible(self, p, fam):
        """The admin's places are everyone's; a member's place is their family's only (§18.15)."""
        return p.get("family") in (None, fam)

    def places(self, user):
        with self.store.lock:
            st = self.store.s["settings"]
            fam = self.store.s["members"][user]["family"]
            pl = [dict(id=k, mine=p.get("by") == user, **{x: p[x] for x in ("name", "lat", "lon", "r", "icon")})
                  for k, p in sorted(self.store.s["places"].items(), key=lambda kv: kv[1]["name"].lower())
                  if self._place_visible(p, fam)]
            # Alert levels stay the admin's (Noah 2026-12-13); places: anyone adds, each edits only their own.
            return 200, {"v": 1, "units": st["units"], "speed": st["speed"], "battery": st["battery"], "places": pl,
                         "readonly": False, "settings": False}

    def place_save(self, user, body):
        """§18.15 (Noah 2026-12-13: "allow people to add places whenever they want"): a new place for the member's
        family, or an edit of one they made. Answers the member's places.json."""
        form = {k: str(body.get(k, "")) for k in ("id", "name", "lat", "lon", "r", "icon")
                if isinstance(body.get(k, ""), (str, int, float)) and not isinstance(body.get(k), bool)}
        with self.store.lock:
            s = self.store.s
            pid = form.get("id", "")
            if pid:
                p = s["places"].get(pid)
                if p is None or p.get("by") != user:
                    return 404, {"error": "You can only change places you added."}
            place, err = self.fa.parse_place(form)
            if err:
                return 400, {"error": err}
            if not pid:
                if len(s["places"]) >= self.fa.PLACES_MAX:
                    return 400, {"error": "The family has %d places. Delete one first." % self.fa.PLACES_MAX}
                if sum(1 for p in s["places"].values() if p.get("by") == user) >= MEMBER_PLACES_MAX:
                    return 400, {"error": "You've added %d places. Delete one first." % MEMBER_PLACES_MAX}
            place.update(by=user, family=s["members"][user]["family"])
            s["places"][pid or secrets.token_hex(6)] = place
            self.store.save()
            self.store.write_rules()
        return self.places(user)

    def place_delete(self, user, body):
        pid = body.get("id")
        with self.store.lock:
            p = self.store.s["places"].get(pid) if isinstance(pid, str) else None
            if p is None or p.get("by") != user:
                return 404, {"error": "You can only delete places you added."}
            del self.store.s["places"][pid]
            self.store.save()
            self.store.write_rules()
        return self.places(user)

    def last(self, user):
        with self.store.lock:
            mates = self.mates(user)
        try:
            st, raw = self.fetch("/api/0/last")
            rows = json.loads(raw) if st == 200 and len(raw) <= RECORDER_MAX else None
        except Exception:     # OSError, http.client errors, bad JSON: the Recorder didn't answer properly
            rows = None
        if not isinstance(rows, list):
            return 502, {"error": "The map server didn't answer."}
        return 200, [r for r in rows if isinstance(r, dict) and r.get("username") in mates
                     and r.get("device") == DEVICE]

    def locations(self, user, query):
        try:
            q = urllib.parse.parse_qs(query, keep_blank_values=True, max_num_fields=8)
        except ValueError:
            return 404, {"error": "Not found"}
        one = {k: v[0] for k, v in q.items() if len(v) == 1}
        who, frm, to = one.get("user", ""), one.get("from", ""), one.get("to", "")
        with self.store.lock:
            allowed = who in self.mates(user)
        if not allowed or one.get("device", DEVICE) != DEVICE or not TIME_RE.match(frm) or not TIME_RE.match(to):
            return 404, {"error": "Not found"}
        try:
            span = (datetime.strptime(to, "%Y-%m-%dT%H:%M:%S") - datetime.strptime(frm, "%Y-%m-%dT%H:%M:%S")).total_seconds()
        except ValueError:
            return 404, {"error": "Not found"}
        if not 0 < span <= RANGE_MAX:
            return 400, {"error": "Ask for one day at a time."}
        path = "/api/0/locations?" + urllib.parse.urlencode(
            {"user": who, "device": DEVICE, "from": frm, "to": to, "format": "json"})
        if not _ANSWER_SLOTS.acquire(timeout=5):
            return 503, {"error": "Busy. Try again in a moment."}
        handed = False
        try:
            try:
                st, raw = self.fetch(path)
            except Exception:     # OSError, http.client errors (IncompleteRead, BadStatusLine...), anything
                st, raw = 0, b""
            # Passed through as the Recorder sent it (no parse and re-serialise: memory is tight).
            if st != 200 or len(raw) > RECORDER_MAX or raw[:64].lstrip()[:1] != b"{":
                return 502, {"error": "The map server didn't answer."}
            handed = True
            return 200, Raw(raw, _ANSWER_SLOTS.release)
        finally:
            if not handed:
                _ANSWER_SLOTS.release()

    def _visible(self, user, fam, msg):
        """Only messages of the member's own family (a user name freed by a removal can't read old ones)."""
        return msg["fam"] == fam and (msg["from"] == user or msg["to"] == user or msg["to"] == "*")

    def messages(self, user, query):
        try:
            q = urllib.parse.parse_qs(query, max_num_fields=4)
        except ValueError:
            return 400, {"error": "Bad request"}
        after = q.get("after", ["0"])[0]
        after = int(after) if re.fullmatch(r"[0-9]{1,12}", after) else 0
        with self.store.lock:
            s = self.store.s
            fam = s["members"][user]["family"]
            mine = [m for m in s["messages"] if m["id"] > after and self._visible(user, fam, m)][-MSG_PAGE:]
            return 200, {"seq": s["msgseq"], "messages": [
                {k: m[k] for k in ("id", "t", "from", "to", "kind", "text")} for m in mine]}

    # ---- writing ----
    def send(self, user, body):
        to, kind, text = body.get("to"), body.get("kind"), body.get("text", "")
        if kind not in ("msg", "ping") or not isinstance(to, str) or not isinstance(text, str):
            return 400, {"error": "Bad message."}
        text = self.fa.clean_text(text, MSG_LEN) if kind == "msg" else ""
        if kind == "msg" and not text:
            return 400, {"error": "Type a message first."}
        now = self.now()
        with self.store.lock:
            s = self.store.s
            mates = self.mates(user)
            if to == user or (to != "*" and to not in mates):
                return 404, {"error": "That person isn't in your family."}
            q = self.sends.setdefault(user, deque())
            while q and q[0] < now - 3600:
                q.popleft()
            if len(q) >= SEND_PER_HOUR:
                return 429, {"error": "That's a lot of messages. Try again in a while."}
            if kind == "ping":
                last = self.pings.get((user, to), 0)
                if now - last < PING_GAP:
                    return 429, {"error": "You pinged them a moment ago. Give them a minute."}
                self.pings[(user, to)] = now
            q.append(now)
            s["msgseq"] += 1
            msg = {"id": s["msgseq"], "t": int(now), "from": user, "to": to, "fam": s["members"][user]["family"],
                   "kind": kind, "text": text}
            s["messages"].append(msg)
            self.expire()
            sender = s["members"][user]["display"]
            title = sender if to != "*" else "%s to %s" % (sender, s["families"].get(msg["fam"], {"name": "the family"})["name"])
            body_text = text if kind == "msg" else "Pinged you. Open the map to let them know you're okay."
            note = {"title": title[:80], "body": body_text, "tag": "fm-%s-%s" % (kind, user), "url": "/#chat=" + (user if to != "*" else "*")}
            targets = sorted(mates - {user}) if to == "*" else [to]
            queued = sum(self._queue(u, note) for u in targets)
            self.store.save()
            return 200, {"id": msg["id"], "seq": s["msgseq"], "pushed": queued}

    def _queue(self, user, note):
        """Writes one outbox file per subscription. Caller holds the lock."""
        n = 0
        try:
            backlog = len(os.listdir(self.outbox))
        except OSError:
            return 0
        for sub in self.store.s["subs"].get(user, []):
            if not self._same(user, sub.get("c")):
                continue
            if backlog + n >= OUTBOX_MAX:
                break
            item = {"v": 1, "t": int(self.now()), "ttl": PUSH_TTL, "endpoint": sub["endpoint"],
                    "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}, "note": note}
            name = "%d-%s.json" % (int(self.now() * 1000), secrets.token_hex(6))
            self.fa._atomic_write(os.path.join(self.outbox, name), json.dumps(item, ensure_ascii=False))
            n += 1
        return n

    def push(self, user, body):
        ep, p, a = body.get("endpoint"), body.get("p256dh"), body.get("auth")
        if self.vapid_public is None:
            return 404, {"error": "Notifications aren't set up on this server."}
        if not push_endpoint_ok(ep) or not _b64u_len(p, 65) or not _b64u_len(a, 16):
            return 400, {"error": "This browser's notification service isn't supported."}
        with self.store.lock:
            subs = self.store.s["subs"].setdefault(user, [])
            subs[:] = [x for x in subs if x["endpoint"] != ep]
            subs.append({"endpoint": ep, "p256dh": p, "auth": a, "t": int(self.now()),
                         "c": self.store.s["members"][user].get("created")})
            del subs[:-SUBS_PER_USER]
            for other, lst in self.store.s["subs"].items():      # one browser belongs to one member
                if other != user:
                    lst[:] = [x for x in lst if x["endpoint"] != ep]
            self.store.save()
            return 200, {"devices": len(subs)}

    def unpush(self, user, body):
        ep = body.get("endpoint")
        with self.store.lock:
            subs = self.store.s["subs"].get(user, [])
            subs[:] = [x for x in subs if x["endpoint"] != ep]
            self.store.save()
            return 200, {"devices": len(subs)}


def make_member_handler(app, fa):
    class H(BaseHTTPRequestHandler):
        server_version = "family-members"
        sys_version = ""
        timeout = 15

        def log_message(self, *a):   # no request log
            pass

        def _send(self, status, obj, cookie=None):
            cookie = cookie or getattr(self, "renew", None)
            if isinstance(obj, Raw):
                try:
                    return self._write(status, obj.data, cookie)
                finally:
                    obj.release()
            return self._write(status, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(), cookie)

        def _write(self, status, data, cookie):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self):
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return None
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return None
            if not 0 < n <= fa.MAX_BODY:
                return None
            deadline = time.monotonic() + fa.BODY_DEADLINE
            chunks, left = [], n
            while left:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.connection.settimeout(remaining)
                try:
                    b = self.rfile.read1(left)
                except OSError:
                    return None
                if not b:
                    return None
                chunks.append(b)
                left -= len(b)
            self.connection.settimeout(self.timeout)
            try:
                obj = json.loads(b"".join(chunks).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            return obj if isinstance(obj, dict) else None

        def do_GET(self):
            self.renew = None
            u = urllib.parse.urlsplit(self.path)
            if u.path == "/healthz":
                return self._send(200, {"ok": True})
            user, self.renew = app.session(self.headers.get("Cookie", ""))
            if user is None:
                return self._send(401, {"error": "Sign in first."})
            routes = {"/m/me": lambda: app.me(user), "/m/last": lambda: app.last(user),
                      "/m/families": lambda: app.families(user), "/m/places": lambda: app.places(user),
                      "/m/locations": lambda: app.locations(user, u.query),
                      "/m/messages": lambda: app.messages(user, u.query)}
            fn = routes.get(u.path)
            if fn is None:
                return self._send(404, {"error": "Not found"})
            return self._send(*fn())

        def do_POST(self):
            self.renew = None
            path = urllib.parse.urlsplit(self.path).path
            if self.headers.get("Sec-Fetch-Site", "") != "same-origin":
                return self._send(403, {"error": "Forbidden"})
            body = self._json()
            if body is None:
                return self._send(400, {"error": "Bad request"})
            if path == "/m/login":
                return self._send(*app.login(body))
            if path == "/m/start":
                return self._send(*app.start(body))
            if path == "/m/logout":
                return self._send(*app.logout(self.headers.get("Cookie", "")))
            user, self.renew = app.session(self.headers.get("Cookie", ""))
            if user is None:
                return self._send(401, {"error": "Sign in first."})
            routes = {"/m/send": app.send, "/m/push": app.push, "/m/unpush": app.unpush,
                      "/m/placesave": app.place_save, "/m/placedel": app.place_delete}
            fn = routes.get(path)
            if fn is None:
                return self._send(404, {"error": "Not found"})
            return self._send(*fn(user, body))

    return H


def drop_places(state, user):
    """A removed member's places go with them (a user name can be taken again, by someone in another family)."""
    for k in [k for k, p in state.get("places", {}).items() if p.get("by") == user]:
        del state["places"][k]


def vapid_public_from(path):
    """The public half of the push key (65 bytes, base64url), or None when push isn't set up."""
    if not path:
        return None
    try:
        with open(path, encoding="ascii") as fh:
            key = fh.read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return key if _b64u_len(key, 65) else None

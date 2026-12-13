#!/usr/bin/env python3
"""Family map accounts: families, invite links, join requests that Noah approves, and phone logins
(docs/CONTRACTS.md §18.9). Python standard library only.

Two listeners, both on the family map's internal network and reached only through the Caddy proxy:
  * public (--public-port): the phone site.
      GET  /auth                 Caddy forward_auth for POST /pub. 200 + X-FM-User when the Basic login is a member.
      GET  /join/<code>          the invite page: pick a name and a user name.
      POST /join/<code>          files a join request; answers with a private status link.
      GET  /join/s/<token>       the request's status; once approved, the one-tap OwnTracks setup link, shown once.
  * admin (--admin-port): the web map site, behind the admin login, under /admin/.
      families, invites, pending requests (approve / deny), members (remove, new setup link).
State: one JSON file, written atomically. Passwords are stored only as scrypt hashes; a new password is kept in
plain text only until its setup link is first opened (at most 7 days). The friends file (one line per member,
`ocat --load=friends` format: everyone sees themselves and their own family) is rewritten on every member change;
a host unit loads it into the Recorder.
"""
import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import signal
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER_RE = re.compile(r"[a-z][a-z0-9]{2,15}\Z")
RESERVED = frozenset({"admin", "root", "phone", "system", "owntracks", "recorder", "family", "test", "null",
                      "none", "user", "users", "api", "pub", "join", "auth", "friends", "last", "rec", "cards"})
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{22,64}\Z")
ID_RE = re.compile(r"[a-f0-9]{12}\Z")
DEVICE = "phone"
MAX_BODY = 4096
MAX_CONN = 32                # requests handled at once, per listener
INVITE_DAYS_MAX = 30
INVITE_USES_MAX = 20
PENDING_MAX = 50
REQUEST_TTL = 7 * 86400
DELIVERY_TTL = 7 * 86400
JOIN_PER_HOUR = 30
# No per-member failure count or lockout: passwords are made here (144 random bits), so guessing them is hopeless,
# and any lockout would let a stranger shut a member out or tell members from non-members.
AUTH_CACHE_TTL = 7 * 86400   # since last use: a login that worked skips scrypt until its password changes
AUTH_CACHE_MAX = 1000
HASH_SLOTS = 2               # scrypt takes 16 MB: at most this many at once
HASH_WAITERS = 8             # logins allowed to wait for a slot (well under MAX_CONN); more get 429 at once
HASH_WAIT = 2                # seconds a waiting login waits for a slot before 429
BODY_DEADLINE = 5            # seconds for a whole form body to arrive
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32, "maxmem": 64 * 1024 * 1024}


def clean_text(s, limit):
    """One line of printable text: controls, format characters and line breaks removed, spaces collapsed."""
    out = "".join(" " if c.isspace() else c for c in s
                  if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or c in "\t\n\r")
    return " ".join(out.split())[:limit].strip()


def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode("utf-8"), salt=salt, **SCRYPT)
    return "scrypt$%s$%s" % (base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


_HASH_SLOTS = threading.BoundedSemaphore(HASH_SLOTS)
_HASH_WAITERS = threading.BoundedSemaphore(HASH_WAITERS)
_DUMMY = None


def dummy_hash():
    """A real hash to check unknown names against, so they take as long as members (no user name oracle)."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(18))
    return _DUMMY


def check_password(pw, stored):
    try:
        kind, salt, dk = stored.split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(salt), base64.b64decode(dk)
    except ValueError:
        return False
    got = hashlib.scrypt(pw.encode("utf-8"), salt=want[0], **SCRYPT)
    return hmac.compare_digest(got, want[1])


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def tid_for(display):
    letters = [c for c in display if c.isalnum()]
    return ("".join(letters[:2]) or "??").upper()


def setup_link(public_url, user, password, display):
    cfg = {"_type": "configuration", "mode": 3, "url": public_url, "auth": True, "username": user,
           "password": password, "deviceId": DEVICE, "tid": tid_for(display), "monitoring": 1}
    raw = json.dumps(cfg, separators=(",", ":")).encode()
    return "owntracks:///config?inline=" + base64.b64encode(raw).decode()


class Store:
    """The whole state in memory, saved atomically after every change. All access under `lock`."""

    def __init__(self, path, friends_path, now=time.time):
        self.path, self.friends_path, self.now = path, friends_path, now
        self.lock = threading.RLock()
        try:
            with open(path, encoding="utf-8") as fh:
                self.s = json.load(fh)
        except FileNotFoundError:
            self.s = {}
        for k in ("families", "invites", "requests", "members", "logins"):
            self.s.setdefault(k, {})
        self.write_friends()

    def save(self):
        _atomic_write(self.path, json.dumps(self.s, indent=1, sort_keys=True))

    def write_friends(self):
        by_family = {}
        for u, m in self.s["members"].items():
            by_family.setdefault(m["family"], []).append(u)
        lines = []
        for u, m in sorted(self.s["members"].items()):
            mates = sorted(by_family[m["family"]])
            value = json.dumps(["%s/%s" % (x, DEVICE) for x in mates], separators=(",", ":"))  # ocat's dump form
            lines.append("%s-%s %s" % (u, DEVICE, value))
        body = "\n".join(lines) + ("\n" if lines else "")
        try:
            with open(self.friends_path, encoding="utf-8") as fh:
                if fh.read() == body:
                    return
        except FileNotFoundError:
            pass
        _atomic_write(self.friends_path, body)

    def expire(self):
        now = self.now()
        changed = False
        for k, v in list(self.s["logins"].items()):
            m = self.s["members"].get(v[0])
            if v[2] <= now or not m or m["pw"] != v[1]:
                del self.s["logins"][k]
                changed = True
        for code, inv in list(self.s["invites"].items()):
            if inv["expires"] < now or inv["uses_left"] <= 0:
                del self.s["invites"][code]
                changed = True
        for rid, r in list(self.s["requests"].items()):
            if r["status"] == "pending" and r["created"] + REQUEST_TTL < now:
                del self.s["requests"][rid]
                changed = True
            elif r.get("deliver") and r["decided"] + DELIVERY_TTL < now:
                r.pop("deliver")
                changed = True
            elif r["status"] != "pending" and r["decided"] + REQUEST_TTL < now and not r.get("deliver"):
                del self.s["requests"][rid]
                changed = True
        if changed:
            self.save()

    def name_taken(self, user):
        return user in self.s["members"] or any(
            r["username"] == user for r in self.s["requests"].values() if r["status"] == "pending")


def _atomic_write(path, text):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


class Limits:
    """The join rate."""

    def __init__(self, now=time.time):
        self.now = now
        self.lock = threading.Lock()
        self.joins = []

    def _trim(self, times, window):
        cut = self.now() - window
        while times and times[0] < cut:
            times.pop(0)

    def join_allowed(self):
        with self.lock:
            self._trim(self.joins, 3600)
            if len(self.joins) >= JOIN_PER_HOUR:
                return False
            self.joins.append(self.now())
            return True


# One stylesheet, no scripts, no outside fonts or images (the CSP allows inline styles only). The look matches the
# family map's other pages: navy, a bright yellow action colour, teal links.
PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer">
<meta name="color-scheme" content="dark"><meta name="theme-color" content="#0b1433">
<title>%(title)s</title><style>
*{box-sizing:border-box}
body{margin:0;background:#0b1433;color:#eef2ff;font:17px/1.5 -apple-system,"Segoe UI",Roboto,system-ui,sans-serif;
-webkit-text-size-adjust:100%%}
.top{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid #1c2a5c;background:#070d24}
.top b{font-size:17px;letter-spacing:.01em}.top span{color:#aab6e0;font-size:14px;margin-left:auto}
.logo{width:30px;height:30px;flex:none}
main{max-width:560px;margin:0 auto;padding:22px 18px 40px}
main.wide{max-width:980px}
h1{font-size:30px;line-height:1.12;margin:6px 0 12px;font-weight:800;letter-spacing:-.01em}
h2{font-size:19px;margin:28px 0 10px;display:flex;align-items:center;gap:8px}
h2 .n{background:#f7e463;color:#1b1a05;border-radius:99px;font-size:13px;padding:1px 9px}
p{margin:0 0 12px}
label{display:block;margin:16px 0 6px;font-weight:600;font-size:15px}
input,select{font:inherit;font-size:17px;width:100%%;padding:13px 14px;border-radius:12px;border:1px solid #33437f;
background:#131f4a;color:#eef2ff}
input:focus{border-color:#4fc1c6;outline:none;box-shadow:0 0 0 3px rgba(79,193,198,.35)}
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;font:inherit;font-weight:700;
min-height:48px;padding:12px 20px;margin:16px 8px 0 0;border:0;border-radius:12px;background:#f7e463;color:#1b1a05;
text-decoration:none;cursor:pointer}
.full{width:100%%;margin-right:0}.big{min-height:58px;font-size:19px}
button.no{background:#e8452c;color:#fff}button.ghost{background:#24336b;color:#eef2ff}
button.sm{min-height:36px;padding:6px 12px;font-size:14px;margin:6px 6px 0 0}
.muted{color:#aab6e0;font-size:15px}.hint{color:#aab6e0;font-size:14px;margin-top:6px}
.card{background:#131f4a;border:1px solid #24336b;border-radius:16px;padding:16px 18px;margin:12px 0}
.hero{text-align:center;padding:26px 18px}.hero .icon{font-size:44px;line-height:1;margin-bottom:6px}
.err{background:#3a1a2a;border:1px solid #e8452c;border-radius:12px;padding:12px 14px;margin:12px 0}
.ok{border-color:#4fc1c6}
code{word-break:break-all;font-size:14px;background:#0b1433;border:1px solid #24336b;border-radius:8px;padding:2px 7px}
form.inline{display:inline}
.steps{display:flex;gap:6px;margin:4px 0 18px;padding:0;list-style:none;counter-reset:s}
.steps li{flex:1;font-size:12.5px;color:#aab6e0;counter-increment:s;padding-top:10px;border-top:4px solid #24336b}
.steps li.on{color:#eef2ff;border-color:#f7e463}.steps li.done{border-color:#4fc1c6}
.steps li::before{content:counter(s) ". ";font-weight:700}
.row{display:flex;align-items:center;gap:12px;padding:12px 0;border-bottom:1px solid #24336b;flex-wrap:wrap}
.row:last-child{border-bottom:0}.row .grow{flex:1;min-width:140px}
.av{flex:none;width:40px;height:40px;border-radius:50%%;display:grid;place-items:center;font-weight:800;font-size:14px;
color:#fff;background:#3b4fd8}
.av.k{background:#e8452c}.av.y{background:#f7e463;color:#1b1a05}.av.t{background:#4fc1c6;color:#05232a}
.pill{display:inline-block;font-size:12.5px;font-weight:600;border-radius:99px;padding:2px 10px;background:#24336b;
color:#cfd8ff}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%%,300px),1fr));gap:14px}
.two{display:flex;gap:10px}.two>div{flex:1}
details{margin-top:8px}summary{cursor:pointer;color:#4fc1c6;font-weight:600;padding:6px 0}
a{color:#4fc1c6}:focus-visible{outline:3px solid #4fc1c6;outline-offset:2px}
@media(max-width:480px){h1{font-size:26px}button{width:100%%;margin-right:0}button.sm{width:auto}.form-inline-sm button{width:auto}}
</style></head><body><header class="top"><svg class="logo" viewBox="0 0 32 32" aria-hidden="true">
<circle cx="16" cy="16" r="15" fill="#131f4a"/><path d="M16 6a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7z"
fill="#f7e463"/><circle cx="16" cy="13" r="2.8" fill="#0b1433"/></svg><b>Family map</b><span>%(where)s</span></header>
<main class="%(cls)s">%(body)s</main></body></html>"""

STEPS3 = ("Ask to join", "Approval", "Set up the app")


def page(title, body, where="", wide=False):
    return PAGE % {"title": html.escape(title), "body": body, "where": html.escape(where), "cls": "wide" if wide else ""}


def steps(at):
    """The three-step tracker on the join pages; `at` is the current step, 1-3 (4: all done)."""
    return "<ol class='steps' aria-label='Progress'>%s</ol>" % "".join(
        "<li class='%s'%s>%s</li>" % ("done" if i < at else "on" if i == at else "", " aria-current='step'" if i == at
                                       else "", label) for i, label in enumerate(STEPS3, 1))


def initials(name):
    return tid_for(name)


E = html.escape


class App:
    def __init__(self, store, public_url, admin_key, now=time.time):
        self.store, self.public_url, self.now = store, public_url, now
        self.limits = Limits(now)
        self.admin_key = admin_key

    def admin_allowed(self, headers, post):
        """The admin listener answers only Caddy's admin site, which adds the shared key after the admin login (other
        containers on the network don't have it). POSTs must also come from that site's own pages: browsers send
        Sec-Fetch-Site on every POST, and a request without it is refused."""
        if not hmac.compare_digest(headers.get("X-FM-Admin", "").encode(), self.admin_key.encode()):
            return False
        return not post or headers.get("Sec-Fetch-Site", "") == "same-origin"

    # ---- public site ----
    def auth(self, header):
        """Returns (status, user)."""
        if not header or not header.startswith("Basic ") or len(header) > 512:
            return 401, None
        try:
            raw = base64.b64decode(header[6:], validate=True).decode("utf-8")
            user, pw = raw.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return 401, None
        # Keyed on the decoded login, not the header: base64's spare bits give one login several headers.
        key = sha(raw)
        now = self.now()
        with self.store.lock:   # logins that worked: kept in the state (sha256 of user:password), so restarts keep them
            hit = self.store.s["logins"].get(key)
            m = self.store.s["members"].get(hit[0]) if hit else None
            if m and hit[2] > now and hmac.compare_digest(m["pw"], hit[1]):
                hit[2] = now + AUTH_CACHE_TTL   # saved with the next change or the hourly save
                return 200, hit[0]
        with self.store.lock:
            m = self.store.s["members"].get(user) if USER_RE.match(user) else None
            stored = m["pw"] if m else None
        # A few logins may wait briefly for a scrypt slot; past HASH_WAITERS, 429 at once, so a flood can't hold the
        # listener's connection slots.
        if not _HASH_WAITERS.acquire(blocking=False):
            return 429, None
        try:
            if not _HASH_SLOTS.acquire(timeout=HASH_WAIT):
                return 429, None
            try:
                ok = check_password(pw, stored if stored is not None else dummy_hash())
            finally:
                _HASH_SLOTS.release()
        finally:
            _HASH_WAITERS.release()
        if stored is None or not ok:
            return 401, None
        with self.store.lock:
            logins = self.store.s["logins"]
            if len(logins) >= AUTH_CACHE_MAX:
                self.store.expire()
            if len(logins) >= AUTH_CACHE_MAX:
                del logins[min(logins, key=lambda k: logins[k][2])]
            logins[key] = [user, stored, now + AUTH_CACHE_TTL]
            self.store.save()
        return 200, user

    def join_get(self, code):
        with self.store.lock:
            self.store.expire()
            inv = self.store.s["invites"].get(code) if TOKEN_RE.match(code) else None
            fam = self.store.s["families"].get(inv["family"]) if inv else None
        if not fam:
            return 404, page("Invite not found", "<div class='card hero'><div class='icon' aria-hidden='true'>🔗</div>"
                             "<h1>This invite link doesn't work</h1><p class='muted'>It may have expired or been used "
                             "up. Ask for a new one.</p></div>", "Invite")
        return 200, page("Join " + fam["name"], self._join_form(code, fam["name"], "", "", ""), "Invite")

    def _join_form(self, code, fam, err, display, user):
        return (steps(1)
                + "<h1>Join %s</h1>" % E(fam)
                + "<p class='muted'>See each other on a private map that runs on your family's own server. No ads, no "
                  "subscription, and your history is deleted after 30 days.</p>"
                + ("<div class='err' role='alert'>%s</div>" % E(err) if err else "")
                + "<form method='post' action='/join/%s' class='card'>" % E(code)
                + "<label for='display'>Your name</label>"
                  "<input id='display' name='display' maxlength='24' required autocomplete='given-name' "
                  "value='%s'><p class='hint'>What your family sees on the map and in alerts.</p>" % E(display)
                + "<label for='username'>Pick a user name</label>"
                  "<input id='username' name='username' maxlength='16' required autocapitalize='none' "
                  "autocomplete='off' spellcheck='false' pattern='[A-Za-z][A-Za-z0-9]{2,15}' value='%s'>" % E(user)
                + "<p class='hint'>3 to 16 letters or digits, starting with a letter. It becomes your login.</p>"
                  "<button type='submit' class='full big'>Ask to join</button></form>"
                  "<details class='card'><summary>Before you start</summary><p class='muted'>Install the free "
                  "<b>OwnTracks</b> app (and <b>Tailscale</b>, if you were asked to). After you're approved, you get a "
                  "button that sets OwnTracks up in one tap. You never type a server or a password.</p></details>")

    def join_post(self, code, form):
        display = clean_text(form.get("display", ""), 24)
        user = form.get("username", "").strip().lower()
        with self.store.lock:
            self.store.expire()
            inv = self.store.s["invites"].get(code) if TOKEN_RE.match(code) else None
            fam = self.store.s["families"].get(inv["family"]) if inv else None
            if not fam:
                return 404, page("Invite not found", "<div class='card hero'><h1>This invite link doesn't work</h1>"
                                 "<p class='muted'>Ask for a new one.</p></div>", "Invite"), None
            err = None
            if not display:
                err = "Type your name."
            elif not USER_RE.match(user) or user in RESERVED:
                err = "That user name won't work. Use 3 to 16 lowercase letters or digits, starting with a letter."
            elif self.store.name_taken(user):
                err = "That user name is taken. Pick another."
            elif sum(1 for r in self.store.s["requests"].values() if r["status"] == "pending") >= PENDING_MAX:
                err = "Too many requests are waiting. Try again later."
            if err:
                return 200, page("Join " + fam["name"], self._join_form(code, fam["name"], err, display, user),
                                 "Invite"), None
            if not self.limits.join_allowed():
                return 429, page("Slow down", "<div class='card hero'><h1>Too many requests</h1><p class='muted'>Try "
                                 "again in an hour.</p></div>", "Invite"), None
            token = secrets.token_urlsafe(24)
            rid = secrets.token_hex(6)
            now = self.now()
            self.store.s["requests"][rid] = {"family": inv["family"], "username": user, "display": display,
                                             "created": now, "decided": 0, "status": "pending",
                                             "token": sha(token)}
            inv["uses_left"] -= 1
            self.store.save()
        return 303, None, "/join/s/" + token

    def status(self, token):
        if not TOKEN_RE.match(token):
            return 404, page("Not found", "<div class='card hero'><h1>Not found</h1></div>", "Your request")
        th = sha(token)
        with self.store.lock:
            self.store.expire()
            found = [(rid, r) for rid, r in self.store.s["requests"].items() if hmac.compare_digest(r["token"], th)]
            if not found:
                return 404, page("Not found", "<div class='card hero'><div class='icon' aria-hidden='true'>⌛</div>"
                                 "<h1>This link has expired</h1><p class='muted'>Ask for a new invite.</p></div>",
                                 "Your request")
            rid, r = found[0]
            if r["status"] == "pending":
                body = (steps(2) + "<div class='card hero'><div class='icon' aria-hidden='true'>⏳</div>"
                        "<h1>Waiting for approval</h1><p>You asked to join as <b>%s</b>.</p></div>"
                        "<div class='card'><b>Keep this page.</b><p class='muted'>Bookmark it or add it to your home "
                        "screen, and open it again later. It's the only way to get your setup button. Requests that "
                        "aren't answered in 7 days expire.</p></div>" % E(r["username"]))
                return 200, page("Waiting", body, "Your request")
            if r["status"] == "denied":
                return 200, page("Not approved", "<div class='card hero'><h1>Not approved</h1><p class='muted'>Your "
                                 "request wasn't approved. Ask whoever invited you if that's a mistake.</p></div>", "Your request")
            pw = r.pop("deliver", None)
            if pw is None:
                return 200, page("Already used", steps(4) + "<div class='card hero'><div class='icon' "
                                 "aria-hidden='true'>🔒</div><h1>This setup link was already opened</h1>"
                                 "<p class='muted'>For your security it only works once. If your app isn't set up, "
                                 "ask for a new setup link.</p></div>", "Your request")
            m = self.store.s["members"].get(r["username"])
            if m is None:
                self.store.save()
                return 404, page("Not found", "<div class='card hero'><h1>This account was removed</h1></div>",
                                 "Your request")
            link = setup_link(self.public_url, r["username"], pw, m["display"])
            self.store.save()
        body = (steps(3) + "<div class='card hero ok'><div class='icon' aria-hidden='true'>🎉</div>"
                "<h1>You're in, %s</h1><p>Open this page on the phone that will share its location, with OwnTracks "
                "installed, and tap the button.</p><a class='btn full big' href='%s'>Set up OwnTracks</a>"
                "<p class='hint'>It fills in everything: server, user name, password. It works once.</p></div>"
                "<div class='card'><b>After you tap</b><p class='muted'>OwnTracks asks to load the settings: tap "
                "<b>Load</b>. When iPhone asks about location, choose <b>Allow While Using</b>, then <b>Change to "
                "Always Allow</b> so places work with the app closed.</p></div>"
                % (E(m["display"]), E(link)))
        return 200, page("Set up", body, "Your request")

    # ---- admin site ----
    def admin_get(self, path):
        with self.store.lock:
            self.store.expire()
            s = self.store.s
            fams = sorted(s["families"].items(), key=lambda kv: kv[1]["name"].lower())
            pend = sorted(((rid, r) for rid, r in s["requests"].items() if r["status"] == "pending"),
                          key=lambda kv: kv[1]["created"])
            body = ["<h1>Family map accounts</h1>"]
            body.append("<h2>Waiting for you <span class='n'>%d</span></h2>" % len(pend))
            if not pend:
                body.append("<div class='card'><p class='muted' style='margin:0'>No requests right now.</p></div>")
            for rid, r in pend:
                fam = s["families"].get(r["family"], {}).get("name", "?")
                body.append("<div class='card'><div class='row'><span class='av y'>%s</span><div class='grow'>"
                            "<b>%s</b> wants to join <b>%s</b><br><span class='muted'>as <code>%s</code> · %s</span>"
                            "</div></div>"
                            "<form class='inline' method='post' action='/admin/approve'><input type='hidden' "
                            "name='id' value='%s'><button>Approve</button></form>"
                            "<form class='inline' method='post' action='/admin/deny'><input type='hidden' "
                            "name='id' value='%s'><button class='no'>Deny</button></form></div>"
                            % (E(initials(r["display"])), E(r["display"]), E(fam), E(r["username"]),
                               _ago(self.now() - r["created"]), E(rid), E(rid)))
            body.append("<h2>Families</h2><div class='grid'>")
            for fid, f in fams:
                members = sorted((u, m) for u, m in s["members"].items() if m["family"] == fid)
                invites = [(c, i) for c, i in s["invites"].items() if i["family"] == fid]
                body.append("<div class='card'><b style='font-size:19px'>%s</b> <span class='pill'>%d member%s</span>"
                            % (E(f["name"]), len(members), "" if len(members) == 1 else "s"))
                if not members:
                    body.append("<p class='muted'>Nobody yet. Make an invite link below.</p>")
                for n, (u, m) in enumerate(members):
                    body.append("<div class='row'><span class='av%s'>%s</span><div class='grow'>%s<br>"
                                "<code>%s</code></div><div>"
                                "<form class='inline' method='post' action='/admin/relink'><input type='hidden' "
                                "name='user' value='%s'><button class='sm ghost'>New setup link</button></form>"
                                "<form class='inline' method='post' action='/admin/remove'><input type='hidden' "
                                "name='user' value='%s'><button class='sm no'>Remove</button></form></div></div>"
                                % ("" if n % 2 == 0 else " k", E(initials(m["display"])), E(m["display"]), E(u),
                                   E(u), E(u)))
                body.append("<h3 style='font-size:15px;margin:16px 0 4px'>Invite links</h3>")
                if not invites:
                    body.append("<p class='muted'>None active.</p>")
                for c, i in invites:
                    body.append("<div class='row'><div class='grow'><code>%s</code><br><span class='muted'>%d use(s) "
                                "left · until %s</span></div><form class='inline' method='post' "
                                "action='/admin/revoke'><input type='hidden' name='code' value='%s'><button "
                                "class='sm no'>Revoke</button></form></div>"
                                % (E(self.public_base() + "/join/" + c), i["uses_left"],
                                   time.strftime("%b %d", time.localtime(i["expires"])), E(c)))
                body.append("<form method='post' action='/admin/invite'><input type='hidden' name='family' "
                            "value='%s'><div class='two'><div><label for='d-%s'>Days valid</label><input id='d-%s' "
                            "name='days' type='number' min='1' max='%d' value='7'></div><div><label for='u-%s'>Uses"
                            "</label><input id='u-%s' name='uses' type='number' min='1' max='%d' value='5'></div></div>"
                            "<button class='full'>New invite link</button></form></div>"
                            % (E(fid), E(fid), E(fid), INVITE_DAYS_MAX, E(fid), E(fid), INVITE_USES_MAX))
            body.append("</div><h2>New family</h2><form method='post' action='/admin/family' class='card'>"
                        "<label for='fname'>Name</label><input id='fname' name='name' maxlength='32' required "
                        "placeholder='e.g. Grandparents'><p class='hint'>Families don't see each other.</p>"
                        "<button>Create family</button></form>")
        return 200, page("Family map accounts", "".join(body), "Admin", wide=True)

    def public_base(self):
        u = urllib.parse.urlsplit(self.public_url)
        return "%s://%s" % (u.scheme, u.netloc)

    def admin_post(self, action, form):
        """Returns (status, html or None, redirect or None)."""
        now = self.now()
        with self.store.lock:
            s = self.store.s
            if action == "family":
                name = clean_text(form.get("name", ""), 32)
                if not name or len(s["families"]) >= 50:
                    return 400, page("Bad request", "<h1>Give the family a name</h1>"), None
                s["families"][secrets.token_hex(6)] = {"name": name, "created": now}
            elif action == "invite":
                fid = form.get("family", "")
                try:
                    days, uses = int(form.get("days", "")), int(form.get("uses", ""))
                except ValueError:
                    return 400, page("Bad request", "<h1>Days and uses must be numbers</h1>"), None
                if fid not in s["families"] or not 1 <= days <= INVITE_DAYS_MAX or not 1 <= uses <= INVITE_USES_MAX:
                    return 400, page("Bad request", "<h1>Bad invite</h1>"), None
                s["invites"][secrets.token_urlsafe(16)] = {"family": fid, "expires": now + days * 86400,
                                                           "uses_left": uses, "created": now}
            elif action == "revoke":
                if s["invites"].pop(form.get("code", ""), None) is None:
                    return 404, page("Not found", "<h1>No such invite</h1>"), None
            elif action in ("approve", "deny"):
                r = s["requests"].get(form.get("id", ""))
                if not r or r["status"] != "pending":
                    return 404, page("Not found", "<h1>No such request</h1>"), None
                r["decided"] = now
                if action == "deny" or r["family"] not in s["families"] or r["username"] in s["members"]:
                    r["status"] = "denied"
                else:
                    pw = secrets.token_urlsafe(18)
                    s["members"][r["username"]] = {"family": r["family"], "display": r["display"],
                                                   "pw": hash_password(pw), "created": now}
                    r["status"], r["deliver"] = "approved", pw
                    self.store.write_friends()
            elif action == "remove":
                u = form.get("user", "")
                if s["members"].pop(u, None) is None:
                    return 404, page("Not found", "<h1>No such member</h1>"), None
                for r in s["requests"].values():
                    if r["username"] == u:
                        r.pop("deliver", None)
                self._uncache(u)
                self.store.write_friends()
            elif action == "relink":
                u = form.get("user", "")
                m = s["members"].get(u)
                if not m:
                    return 404, page("Not found", "<h1>No such member</h1>"), None
                pw = secrets.token_urlsafe(18)
                m["pw"] = hash_password(pw)
                self._uncache(u)
                for r in s["requests"].values():
                    if r["username"] == u:
                        r.pop("deliver", None)
                token = secrets.token_urlsafe(24)
                s["requests"][secrets.token_hex(6)] = {"family": m["family"], "username": u,
                                                       "display": m["display"], "created": now, "decided": now,
                                                       "status": "approved", "token": sha(token), "deliver": pw}
                self.store.save()
                link = self.public_base() + "/join/s/" + token
                return 200, page("New setup link", "<div class='card hero ok'><h1>New setup link for %s</h1><p>Send "
                                 "this to them. It works "
                                 "once, for 7 days. Their old login stopped working just now.</p><p><code>%s</code></p>"
                                 "<a class='btn' href='/admin/'>Back</a></div>" % (E(m["display"]), E(link)),
                                 "Admin"), None
            else:
                return 404, page("Not found", "<h1>Not found</h1>"), None
            self.store.save()
        return 303, None, "/admin/"

    def _uncache(self, user):
        with self.store.lock:
            for k, v in list(self.store.s["logins"].items()):
                if v[0] == user:
                    del self.store.s["logins"][k]


def _ago(sec):
    sec = int(sec)
    if sec < 3600:
        return "%d min ago" % max(1, sec // 60)
    if sec < 86400:
        return "%d h ago" % (sec // 3600)
    return "%d days ago" % (sec // 86400)


def make_handler(app, admin):
    class H(BaseHTTPRequestHandler):
        server_version = "family-accounts"
        sys_version = ""
        timeout = 15

        def log_message(self, *a):  # no request log: paths hold tokens
            pass

        def _send(self, status, body=None, location=None, headers=()):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'")
            for k, v in headers:
                self.send_header(k, v)
            if location:
                self.send_header("Location", location)
            data = (body or "").encode()
            if body is not None:
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _form(self):
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
                return None
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return None
            if not 0 <= n <= MAX_BODY:
                return None
            # The whole body within BODY_DEADLINE, not just each byte within the socket timeout: a slow upload
            # can't hold one of the listener's MAX_CONN slots for long.
            deadline = time.monotonic() + BODY_DEADLINE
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
            raw = b"".join(chunks).decode("utf-8", "replace")
            out = {}
            for k, v in urllib.parse.parse_qsl(raw, keep_blank_values=True, max_num_fields=8):
                out.setdefault(k, v[:200])
            return out

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if admin and not app.admin_allowed(self.headers, False):
                return self._send(403, page("Forbidden", "<h1>Forbidden</h1>"))
            if admin:
                if path in ("/admin", "/admin/"):
                    return self._send(*app.admin_get(path))
                return self._send(404, page("Not found", "<h1>Not found</h1>"))
            if path == "/auth":
                st, user = app.auth(self.headers.get("Authorization", ""))
                return self._send(st, "" if st == 200 else None, headers=[("X-FM-User", user)] if user else ())
            if path == "/healthz":
                return self._send(200, "")
            m = re.fullmatch(r"/join/s/([^/]+)", path)
            if m:
                return self._send(*app.status(m.group(1)))
            m = re.fullmatch(r"/join/([^/]+)", path)
            if m:
                return self._send(*app.join_get(m.group(1)))
            return self._send(404, page("Not found", "<h1>Not found</h1>"))

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            form = self._form()
            if form is None:
                return self._send(400, page("Bad request", "<h1>Bad request</h1>"))
            if admin:
                if not app.admin_allowed(self.headers, True):
                    return self._send(403, page("Forbidden", "<h1>Forbidden</h1>"))
                m = re.fullmatch(r"/admin/([a-z]+)", path)
                if not m:
                    return self._send(404, page("Not found", "<h1>Not found</h1>"))
                st, body, loc = app.admin_post(m.group(1), form)
                return self._send(st, body, loc)
            m = re.fullmatch(r"/join/([^/]+)", path)
            if m:
                st, body, loc = app.join_post(m.group(1), form)
                return self._send(st, body, loc)
            return self._send(404, page("Not found", "<h1>Not found</h1>"))

    return H


class Server(ThreadingHTTPServer):
    """At most MAX_CONN requests at a time (each also has the handler's 15 s socket timeout); more are closed."""
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *a, **kw):
        self.slots = threading.BoundedSemaphore(MAX_CONN)
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def read_key(path):
    with open(path, encoding="ascii") as fh:
        key = fh.read().strip()
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise SystemExit("family-accounts: the admin key file must hold 64 hex digits")
    return key


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", required=True, help="state directory (accounts.json, friends.wanted)")
    ap.add_argument("--public-url", required=True, help="the phones' https URL ending in /pub")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--public-port", type=int, default=8090)
    ap.add_argument("--admin-port", type=int, default=8091)
    ap.add_argument("--admin-key-file", required=True, help="64 hex digits; Caddy's admin site sends it as X-FM-Admin")
    a = ap.parse_args(argv)
    u = urllib.parse.urlsplit(a.public_url)
    if u.scheme != "https" or not u.hostname or u.path != "/pub" or u.query or u.fragment or u.username:
        ap.error("--public-url must be https://<host>[:port]/pub")
    store = Store(os.path.join(a.data, "accounts.json"), os.path.join(a.data, "friends.wanted"))
    app = App(store, a.public_url, read_key(a.admin_key_file))
    servers = [Server((a.host, a.public_port), make_handler(app, False)),
               Server((a.host, a.admin_port), make_handler(app, True))]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print("family-accounts: listening", file=sys.stderr, flush=True)
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)   # PID 1 in the container: without a handler, docker stop waits and kills
    try:
        while True:
            time.sleep(3600)
            with store.lock:
                store.expire()
                store.save()   # keeps the logins' renewed lifetimes
    except KeyboardInterrupt:
        with store.lock:
            store.save()
        return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Family map accounts: families, invite links, join requests that Noah approves, and phone logins
(docs/CONTRACTS.md §18.9). Python standard library only.

Two listeners, both on the family map's internal network and reached only through the Caddy proxy:
  * public (--public-port): the phone site.
      GET  /auth                 Caddy forward_auth for POST /pub. 200 + X-FM-User when the Basic login is a member.
      GET  /join/<code>          the invite page: pick a name and a user name.
      POST /join/<code>          files a join request; answers with a private status link.
      GET  /join/s/<token>       the request's status; once approved, a button (never the setup link itself).
      POST /join/s/<token>       that button: the one-tap OwnTracks setup link, shown once.
  * admin (--admin-port): the web map site, behind the admin login, under /admin/.
      families (name, colour, rename), invites, pending requests (approve / deny), members (remove, new setup
      link). GET /admin/families.json: each family's name, colour and members' names, for the web map (18.10).
  * member (--member-port, optional): everyone's own map, messages and pings (§18.13, files/family_members.py).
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
import math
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
from http.cookies import CookieError, SimpleCookie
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
# Family colours (index stored per family). The web map and the admin page use the same list.
PLACES_MAX = 50
PLACE_R_MIN, PLACE_R_MAX = 50, 2000          # metres
PLACE_ICONS = ("pin", "home", "work", "school", "shop", "gym", "heart", "star")
UNITS = ("mph", "kmh")
SPEED_MAX = 200                              # in the chosen unit; 0 = speeding alerts off
BATTERY_MAX = 50                             # percent; 0 = low battery alerts off
FAMILY_COLORS = ("#e8452c", "#3b4fd8", "#2a9d8f", "#d1495b", "#7b2cbf", "#b35c00", "#0f8b8d", "#c05299")
APP_STORE = "https://apps.apple.com/app/owntracks/id692424691"
PLAY_STORE = "https://play.google.com/store/apps/details?id=org.owntracks.android"
ADMIN_COOKIE = "fma"           # §18.14: the admin's own session (web map + admin site), never a member's
ADMIN_SESSION_TTL = 90 * 86400  # fixed from sign-in (the check runs inside Caddy's forward_auth, which can't renew)
ADMIN_SESSIONS_MAX = 10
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
        for k in ("families", "invites", "requests", "members", "logins", "places", "admin_sessions"):
            self.s.setdefault(k, {})
        self.s.setdefault("settings", {})
        for k, v in DEFAULT_SETTINGS.items():
            self.s["settings"].setdefault(k, v)
        self.rules_path = os.path.join(os.path.dirname(path) or ".", "rules.json")
        self.write_friends()
        self.write_rules()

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

    def rules(self):
        """What the alerts service needs (docs/CONTRACTS.md §18.12): the saved places, the alert settings and each
        member's chosen name. No passwords, no invites, no requests."""
        st = self.s["settings"]
        return {"v": 1, "units": st["units"], "speed": st["speed"], "battery": st["battery"],
                "places": [dict(id=k, **{f: p[f] for f in ("name", "lat", "lon", "r", "icon")})
                           for k, p in sorted(self.s["places"].items(), key=lambda kv: kv[1]["name"].lower())],
                "names": {u: m["display"] for u, m in sorted(self.s["members"].items())}}

    def write_rules(self):
        body = json.dumps(self.rules(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        try:
            with open(self.rules_path, encoding="utf-8") as fh:
                if fh.read() == body:
                    return
        except FileNotFoundError:
            pass
        _atomic_write(self.rules_path, body)

    def expire(self):
        now = self.now()
        changed = False
        for k, v in list(self.s["admin_sessions"].items()):
            if v[0] <= now:
                del self.s["admin_sessions"][k]
                changed = True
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


DEFAULT_SETTINGS = {"units": "mph", "speed": 0, "battery": 15}
JSON_ACTIONS = ("placesave", "placedel", "settings")
INT_RE = re.compile(r"[0-9]{1,4}\Z")                      # ASCII digits only (int() also takes "1_0" and other scripts)
NUM_RE = re.compile(r"-?[0-9]{1,4}(\.[0-9]{1,12})?\Z")


def parse_place(form):
    """A place form -> (dict, None) or (None, error text)."""
    name = clean_text(form.get("name", ""), 32)
    if not name:
        return None, "Give the place a name."
    raw = [form.get(k, "") for k in ("lat", "lon", "r")]
    if not all(NUM_RE.fullmatch(v) for v in raw) or not INT_RE.fullmatch(raw[2]):
        return None, "Pick a spot on the map." if INT_RE.fullmatch(raw[2]) else "The size must be a whole number of metres."
    lat, lon, r = float(raw[0]), float(raw[1]), int(raw[2])
    if not (math.isfinite(lat) and math.isfinite(lon) and -85 <= lat <= 85 and -180 <= lon <= 180):
        return None, "Pick a spot on the map."
    if not PLACE_R_MIN <= r <= PLACE_R_MAX:
        return None, "The size must be %d to %d m." % (PLACE_R_MIN, PLACE_R_MAX)
    icon = form.get("icon", "pin")
    if icon not in PLACE_ICONS:
        icon = "pin"
    return {"name": name, "lat": round(lat, 6), "lon": round(lon, 6), "r": r, "icon": icon}, None


def parse_settings(form, cur):
    """An alert settings form -> (dict, None) or (None, error text). Missing fields keep their current value."""
    out = dict(cur)
    if "units" in form:
        if form["units"] not in UNITS:
            return None, "Pick mph or km/h."
        out["units"] = form["units"]
    for k, top in (("speed", SPEED_MAX), ("battery", BATTERY_MAX)):
        if k in form:
            v = form[k] or "0"
            if not INT_RE.fullmatch(v):
                return None, "Use whole numbers."
            if not 0 <= int(v) <= top:
                return None, "Use 0 to %d (0 turns it off)." % top
            out[k] = int(v)
    # The form says which unit its number is in (speed_units). When that isn't the unit being saved, the number is
    # converted, so the real speed stays the same: 70 mph saved as km/h becomes 113, not 70.
    su = form.get("speed_units", out["units"])
    if su not in UNITS:
        return None, "Pick mph or km/h."
    if su != out["units"] and out["speed"]:
        f = 1.609344 if out["units"] == "kmh" else 1 / 1.609344
        out["speed"] = min(SPEED_MAX, round(out["speed"] * f))
    return out, None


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
# family map's web view: light and dark from the phone's setting, ink buttons, an orange accent for state only.
PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"><meta name="referrer" content="no-referrer">
<meta name="color-scheme" content="light dark"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="Family map"><meta name="theme-color" content="#f3f5f8" media="(prefers-color-scheme: light)"><meta name="theme-color" content="#0f151d" media="(prefers-color-scheme: dark)">
<title>%(title)s</title><style>
:root{color-scheme:light dark;--ink:#17202b;--sub:#5d6675;--line:#e4e7ec;--solid:#fff;--wash:#f3f5f8;--beacon:#ff5b36;--beacon-ink:#c2381a;
--ok:#1f9d55;--low:#d92d20;--shadow:0 1px 2px rgba(23,32,43,.06),0 10px 30px rgba(23,32,43,.08)}
@media (prefers-color-scheme:dark){:root{--ink:#eef1f5;--sub:#a4adba;--line:#2a3441;--solid:#17202b;--wash:#0f151d;--low:#ff6b5e;--beacon-ink:#ff8a6b;
--shadow:0 1px 2px rgba(0,0,0,.3),0 10px 30px rgba(0,0,0,.35)}}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--wash);color:var(--ink);-webkit-text-size-adjust:100%%;-webkit-font-smoothing:antialiased;
font:17px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI Variable Text","Segoe UI",Roboto,system-ui,sans-serif}
.top{display:flex;align-items:center;gap:10px;max-width:560px;margin:0 auto;padding:16px 20px 0;
padding-top:max(16px,env(safe-area-inset-top))}
.top b{font-size:16px;font-weight:700;letter-spacing:-.01em}.top span{color:var(--sub);font-size:14px;margin-left:auto}
.logo{width:30px;height:30px;flex:none}
.art{display:block;width:100%%;height:auto;border-radius:22px;margin:4px 0 18px;box-shadow:var(--shadow)}
main{max-width:560px;margin:0 auto;padding:18px 20px 48px}
main.wide,.top.wide{max-width:1040px}
h1{font-size:32px;line-height:1.08;margin:4px 0 12px;font-weight:750;letter-spacing:-.025em}
h2{font-size:19px;margin:30px 0 10px;display:flex;align-items:center;gap:8px;letter-spacing:-.01em}
h2 .n{background:#c2381a;color:#fff;border-radius:99px;font-size:13px;padding:1px 9px}
p{margin:0 0 12px}
label{display:block;margin:16px 0 6px;font-weight:600;font-size:15px}
input,select{font:inherit;font-size:17px;width:100%%;height:52px;padding:0 14px;border-radius:14px;border:1px solid var(--line);
background:var(--wash);color:var(--ink)}
input:focus{border-color:var(--ink);outline:none;box-shadow:0 0 0 4px color-mix(in srgb,var(--ink) 12%%,transparent)}
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;font:inherit;font-weight:650;
min-height:48px;padding:10px 20px;margin:16px 8px 0 0;border:0;border-radius:14px;background:var(--ink);color:var(--solid);
text-decoration:none;cursor:pointer}
.full{width:100%%;margin-right:0}.big{min-height:56px;font-size:18px}
button.no{background:color-mix(in srgb,var(--low) 12%%,transparent);color:var(--low)}
button.ghost,.btn.ghost{background:var(--wash);color:var(--ink);border:1px solid var(--line)}
button.sm{min-height:36px;padding:6px 12px;font-size:14px;margin:6px 6px 0 0;border-radius:10px}
.muted{color:var(--sub);font-size:16px}.hint{color:var(--sub);font-size:14px;margin-top:6px}
.card{background:var(--solid);border-radius:22px;padding:20px;margin:14px 0;box-shadow:var(--shadow)}
.hero{text-align:center;padding:30px 22px}.hero .icon{font-size:46px;line-height:1;margin-bottom:8px}
.hero h1{font-size:28px}
.err{background:color-mix(in srgb,var(--low) 10%%,transparent);color:var(--low);border-radius:14px;padding:12px 14px;margin:12px 0;
font-weight:600;font-size:15px}
.ok{box-shadow:0 0 0 2px var(--ok),var(--shadow)}
code{word-break:break-all;font-size:13.5px;background:var(--wash);border-radius:8px;padding:2px 7px;
font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
form.inline{display:inline}
.steps{display:flex;gap:6px;margin:6px 0 18px;padding:0;list-style:none;counter-reset:s}
.steps li{flex:1;font-size:13px;color:var(--sub);counter-increment:s;padding-top:9px;border-top:4px solid var(--line);border-radius:2px}
.steps li.on{color:var(--ink);font-weight:600;border-color:var(--beacon)}.steps li.done{border-color:var(--ok)}
.steps li::before{content:counter(s) ". "}
.row{display:flex;align-items:center;gap:12px;padding:12px 0;border-bottom:1px solid var(--line);flex-wrap:wrap}
.row:last-child{border-bottom:0}.row .grow{flex:1;min-width:140px}
.av{flex:none;width:44px;height:44px;border-radius:50%%;display:grid;place-items:center;font-weight:750;font-size:14px;
color:#fff;background:#3b4fd8}
.av.y{background:var(--beacon)}
.pill{display:inline-block;font-size:13px;font-weight:600;border-radius:99px;padding:2px 10px;background:var(--wash);color:var(--sub)}
.unit{display:inline-flex;align-items:center;gap:6px;margin-right:16px;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%%,320px),1fr));gap:16px}
.two{display:flex;gap:10px}.two>div{flex:1}
details{margin-top:8px}summary{cursor:pointer;color:var(--ink);font-weight:600;padding:6px 0}
a{color:inherit}:focus-visible{outline:3px solid var(--beacon);outline-offset:2px}
.famhd{display:flex;align-items:center;gap:8px;color:var(--sub);font-size:15px;font-weight:600}
.fdot{width:12px;height:12px;border-radius:50%%}
.faces{display:flex;align-items:center;margin:2px 0 14px}.faces .av{width:36px;height:36px;font-size:12px;
border:3px solid var(--wash);margin-right:-9px}.faces .av.more{background:var(--sub)}.faces .muted{margin-left:18px;font-size:15px}
h2.c{font-size:18px;margin:0 0 6px}h3{font-size:15px;margin:14px 0 4px}
.os{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:10px 0;
border-top:1px solid var(--line)}.os:first-of-type{border-top:0}.btn.store{margin:0;min-height:46px;font-size:15px}
ol.todo{margin:6px 0 4px;padding-left:22px}ol.todo li{margin:8px 0}
ul.facts{margin:6px 0 8px;padding-left:20px}ul.facts li{margin:8px 0}
.pulse{width:46px;height:46px;margin:0 auto 12px;border-radius:50%%;background:var(--beacon);
animation:p 1.8s ease-in-out infinite}@keyframes p{0%%,100%%{box-shadow:0 0 0 0 color-mix(in srgb,var(--beacon) 45%%,transparent)}
70%%{box-shadow:0 0 0 18px transparent}}@media(prefers-reduced-motion:reduce){.pulse{animation:none}}
.warn{background:color-mix(in srgb,#e0a100 14%%,transparent);border-radius:14px;padding:12px 14px;font-size:15px}
.famtop{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.card.fam{position:relative;overflow:hidden;padding-top:24px}.card.fam::before{content:"";position:absolute;left:0;right:0;
top:0;height:6px;background:var(--fc)}
fieldset.sw{border:0;padding:0;margin:14px 0 0;display:flex;gap:8px;flex-wrap:wrap}
fieldset.sw legend{font-weight:600;font-size:15px;margin-bottom:6px;padding:0}
.swc{width:34px;height:34px;border-radius:50%%;margin:0;cursor:pointer;position:relative;box-shadow:inset 0 0 0 2px rgba(0,0,0,.08)}
.swc:has(input:checked){box-shadow:0 0 0 3px var(--solid),0 0 0 5px var(--ink)}
.swc input{position:absolute;opacity:0;width:100%%;height:100%%;margin:0;cursor:pointer}
.swc:has(input:focus-visible){outline:3px solid var(--beacon);outline-offset:4px}
.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
/* gold: the action to take, the step you're on, what's live (same meaning as on the map) */
:root{--gold:#ffb340;--gold2:#ff7a2f;--gold-ink:#1d1104;--gold-grad:linear-gradient(135deg,var(--gold),var(--gold2));
--gold-glow:0 4px 14px rgba(255,122,47,.3)}
button:not(.no):not(.ghost):not(.sm),.btn:not(.ghost):not(.store){background:var(--gold-grad);color:var(--gold-ink);box-shadow:var(--gold-glow)}
button.sm:not(.no):not(.ghost){background:var(--ink);color:var(--solid)}
button:hover,.btn:hover{filter:brightness(1.05)}
button.ghost:hover,.btn.ghost:hover{border-color:var(--gold);filter:none}
.steps li.on{border-color:var(--gold2)}
.pulse{background:var(--gold-grad);animation:pg 1.8s ease-in-out infinite}@keyframes pg{0%%,100%%{box-shadow:0 0 0 0 rgba(255,179,64,.5)}
70%%{box-shadow:0 0 0 18px transparent}}@media(prefers-reduced-motion:reduce){.pulse{animation:none}}
.card.hero{position:relative;overflow:hidden}.card.hero::before{content:"";position:absolute;left:0;right:0;top:0;height:5px;
background:var(--gold-grad)}
.card.fam:hover{box-shadow:var(--shadow),0 0 0 1.5px var(--gold)}
:focus-visible,.swc:has(input:focus-visible){outline-color:#9a5200}
@media(prefers-color-scheme:dark){:focus-visible,.swc:has(input:focus-visible){outline-color:var(--gold2)}}
@media(max-width:480px){h1{font-size:28px}button{width:100%%;margin-right:0}button.sm{width:auto}}
</style></head><body><header class="top %(cls)s"><svg class="logo" viewBox="0 0 32 32" aria-hidden="true">
<circle cx="16" cy="16" r="15" fill="#17202b"/><path d="M16 6a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7z"
fill="url(#lg)"/><circle cx="16" cy="13" r="2.8" fill="#17202b"/><defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#ffc04d"/><stop offset="1" stop-color="#ff6a2b"/></linearGradient></defs></svg><b>Family map</b><span>%(where)s</span></header>
<main class="%(cls)s">%(art)s%(body)s</main></body></html>"""

# The join page's picture: a small street map with three people on it (inline SVG: the pages' CSP loads no images).
ART = """<svg class="art" viewBox="0 0 520 210" role="img" aria-label="A street map with three people on it">
<rect width="520" height="210" fill="#e9ece4"/><path d="M0 150 C120 130 200 175 300 150 S460 120 520 135" stroke="#bcd6ea"
stroke-width="22" fill="none"/><rect x="330" y="20" width="120" height="70" rx="10" fill="#cfe3c4"/>
<rect x="40" y="30" width="90" height="60" rx="10" fill="#cfe3c4"/>
<g stroke="#fff" stroke-width="10" fill="none" stroke-linecap="round"><path d="M0 105H520M160 0V210M290 0V210M420 0V210"/>
<path d="M0 30 L520 60" stroke-width="7"/><path d="M220 0 L250 210" stroke="#f4d68a" stroke-width="9"/></g>
<g font-family="-apple-system,Segoe UI,Roboto,sans-serif" font-weight="700" font-size="16" text-anchor="middle" fill="#fff">
<g transform="translate(160 92)"><circle r="24" fill="#e8452c" stroke="#fff" stroke-width="4"/><text y="6">KA</text></g>
<g transform="translate(300 60)"><circle r="24" fill="#3b4fd8" stroke="#fff" stroke-width="4"/><text y="6">NO</text></g>
<g transform="translate(410 128)"><circle r="24" fill="#2a9d8f" stroke="#fff" stroke-width="4"/><text y="6">MO</text></g>
</g></svg>"""

STEPS3 = ("Ask to join", "Approval", "Set up the app")


def page(title, body, where="", wide=False, art=False):
    return PAGE % {"title": html.escape(title), "body": body, "where": html.escape(where), "cls": "wide" if wide else "",
                   "art": ART if art else ""}


def steps(at):
    """The three-step tracker on the join pages; `at` is the current step, 1-3 (4: all done)."""
    return "<ol class='steps' aria-label='Progress'>%s</ol>" % "".join(
        "<li class='%s'%s>%s</li>" % ("done" if i < at else "on" if i == at else "", " aria-current='step'" if i == at
                                       else "", label) for i, label in enumerate(STEPS3, 1))


def initials(name):
    return tid_for(name)


def family_color(f):
    c = f.get("color", 0)
    return FAMILY_COLORS[c] if isinstance(c, int) and 0 <= c < len(FAMILY_COLORS) else FAMILY_COLORS[0]


def swatches(prefix, current):
    """Colour radio buttons for a family form."""
    cur = current if isinstance(current, int) and 0 <= current < len(FAMILY_COLORS) else 0
    return ("<fieldset class='sw'><legend>Colour on the map</legend>%s</fieldset>" % "".join(
        "<label class='swc' for='%s-%d' style='background:%s'><input type='radio' id='%s-%d' name='color' value='%d'%s>"
        "<span class='vh'>Colour %d</span></label>" % (prefix, i, c, prefix, i, i, " checked" if i == cur else "", i + 1)
        for i, c in enumerate(FAMILY_COLORS)))


def form_color(form):
    try:
        c = int(form.get("color", "0"))
    except ValueError:
        return None
    return c if 0 <= c < len(FAMILY_COLORS) else None


def device_kind(ua):
    """'ios', 'android', 'desktop', or None when the browser didn't say (then nothing is held back)."""
    if not ua:
        return None
    if "iPhone" in ua or "iPad" in ua or "iPod" in ua:
        return "ios"
    if "Android" in ua:
        return "android"
    if "Mobi" in ua:
        return None
    # Only a clear desktop browser counts (an iPad asking for desktop sites says Macintosh: it can still insist).
    if any(t in ua for t in ("Windows NT", "Macintosh", "X11", "CrOS")):
        return "desktop"
    return None


def keep_steps(kind):
    """How to save the waiting page where the person will find it again: the Home Screen on an iPhone."""
    if kind == "ios":
        return ("<p><b>Add it to your Home Screen:</b></p><ol><li>Tap the <b>Share</b> button at the bottom of "
                "Safari (the square with an arrow).</li><li>Scroll down and tap <b>Add to Home Screen</b>, then "
                "<b>Add</b>.</li></ol><p class='muted'>Then open it from the Family map icon.</p>")
    if kind == "android":
        return ("<p><b>Add it to your Home Screen:</b> tap the <b>⋮</b> menu in Chrome, then <b>Add to Home "
                "screen</b>.</p>")
    return "<p class='muted'>Bookmark it, or open the link on your phone and add it to the Home Screen.</p>"


def install_steps(kind):
    """The 'get the app' card, for the visitor's kind of phone (both when we can't tell)."""
    ios = ("<div class='os'><b>iPhone</b><a class='btn store' href='%s' rel='noreferrer'>Get OwnTracks on the App "
           "Store</a></div>" % APP_STORE)
    android = ("<div class='os'><b>Android</b><a class='btn store' href='%s' rel='noreferrer'>Get OwnTracks on "
               "Google Play</a></div>" % PLAY_STORE)
    both = ios + android if kind not in ("ios", "android") else ios if kind == "ios" else android
    return ("<div class='card'><h2 class='c'>Get the app first</h2><p class='muted'>OwnTracks is free, has no ads "
            "and no account. Install it now; you'll set it up with one tap after you're approved.</p>%s</div>" % both)


def import_steps(kind):
    """Newer OwnTracks for iPhone refuses a setup link ("URI or file configuration not allowed") until the user allows
    it (Noah 2026-12-13: "turn on allow import in settings -> remote control")."""
    if kind == "android":
        return ""
    return ("<div class='card'><h2 class='c'>Before you tap: allow the setup</h2><ol class='todo'>"
            "<li>Open <b>OwnTracks</b>%s.</li><li>Go to <b>Settings</b>, then <b>Remote control</b>.</li>"
            "<li>Turn on <b>Allow import</b>.</li><li>Come back here and tap the button.</li></ol>"
            "<p class='hint'>Without it OwnTracks says the setup is \u201cnot allowed\u201d and nothing gets filled in. "
            "You can turn it off again once you're set up.</p></div>" % (" on your iPhone" if kind != "ios" else ""))


def permission_steps(kind):
    ios = ("<li>Tap <b>Load</b> when OwnTracks asks to load the settings.</li>"
           "<li>Location: choose <b>Allow While Using App</b>, then <b>Change to Always Allow</b> when asked.</li>"
           "<li>In Settings, OwnTracks: keep <b>Precise Location</b> on and <b>Background App Refresh</b> on.</li>"
           "<li>Open OwnTracks once a day or so; iPhone may pause apps you never open.</li>")
    android = ("<li>Tap <b>Import</b> (or <b>Load</b>) when OwnTracks asks to load the settings.</li>"
               "<li>Location: choose <b>While using the app</b>, then in the next screen <b>Allow all the time</b>."
               "</li><li>Allow notifications (OwnTracks keeps one quiet notification so Android doesn't stop it).</li>"
               "<li>Battery: set OwnTracks to <b>Unrestricted</b> (Settings, Apps, OwnTracks, Battery).</li>")
    if kind == "ios":
        lists = "<ol class='todo'>%s</ol>" % ios
    elif kind == "android":
        lists = "<ol class='todo'>%s</ol>" % android
    else:
        lists = ("<h3>iPhone</h3><ol class='todo'>%s</ol><h3>Android</h3><ol class='todo'>%s</ol>" % (ios, android))
    return "<div class='card'><h2 class='c'>After you tap</h2>%s</div>" % lists


def shared_card(family_name):
    return ("<div class='card'><h2 class='c'>What gets shared</h2><ul class='facts'>"
            "<li><b>Where your phone is</b>, while OwnTracks runs, with your battery level.</li>"
            "<li><b>Who sees it:</b> the people in %s, and the family map's admin.</li>"
            "<li><b>How long:</b> 30 days of history, then it's deleted for good.</li>"
            "<li><b>Where it goes:</b> only your family's own server. No company, no ads, nothing sold.</li>"
            "</ul><p class='hint'>You can stop any time: turn OwnTracks off or delete it.</p></div>" % E(family_name))


E = html.escape


class App:
    def __init__(self, store, public_url, admin_key, now=time.time, admin_epoch=""):
        self.store, self.public_url, self.now = store, public_url, now
        self.limits = Limits(now)
        self.admin_key = admin_key
        self.admin_epoch = admin_epoch   # §18.14: a fingerprint of the admin password; a new password ends sessions
        self.members, self.member_url = None, None    # §18.13, set by main() when the member site is on

    def admin_allowed(self, headers, post):
        """The admin listener answers only Caddy's admin site, which adds the shared key after the admin login (other
        containers on the network don't have it). POSTs must also come from that site's own pages: browsers send
        Sec-Fetch-Site on every POST, and a request without it is refused."""
        if not hmac.compare_digest(headers.get("X-FM-Admin", "").encode(), self.admin_key.encode()):
            return False
        return not post or headers.get("Sec-Fetch-Site", "") == "same-origin"

    # ---- §18.14 admin sessions (reached only through Caddy, which adds the admin key) ----
    def _admin_token(self, cookie_header):
        if not cookie_header or len(cookie_header) > 4096:
            return None
        try:
            c = SimpleCookie()
            c.load(cookie_header)
        except CookieError:
            return None
        tok = c.get(ADMIN_COOKIE)
        return tok.value if tok is not None and TOKEN_RE.match(tok.value) else None

    def admin_session_new(self):
        """After Caddy's admin password check (/fm-signin): a new session, oldest dropped past the cap. Returns the
        Set-Cookie value."""
        tok, now = secrets.token_urlsafe(32), self.now()
        with self.store.lock:
            d = self.store.s["admin_sessions"]
            for _, k in sorted((v[0], k) for k, v in d.items())[:max(0, len(d) - ADMIN_SESSIONS_MAX + 1)]:
                del d[k]
            d[sha(tok)] = [now + ADMIN_SESSION_TTL, self.admin_epoch]
            self.store.save()
        return "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Strict" % (ADMIN_COOKIE, tok, ADMIN_SESSION_TTL)

    def admin_session_ok(self, cookie_header):
        tok = self._admin_token(cookie_header)
        if tok is None:
            return False
        with self.store.lock:
            v = self.store.s["admin_sessions"].get(sha(tok))
            return bool(v) and v[0] > self.now() and hmac.compare_digest(v[1], self.admin_epoch)

    def admin_session_end(self, cookie_header, everywhere):
        tok = self._admin_token(cookie_header)
        with self.store.lock:
            d = self.store.s["admin_sessions"]
            if everywhere and tok and sha(tok) in d:
                d.clear()
            elif tok:
                d.pop(sha(tok), None)
            self.store.save()
        return "%s=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict" % ADMIN_COOKIE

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

    def join_get(self, code, ua=None):
        with self.store.lock:
            self.store.expire()
            inv = self.store.s["invites"].get(code) if TOKEN_RE.match(code) else None
            fam = self.store.s["families"].get(inv["family"]) if inv else None
            ini = self._family_initials(inv["family"]) if fam else []
        if not fam:
            return 404, page("Invite not found", "<div class='card hero'><div class='icon' aria-hidden='true'>🔗</div>"
                             "<h1>This invite link doesn't work</h1><p class='muted'>It may have expired or been used "
                             "up. Ask for a new one.</p></div>", "Invite")
        return 200, page("Join " + fam["name"], self._join_form(code, fam, ini, "", "", "", device_kind(ua)),
                         "Invite", art=True)

    def _family_initials(self, fid):
        """Initials only (no names): an invite link can be passed on, so it doesn't list who is in the family."""
        return sorted(initials(m["display"]) for m in self.store.s["members"].values() if m["family"] == fid)

    def _join_form(self, code, fam, ini, err, display, user, kind=None):
        color = family_color(fam)
        faces = "".join("<span class='av' style='background:%s'>%s</span>" % (FAMILY_COLORS[i % len(FAMILY_COLORS)],
                                                                          E(x)) for i, x in enumerate(ini[:6]))
        more = "<span class='av more'>+%d</span>" % (len(ini) - 6) if len(ini) > 6 else ""
        who = ("%d %s already here" % (len(ini), "person is" if len(ini) == 1 else "people are")) if ini else \
            "You'll be one of the first here"
        return (steps(1)
                + "<div class='famhd'><span class='fdot' style='background:%s'></span><span>You're invited to"
                  "</span></div><h1>Join %s</h1>" % (color, E(fam["name"]))
                + "<div class='faces'>%s%s<span class='muted'>%s</span></div>" % (faces, more, who)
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
                  "<button type='submit' class='full big'>Ask to join</button>"
                  "<p class='hint'>Next you'll get a page to keep%s.</p></form>"
                % (" on your Home Screen. It shows how" if kind == "ios" else "")
                + install_steps(kind)
                + "<details class='card'><summary>How this works</summary><ol class='todo'><li>You ask to join "
                  "here.</li><li>The family's admin approves you. You'll get a private page to check.</li><li>That "
                  "page gives you a button that sets OwnTracks up in one tap. You never type a server or a password."
                  "</li></ol><p class='hint'>If you were asked to install <b>Tailscale</b> too, do that first.</p>"
                  "</details>")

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
                err = "That user name won't work. Use 3 to 16 letters or digits, starting with a letter."
            elif self.store.name_taken(user):
                err = "That user name is taken. Pick another."
            elif sum(1 for r in self.store.s["requests"].values() if r["status"] == "pending") >= PENDING_MAX:
                err = "Too many requests are waiting. Try again later."
            if err:
                return 200, page("Join " + fam["name"], self._join_form(
                    code, fam, self._family_initials(inv["family"]), err, display, user), "Invite"), None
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

    def status(self, token, ua=None, reveal=False):
        """GET shows the request's state; once approved, a button. Only the button's POST (reveal) spends the
        one-time setup link, so a link preview, a crawler or a computer that opens the page doesn't."""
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
            kind = device_kind(ua)
            fam = self.store.s["families"].get(r["family"], {"name": "your family"})
            if r["status"] == "pending":
                left = max(1, int((r["created"] + REQUEST_TTL - self.now()) // 86400))
                body = (steps(2) + "<div class='card hero'><div class='pulse' aria-hidden='true'></div>"
                        "<h1>Waiting for approval</h1><p>You asked to join <b>%s</b> as <b>%s</b>, %s.</p>"
                        "<a class='btn ghost' href='/join/s/%s'>Check again</a></div>"
                        "<div class='card keep'><b>Keep this page.</b><p class='muted'>It's the only way to get your "
                        "setup button, so open it again later. This request expires in %d day%s if nobody answers "
                        "it.</p>%s</div>"
                        % (E(fam["name"]), E(r["display"]), _ago(self.now() - r["created"]), E(token), left,
                           "" if left == 1 else "s", keep_steps(kind))
                        + install_steps(kind))
                return 200, page("Waiting", body, "Your request")
            if r["status"] == "denied":
                return 200, page("Not approved", "<div class='card hero'><h1>Not approved</h1><p class='muted'>Your "
                                 "request wasn't approved. Ask whoever invited you if that's a mistake.</p></div>", "Your request")
            if r.get("deliver") and not reveal:
                warn = ("<p class='warn'>This looks like a computer. Press the button on the phone that will share "
                        "its location: the setup button works once.</p>" if kind == "desktop" else "")
                body = (steps(3) + "<div class='card hero ok'><div class='icon' aria-hidden='true'>✅</div>"
                        "<h1>You're approved, %s</h1><p>Welcome to <b>%s</b>. On the phone that will share its "
                        "location, with OwnTracks installed, press the button.</p>%s<form method='post' "
                        "action='/join/s/%s'><button class='full big'>Show my setup button</button></form>"
                        "<p class='hint'>For your security the setup button is shown once.</p></div>"
                        % (E(r["display"]), E(fam["name"]), warn, E(token)) + import_steps(kind) + install_steps(kind))
                return 200, page("Approved", body, "Your request")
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
            map_card = ""
            if self.members:
                map_card = ("<div class='card'><h2 class='c'>See everyone on the map</h2><p class='muted'>Open the "
                            "family map on this phone, pick a password, then add it to your Home Screen. That's "
                            "where messages and pings show up.</p><a class='btn full' href='%s'>Open the family map"
                            "</a><p class='hint'>This link works once, for 7 days.</p></div>"
                            % E(self.map_link(r["username"])))
            self.store.save()
        body = (steps(3) + import_steps(kind) + "<div class='card hero ok'><div class='icon' aria-hidden='true'>🎉</div>"
                "<h1>You're in, %s</h1><p>Welcome to <b>%s</b>. With OwnTracks installed, tap the button on this "
                "phone.</p><a class='btn full big' href='%s'>Set up OwnTracks</a>"
                "<p class='hint'>It fills in everything: server, user name, password. This page shows it once, so "
                "tap it now.</p></div>"
                % (E(m["display"]), E(fam["name"]), E(link))
                + permission_steps(kind)
                + "<div class='card'><h2 class='c'>Check it works</h2><p class='muted'>In OwnTracks, tap the upload "
                  "button to send your location now. Within a minute your family shows up in the app's friends "
                  "(Android: contacts) list.</p></div>"
                + shared_card(fam["name"]) + map_card)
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
                body.append("<div class='card fam' style='--fc:%s'><div class='famtop'><b "
                            "style='font-size:19px'>%s</b> <span class='pill'>%d member%s</span></div>"
                            % (family_color(f), E(f["name"]), len(members), "" if len(members) == 1 else "s"))
                body.append("<details><summary>Rename or change colour</summary><form method='post' "
                            "action='/admin/rename'><input type='hidden' name='family' value='%s'><label "
                            "for='n-%s'>Name</label><input id='n-%s' name='name' maxlength='32' required value='%s'>"
                            "%s<button class='sm'>Save</button></form></details>"
                            % (E(fid), E(fid), E(fid), E(f["name"]), swatches("c-" + fid, f.get("color", 0))))
                if not members:
                    body.append("<p class='muted'>Nobody yet. Make an invite link below.</p>")
                for n, (u, m) in enumerate(members):
                    body.append("<div class='row'><span class='av' style='background:%s'>%s</span><div class='grow'>%s<br>"
                                "<code>%s</code></div><div>"
                                "<form class='inline' method='post' action='/admin/relink'><input type='hidden' "
                                "name='user' value='%s'><button class='sm ghost'>New setup link</button></form>"
                                "%s<form class='inline' method='post' action='/admin/remove'><input type='hidden' "
                                "name='user' value='%s'><button class='sm no'>Remove</button></form></div></div>"
                                % (FAMILY_COLORS[n % len(FAMILY_COLORS)], E(initials(m["display"])), E(m["display"]), E(u),
                                   E(u), ("<form class='inline' method='post' action='/admin/maplink'><input "
                                          "type='hidden' name='user' value='%s'><button class='sm ghost'>Map link"
                                          "</button></form>" % E(u)) if self.members else "", E(u)))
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
                        "placeholder='e.g. Grandparents'>%s<p class='hint'>Families don't see each other. Name them "
                        "anything: The Hunters, Grandparents, Road trip.</p>"
                        "<button>Create family</button></form>" % swatches("c-new", len(fams) % len(FAMILY_COLORS)))
            body.append(self._places_admin())
            # §18.14: this browser stays signed in for 90 days; sign out here (one browser, or all of them).
            body.append("<h2>Signed in</h2><div class='card'><p class='hint'>This browser stays signed in for 90 days "
                        "(the web map too). Sign out on a phone or computer other people use.</p>"
                        "<form method='post' action='/fm-signout' class='inline'><button>Sign out</button></form> "
                        "<form method='post' action='/fm-signout' class='inline'><input type='hidden' name='all' "
                        "value='1'><button class='ghost'>Sign out everywhere</button></form></div>")
        return 200, page("Family map accounts", "".join(body), "Admin", wide=True)

    def _places_admin(self):
        """The places and alert settings on the admin page (§18.12). Places are drawn on the web map; here they can be
        checked and deleted."""
        s = self.store.s
        st = s["settings"]
        unit = "mph" if st["units"] == "mph" else "km/h"
        out = ["<h2 id='places'>Places and alerts</h2><div class='grid'><div class='card'><div class='famtop'><b "
               "style='font-size:19px'>Saved places</b> <span class='pill'>%d</span></div>" % len(s["places"])]
        if not s["places"]:
            out.append("<p class='muted'>None yet. On the map, open <b>Places</b> and tap <b>Add a place</b>.</p>")
        for pid, p in sorted(s["places"].items(), key=lambda kv: kv[1]["name"].lower()):
            out.append("<div class='row'><div class='grow'><b>%s</b><br><span class='muted'>%d m across</span></div>"
                       "<form class='inline' method='post' action='/admin/placedel'><input type='hidden' name='id' "
                       "value='%s'><button class='sm no'>Delete</button></form></div>"
                       % (E(p["name"]), p["r"] * 2, E(pid)))
        out.append("<p class='hint'>You get an alert when someone who has alerts on arrives at or leaves a place."
                   "</p></div>")
        out.append("<form method='post' action='/admin/settings' class='card'><div class='famtop'><b "
                   "style='font-size:19px'>Alerts</b></div>"
                   "<fieldset class='sw'><legend>Speed in</legend>%s</fieldset>"
                   "<input type='hidden' name='speed_units' value='%s'>"
                   "<label for='speed'>Speeding alert above (%s)</label><input id='speed' name='speed' type='number' "
                   "min='0' max='%d' value='%d'><p class='hint'>0 turns it off. One alert per drive. Type the number in %s, the unit saved now; if "
                   "you pick the other unit, it is converted.</p>"
                   "<label for='battery'>Low battery alert at (%%)</label><input id='battery' name='battery' "
                   "type='number' min='0' max='%d' value='%d'><p class='hint'>0 turns it off. Not while charging."
                   "</p><button>Save alerts</button></form></div>"
                   % ("".join("<label class='unit'><input type='radio' name='units' value='%s'%s> %s</label>"
                              % (u, " checked" if st["units"] == u else "", "mph" if u == "mph" else "km/h")
                              for u in UNITS), st["units"], unit, SPEED_MAX, st["speed"], unit, BATTERY_MAX,
                      st["battery"]))
        return "".join(out)

    def families_json(self):
        """For the web map (behind the same admin login): each family's name, colour and members' names."""
        with self.store.lock:
            s = self.store.s
            out = []
            for fid, f in sorted(s["families"].items(), key=lambda kv: kv[1]["name"].lower()):
                out.append({"id": fid, "name": f["name"], "color": family_color(f),
                            "members": [{"user": u, "name": m["display"]}
                                        for u, m in sorted(s["members"].items()) if m["family"] == fid]})
        return 200, json.dumps({"families": out}, separators=(",", ":"))

    def public_base(self):
        u = urllib.parse.urlsplit(self.public_url)
        return "%s://%s" % (u.scheme, u.netloc)

    def places_json(self):
        """For the web map (same admin login): saved places and alert settings (§18.12)."""
        with self.store.lock:
            r = self.store.rules()
        r.pop("names")
        return 200, json.dumps(r, ensure_ascii=False, separators=(",", ":"))

    def admin_post(self, action, form, want_json=False):
        """Returns (status, html or None, redirect or None). The place and settings actions answer the web map with
        JSON (status, places.json or {"error"}, None) when it asks for JSON."""
        now = self.now()
        if action in JSON_ACTIONS:
            st, err = self._places_post(action, form)
            if want_json:
                return (200, self.places_json()[1], None) if st == 200 else \
                    (st, json.dumps({"error": err}), None)
            if st != 200:
                return st, page("Not saved", "<div class='card hero'><h1>%s</h1><a class='btn' href='/admin/'>Back"
                                "</a></div>" % E(err), "Admin"), None
            return 303, None, "/admin/#places"
        with self.store.lock:
            s = self.store.s
            if action == "family":
                name, color = clean_text(form.get("name", ""), 32), form_color(form)
                if not name or color is None or len(s["families"]) >= 50:
                    return 400, page("Bad request", "<h1>Give the family a name</h1>"), None
                s["families"][secrets.token_hex(6)] = {"name": name, "color": color, "created": now}
            elif action == "rename":
                f = s["families"].get(form.get("family", ""))
                name = clean_text(form.get("name", ""), 32)
                color = form_color(form) if "color" in form else (f or {}).get("color", 0)
                if not f:
                    return 404, page("Not found", "<h1>No such family</h1>"), None
                if not name or color is None:
                    return 400, page("Bad request", "<h1>Give the family a name</h1>"), None
                f["name"], f["color"] = name, color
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
                if self.members:
                    self.members.drop_user(u)
                else:   # the member site is off: its state is still kept (§18.13), so clear this user's part of it
                    for k in ("sessions", "mapstart"):
                        for key in [key for key, v in s.get(k, {}).items() if v[0] == u]:
                            del s[k][key]
                    _drop_queued(os.path.join(os.path.dirname(self.store.path) or ".", "outbox"),
                                 {x["endpoint"] for x in s.get("subs", {}).pop(u, [])})
                    if "messages" in s:
                        s["messages"] = [x for x in s["messages"] if x["from"] != u and x["to"] != u]
                self.store.write_friends()
            elif action == "maplink":
                u = form.get("user", "")
                m = s["members"].get(u)
                if not m or not self.members:
                    return 404, page("Not found", "<h1>No such member</h1>"), None
                link = self.map_link(u)
                self.store.save()
                return 200, page("Map link", "<div class='card hero ok'><h1>Map link for %s</h1><p>Send this to "
                                 "them. It opens the family map, where they pick a password. It works once, for 7 "
                                 "days.</p><p><code>%s</code></p><a class='btn' href='/admin/'>Back</a></div>"
                                 % (E(m["display"]), E(link)), "Admin"), None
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
            self.store.write_rules()
        return 303, None, "/admin/"

    def _places_post(self, action, form):
        with self.store.lock:
            s = self.store.s
            if action == "placesave":
                pid = form.get("id", "")
                if pid and pid not in s["places"]:
                    return 404, "That place was deleted."
                place, err = parse_place(form)
                if err:
                    return 400, err
                if not pid and len(s["places"]) >= PLACES_MAX:
                    return 400, "You have %d places. Delete one first." % PLACES_MAX
                s["places"][pid or secrets.token_hex(6)] = place
            elif action == "placedel":
                if s["places"].pop(form.get("id", ""), None) is None:
                    return 404, "That place was already deleted."
            else:
                st, err = parse_settings(form, s["settings"])
                if err:
                    return 400, err
                s["settings"] = st
            self.store.save()
            self.store.write_rules()
        return 200, None

    def map_link(self, user):
        """A one-time link to the member site that sets the member's map password (§18.13). The token is in the
        fragment, so it never reaches a server log. Caller holds the lock and saves."""
        return self.member_url + "/#start=" + self.members.map_link_token(user)

    def _uncache(self, user):
        with self.store.lock:
            for k, v in list(self.store.s["logins"].items()):
                if v[0] == user:
                    del self.store.s["logins"][k]


def _drop_queued(outbox, endpoints):
    """Removes queued pushes (§18.13 outbox files) to these endpoints: a removed member's devices."""
    if not endpoints:
        return
    try:
        names = os.listdir(outbox)
    except OSError:
        return
    for n in names:
        path = os.path.join(outbox, n)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as fh:
                ep = json.loads(fh.read(16384)).get("endpoint")
        except (OSError, ValueError, AttributeError):
            continue
        if ep in endpoints:
            try:
                os.unlink(path)
            except OSError:
                pass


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

        def _send(self, status, body=None, location=None, headers=(), ctype="text/html; charset=utf-8"):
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
                self.send_header("Content-Type", ctype)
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
                if path == "/admin/session/check":     # Caddy's forward_auth, before every admin page and call
                    if app.admin_session_ok(self.headers.get("Cookie", "")):
                        return self._send(200, "")
                    return self._send(303, "", "/fm-signin")
                if path == "/admin/session/new":       # only reachable through /fm-signin, after the password
                    return self._send(303, "", "/", headers=[("Set-Cookie", app.admin_session_new())])
                if path in ("/admin", "/admin/"):
                    return self._send(*app.admin_get(path))
                if path == "/admin/families.json":
                    st, body = app.families_json()
                    return self._send(st, body, ctype="application/json")
                if path == "/admin/places.json":
                    st, body = app.places_json()
                    return self._send(st, body, ctype="application/json")
                return self._send(404, page("Not found", "<h1>Not found</h1>"))
            if path == "/auth":
                st, user = app.auth(self.headers.get("Authorization", ""))
                return self._send(st, "" if st == 200 else None, headers=[("X-FM-User", user)] if user else ())
            if path == "/healthz":
                return self._send(200, "")
            ua = self.headers.get("User-Agent", "")[:400]
            m = re.fullmatch(r"/join/s/([^/]+)", path)
            if m:
                return self._send(*app.status(m.group(1), ua))
            m = re.fullmatch(r"/join/([^/]+)", path)
            if m:
                return self._send(*app.join_get(m.group(1), ua))
            return self._send(404, page("Not found", "<h1>Not found</h1>"))

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            form = self._form()
            if form is None:
                return self._send(400, page("Bad request", "<h1>Bad request</h1>"))
            if admin:
                if not app.admin_allowed(self.headers, True):
                    return self._send(403, page("Forbidden", "<h1>Forbidden</h1>"))
                if path == "/admin/session/end":
                    gone = app.admin_session_end(self.headers.get("Cookie", ""), form.get("all") == "1")
                    return self._send(303, "", "/fm-signedout", headers=[("Set-Cookie", gone)])
                m = re.fullmatch(r"/admin/([a-z]+)", path)
                if not m:
                    return self._send(404, page("Not found", "<h1>Not found</h1>"))
                want_json = self.headers.get("Accept", "") == "application/json"
                st, body, loc = app.admin_post(m.group(1), form, want_json)
                return self._send(st, body, loc, ctype="application/json" if want_json and m.group(1) in JSON_ACTIONS
                                  else "text/html; charset=utf-8")
            m = re.fullmatch(r"/join/s/([^/]+)", path)
            if m:
                return self._send(*app.status(m.group(1), self.headers.get("User-Agent", "")[:400], True))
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
    ap.add_argument("--member-port", type=int, default=0, help="§18.13 member site listener (0: off)")
    ap.add_argument("--member-url", default="", help="the member site's https://<host>:<port>")
    ap.add_argument("--recorder", default="", help="the Recorder's http://<address>:<port> (member site only)")
    ap.add_argument("--admin-epoch", default="", help="§18.14 fingerprint of the admin password (sessions end when it changes)")
    ap.add_argument("--vapid-public-file", default="", help="the push key's public half (missing: no push)")
    a = ap.parse_args(argv)
    u = urllib.parse.urlsplit(a.public_url)
    if u.scheme != "https" or not u.hostname or u.path != "/pub" or u.query or u.fragment or u.username:
        ap.error("--public-url must be https://<host>[:port]/pub")
    store = Store(os.path.join(a.data, "accounts.json"), os.path.join(a.data, "friends.wanted"))
    app = App(store, a.public_url, read_key(a.admin_key_file), admin_epoch=a.admin_epoch)
    servers = [Server((a.host, a.public_port), make_handler(app, False)),
               Server((a.host, a.admin_port), make_handler(app, True))]
    if a.member_port:
        mu = urllib.parse.urlsplit(a.member_url)
        if mu.scheme != "https" or not mu.hostname or mu.path not in ("", "/") or mu.query or mu.fragment or mu.username:
            ap.error("--member-url must be https://<host>[:port]")
        ru = urllib.parse.urlsplit(a.recorder)
        if ru.scheme != "http" or not ru.hostname or ru.path not in ("", "/"):
            ap.error("--recorder must be http://<address>:<port>")
        # Next to this file, in /app (read-only). python -I leaves the script's directory off sys.path, so add it.
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import family_members
        with store.lock:
            app.members = family_members.MemberApp(sys.modules[__name__], store, a.data, a.recorder,
                                                   family_members.vapid_public_from(a.vapid_public_file))
            app.member_url = a.member_url.rstrip("/")
            app.members.expire()
            store.save()
        servers.append(Server((a.host, a.member_port), family_members.make_member_handler(app.members,
                                                                                         sys.modules[__name__])))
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
                if app.members:
                    app.members.expire()
                store.save()   # keeps the logins' renewed lifetimes
    except KeyboardInterrupt:
        with store.lock:
            store.save()
        return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/python3 -I
"""Push arrive and leave alerts from the family map to Mission Control (docs/CONTRACTS.md §18.8).

The OwnTracks Recorder writes every `_type: transition` a phone sends (its own places, "enter"/"leave") as one line of
<store>/rec/<user>/<device>/YYYY-MM.rec: "<ISO time>\\t<topic>\\t<JSON>". This daemon polls those files for the
opted-in users only, reads lines appended since it last looked, and for each fresh transition sends one message to
Mission Control's POST /api/notify on loopback (Bearer token), which pushes it to Noah's subscribed devices.

  * It starts at the end of every file it already sees, so a restart never replays history.
  * A file that appears later is read from its start (a new month, or an offline phone filing into an older month).
  * A file that shrinks or is replaced (the prune rewrites old months atomically) is re-anchored at its new end.
  * Only transitions whose own timestamp is within --max-age of now alert; older ones (an offline phone catching up)
    and ones more than five minutes in the future (a wrong clock) are counted and dropped.
  * The same (user, time, event, place) alerts once.
  * It never logs a place, a name or a coordinate: only counts and HTTP outcomes.
Config: one JSON file, exactly {"url", "token_file", "users", "names"}; see the role README.

With --rules (§18.12, the accounts service's rules.json: saved places and alert settings), it also reads the
`_type: location` lines of the same users and alerts, server side:
  * arrive and leave for the saved places ("left" only when the point, less its accuracy, is past the radius plus a
    margin: at once when far past it or inside another place that doesn't touch this one, else on the second such
    point in a row);
  * speeding above the set limit, once per drive (again only after 10 minutes with no point near the limit, so a
    drive whose points are over 10 minutes apart can alert again);
  * low battery at or below the set level, once, not while charging (again after charging or 10 points higher).
The first point it sees of a person, and of a place that was just added, sets the state without alerting. Points
too old or too new to alert still update the state, so a phone catching up doesn't alert on old news later.
"""
import argparse
import collections
import json
import math
import os
import re
import signal
import sys
import time
import unicodedata
import urllib.error
import urllib.request

USER_RE = re.compile(r"[a-z][a-z0-9]{0,31}\Z")
NAME_RE = re.compile(r"(\d{4})-(\d{2})\.rec\Z")
URL_RE = re.compile(r"http://(127\.0\.0\.1|\[::1\]):[0-9]{1,5}/api/notify\Z")
CONFIG_KEYS = frozenset({"url", "token_file", "users", "names"})
MAX_LINE = 64 * 1024           # a .rec line longer than this is not a transition the phone could send
MAX_READ = 4 * 1024 * 1024     # per file per poll; the rest waits for the next poll
FUTURE_S = 300
MAX_PLACE = 40
MAX_TITLE = 80                 # Mission Control's title limit
DEDUPE = 4096
RULES_MAX = 256 * 1024
PLACES_MAX = 50
ACC_MAX = 500                  # metres: a point vaguer than this says nothing about places
REARM_S = 600
KMH_PER_MPH = 1.609344
TIMEOUT_S = 10
RETRIES = 3


class ConfigError(Exception):
    pass


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict) or set(cfg) != CONFIG_KEYS:
        raise ConfigError("config must have exactly the keys " + ", ".join(sorted(CONFIG_KEYS)))
    if not isinstance(cfg["url"], str) or not URL_RE.match(cfg["url"]):
        raise ConfigError("url must be http://127.0.0.1:<port>/api/notify (loopback only)")
    if not isinstance(cfg["token_file"], str) or not os.path.isabs(cfg["token_file"]):
        raise ConfigError("token_file must be an absolute path")
    users = cfg["users"]
    if not isinstance(users, list) or not users or not all(isinstance(u, str) and USER_RE.match(u) for u in users):
        raise ConfigError("users must be a non-empty list of Recorder user names")
    names = cfg["names"]
    if not isinstance(names, dict) or not all(k in users and isinstance(v, str) and 1 <= len(v) <= 24
                                              and clean_text(v, 24) == v for k, v in names.items()):
        raise ConfigError("names must map listed users to 1-24 printable characters, no spaces at the ends")
    with open(cfg["token_file"], encoding="utf-8") as fh:
        token = fh.read().strip()
    if not 32 <= len(token) <= 256 or not all("\x21" <= c <= "\x7e" for c in token):
        raise ConfigError("the token file must hold 32-256 visible ASCII characters")
    return cfg["url"], token, sorted(set(users)), dict(names)


def clean_text(s, limit):
    """One line of printable text: controls, format characters (bidi, zero-width) and line breaks removed, runs of
    spaces collapsed, cut to `limit` characters."""
    out = "".join(" " if c.isspace() else c for c in s
                  if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or c in "\t\n\r")
    return " ".join(out.split())[:limit].strip()


def parse_transition(line):
    """A .rec line -> (tst, event, place) for a well-formed transition, else None."""
    parts = line.split("\t", 2)
    if len(parts) != 3:
        return None
    try:
        msg = json.loads(parts[2])
    except ValueError:
        return None
    if not isinstance(msg, dict) or msg.get("_type") != "transition":
        return None
    event, place, tst = msg.get("event"), msg.get("desc"), msg.get("tst")
    if event not in ("enter", "leave") or not isinstance(place, str):
        return None
    if isinstance(tst, bool) or not isinstance(tst, (int, float)) or not math.isfinite(tst):
        return None
    place = clean_text(place, MAX_PLACE)
    if not place:
        return None
    return int(tst), event, place


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def parse_location(line):
    """A .rec line -> a dict (tst, lat, lon, acc, vel km/h, batt %, charging) for a well-formed location, else None."""
    parts = line.split("\t", 2)
    if len(parts) != 3 or '"location"' not in parts[2]:
        return None
    try:
        msg = json.loads(parts[2])
    except ValueError:
        return None
    if not isinstance(msg, dict) or msg.get("_type") != "location":
        return None
    tst, lat, lon = _num(msg.get("tst")), _num(msg.get("lat")), _num(msg.get("lon"))
    if tst is None or lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    acc, vel, batt = _num(msg.get("acc")), _num(msg.get("vel")), _num(msg.get("batt"))
    return {"tst": int(tst), "lat": lat, "lon": lon, "acc": acc if acc is not None and acc >= 0 else None,
            "vel": vel if vel is not None and 0 <= vel < 1000 else None,
            "batt": batt if batt is not None and 0 <= batt <= 100 else None,
            "charging": msg.get("bs") in (2, 3)}


def metres(a_lat, a_lon, b_lat, b_lon):
    r = math.pi / 180
    h = (math.sin((b_lat - a_lat) * r / 2) ** 2
         + math.cos(a_lat * r) * math.cos(b_lat * r) * math.sin((b_lon - a_lon) * r / 2) ** 2)
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(h)))


def parse_rules(text):
    """rules.json -> (units, speed, battery, places, names). Raises ValueError on anything malformed."""
    r = json.loads(text)
    if not isinstance(r, dict) or r.get("v") != 1 or r.get("units") not in ("mph", "kmh"):
        raise ValueError("rules")
    speed, battery = r.get("speed"), r.get("battery")
    if not (type(speed) is int and 0 <= speed <= 200 and type(battery) is int and 0 <= battery <= 50):
        raise ValueError("rules")
    places = r.get("places")
    if not isinstance(places, list) or len(places) > PLACES_MAX:
        raise ValueError("rules")
    out = []
    for p in places:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not re.fullmatch(r"[a-f0-9]{12}", p["id"]):
            raise ValueError("rules")
        lat, lon, rad, name = _num(p.get("lat")), _num(p.get("lon")), p.get("r"), p.get("name")
        if lat is None or lon is None or type(rad) is not int or not 50 <= rad <= 2000 or not isinstance(name, str):
            raise ValueError("rules")
        name = clean_text(name, MAX_PLACE)
        if name:
            out.append({"id": p["id"], "name": name, "lat": lat, "lon": lon, "r": rad})
    names = r.get("names", {})
    if not isinstance(names, dict):
        raise ValueError("rules")
    names = {u: clean_text(n, 24) for u, n in names.items()
             if isinstance(u, str) and USER_RE.match(u) and isinstance(n, str) and clean_text(n, 24)}
    return r["units"], speed, battery, out, names


class Rules:
    """Saved places and alert settings from rules.json, and each person's state against them."""

    def __init__(self, path):
        self.path = path
        self.sig = None
        self.units, self.speed, self.battery, self.places, self.names = "mph", 0, 0, [], {}
        self.people = {}
        self.counts = collections.Counter()

    def reload(self):
        """Re-read the file when it changed. A missing file means no rules; a bad one keeps the last good rules."""
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            if self.sig is not None:
                self.sig, self.places, self.speed, self.battery, self.names = None, [], 0, 0, {}
            return
        except OSError:
            return
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        if sig == self.sig:
            return
        self.sig = sig
        try:
            if st.st_size > RULES_MAX:
                raise ValueError("size")
            prev = self.places
            with open(self.path, encoding="utf-8") as fh:
                self.units, self.speed, self.battery, self.places, self.names = parse_rules(fh.read())
        except (OSError, ValueError):
            self.counts["bad_rules"] += 1
            log("rules file unreadable or malformed; keeping the last good rules")
            return
        old = {p["id"]: (p["lat"], p["lon"], p["r"]) for p in prev}
        ids = {p["id"] for p in self.places if old.get(p["id"]) == (p["lat"], p["lon"], p["r"])}
        for s in self.people.values():
            s["in"] &= ids                    # deleted, moved or resized places start again as new: no false alert
            s["known"] &= ids
            s["outs"] = {k: v for k, v in s["outs"].items() if k in ids}

    def feed(self, user, p, live):
        """One location point of `user` -> [(event, detail)] to alert (only when `live`)."""
        s = self.people.get(user)
        first = s is None
        if first:
            s = self.people[user] = {"tst": -1, "in": set(), "known": set(), "fast": False, "fast_tst": 0, "low": False, "outs": {}}
        if p["tst"] <= s["tst"]:
            return []                     # older than what we already know: an offline phone's backlog, out of order
        s["tst"] = p["tst"]
        out, enters = [], []
        if p["acc"] is None or p["acc"] <= ACC_MAX:
            acc, seen = p["acc"] or 0, []
            for pl in self.places:
                d = metres(p["lat"], p["lon"], pl["lat"], pl["lon"])
                seen.append((pl, d))
            inside = [pl for pl, d in seen if d <= pl["r"]]
            for pl, d in seen:
                pid, new = pl["id"], pl["id"] not in s["known"]
                s["known"].add(pid)
                margin = pl["r"] + max(25, pl["r"] * 0.2)
                if d <= pl["r"]:
                    s["outs"].pop(pid, None)
                    if pid not in s["in"]:
                        s["in"].add(pid)
                        if not new:
                            enters.append(("enter", pl["name"]))
                    continue
                if pid not in s["in"]:
                    continue
                # Outside only when even the near edge of the point's accuracy circle is past the radius plus a margin
                # (a vague indoor fix can't make someone leave). Far past it, or inside a separate place, "left" at once;
                # just past it, only on the second such point in a row (one wild fix doesn't flap).
                # "Inside another place" counts only for a place that doesn't touch this one (not nested, not
                # overlapping), and the accuracy guard still applies.
                elsewhere = any(metres(o["lat"], o["lon"], pl["lat"], pl["lon"]) > o["r"] + pl["r"] for o in inside)
                if d - acc > margin + max(250, pl["r"]) or (elsewhere and d - acc > pl["r"]):
                    n = 2
                elif d - acc > margin:
                    n = s["outs"].get(pid, 0) + 1
                else:
                    n = 0
                if n >= 2:
                    s["in"].discard(pid)
                    s["outs"].pop(pid, None)
                    out.append(("leave", pl["name"]))
                elif n:
                    s["outs"][pid] = n
                else:
                    s["outs"].pop(pid, None)
        out += enters                     # left one place, then arrived at the next
        if p["vel"] is not None and self.speed:
            v = p["vel"] if self.units == "kmh" else p["vel"] / KMH_PER_MPH
            if s["fast"] and p["tst"] - s["fast_tst"] >= REARM_S:
                s["fast"] = False             # 10 minutes with no point near the limit: a new drive
            if v >= self.speed * 0.75:
                s["fast_tst"] = p["tst"]
            if v >= self.speed and not s["fast"]:
                s["fast"] = True
                out.append(("speed", "%d %s" % (round(v), "km/h" if self.units == "kmh" else "mph")))
        if p["batt"] is not None:
            if p["charging"] or (self.battery and p["batt"] >= self.battery + 10):
                s["low"] = False
            elif self.battery and p["batt"] <= self.battery and not s["low"]:
                s["low"] = True
                out.append(("battery", "%d%%" % p["batt"]))
        return [] if first or not live else out


VERBS = {"enter": "arrived at", "leave": "left"}


def message(user, names, event, place, tst):
    who = names.get(user) or user.capitalize()
    if event == "speed":
        title, tag = "%s is going %s" % (who, place), "family-%s-speed" % user
    elif event == "battery":
        title, tag = "%s's phone is at %s" % (who, place), "family-%s-battery" % user
    else:
        title, tag = "%s %s %s" % (who, VERBS[event], place), "family-" + user
    title = clean_text(title, MAX_TITLE)
    # The body carries the event's own time (the unit's TZ, family_map_alerts_timezone). It also keeps Mission Control's dedupe (same sender,
    # tag, title and body within 30 minutes) from swallowing a real second arrival at the same place.
    body = time.strftime("at %H:%M", time.localtime(tst))
    # One tag per person (and kind): a newer alert about the same person replaces the older one on the phone.
    return {"title": title, "body": body, "tag": tag[:64], "url": "/"}


class Watcher:
    def __init__(self, store, users, max_age, now=time.time, rules=None):
        self.store = store
        self.rules = rules
        self.users = users
        self.max_age = max_age
        self.now = now
        self.files = {}        # path -> [inode, offset, partial bytes]
        self.seen = collections.OrderedDict()
        self.counts = collections.Counter()
        self.primed = False

    def _paths(self):
        for user in self.users:
            udir = os.path.join(self.store, "rec", user)
            try:
                if os.path.islink(udir):
                    continue
                devices = sorted(os.listdir(udir))
            except OSError:
                continue
            for dev in devices:
                ddir = os.path.join(udir, dev)
                if os.path.islink(ddir) or not os.path.isdir(ddir):
                    continue
                try:
                    names = sorted(os.listdir(ddir))
                except OSError:
                    continue
                for name in names:
                    if NAME_RE.match(name):
                        yield user, os.path.join(ddir, name)

    def poll(self):
        """Returns the list of (user, event, place or detail, tst) to alert, oldest first."""
        if self.rules is not None:
            self.rules.reload()
        out = []
        live = set()
        for user, path in self._paths():
            live.add(path)
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if not (st.st_mode & 0o170000 == 0o100000):
                    continue
                state = self.files.get(path)
                if state is None:
                    # Seen at start-up: anchor at the end. Appeared later: read it all.
                    state = [st.st_ino, st.st_size if not self.primed else 0, b""]
                    self.files[path] = state
                elif state[0] != st.st_ino or st.st_size < state[1]:
                    # Replaced or truncated (the prune): what is left is old, so anchor at the end.
                    state[:] = [st.st_ino, st.st_size, b""]
                    self.counts["reanchored"] += 1
                    continue
                if st.st_size == state[1]:
                    continue
                os.lseek(fd, state[1], os.SEEK_SET)
                data = os.read(fd, min(st.st_size - state[1], MAX_READ))
            finally:
                os.close(fd)
            state[1] += len(data)
            buf = state[2] + data
            lines = buf.split(b"\n")
            state[2] = lines.pop()
            if len(state[2]) > MAX_LINE:
                state[2] = b""
                self.counts["overlong"] += 1
            for raw in lines:
                if len(raw) > MAX_LINE:
                    self.counts["overlong"] += 1
                    continue
                line = raw.decode("utf-8", "replace")
                t = parse_transition(line)
                if t is not None:
                    out.extend(self._fresh(user, *t))
                elif self.rules is not None:
                    p = parse_location(line)
                    if p is not None:
                        now = self.now()
                        fresh = self.primed and now - self.max_age <= p["tst"] <= now + FUTURE_S
                        out.extend((user, ev, detail, p["tst"]) for ev, detail in self.rules.feed(user, p, fresh))
        for gone in set(self.files) - live:
            del self.files[gone]
        self.primed = True
        return out

    def _fresh(self, user, tst, event, place):
        now = self.now()
        if tst < now - self.max_age:
            self.counts["stale"] += 1
            return []
        if tst > now + FUTURE_S:
            self.counts["future"] += 1
            return []
        key = (user, tst, event, place)
        if key in self.seen:
            self.counts["duplicate"] += 1
            return []
        self.seen[key] = True
        while len(self.seen) > DEDUPE:
            self.seen.popitem(last=False)
        return [(user, event, place, tst)]


def send(url, token, msg, sleep=time.sleep):
    """POST one message. Returns 'sent', 'refused' (4xx: retrying won't help) or 'failed'."""
    data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + token,
        "User-Agent": "family-map-alerts"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for attempt in range(RETRIES):
        try:
            with opener.open(req, timeout=TIMEOUT_S) as resp:
                if 200 <= resp.status < 300:
                    return "sent"
        except urllib.error.HTTPError as exc:
            exc.close()
            # 4xx, 429 included: Mission Control's limit is per hour, so a retry seconds later can't succeed.
            if 400 <= exc.code < 500:
                log("notify refused: HTTP %d" % exc.code)
                return "refused"
            log("notify failed: HTTP %d" % exc.code)
        except (urllib.error.URLError, OSError) as exc:
            log("notify failed: %s" % type(getattr(exc, "reason", exc)).__name__)
        if attempt + 1 < RETRIES:
            sleep(2 ** attempt * 2)
    return "failed"


def log(text):
    print("family-map-alerts: " + text, file=sys.stderr, flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--store", required=True)
    ap.add_argument("--max-age", type=int, default=900, help="seconds (default 900)")
    ap.add_argument("--interval", type=int, default=15, help="poll seconds (default 15)")
    ap.add_argument("--rules", help="the accounts service's rules.json (saved places, alert settings), §18.12")
    ap.add_argument("--check", action="store_true", help="validate the config and exit")
    a = ap.parse_args(argv)
    if not 60 <= a.max_age <= 86400 or not 2 <= a.interval <= 300:
        ap.error("--max-age must be 60-86400 and --interval 2-300")
    try:
        url, token, users, names = load_config(a.config)
    except (OSError, ValueError, ConfigError) as exc:
        log("bad config: %s" % (exc if isinstance(exc, ConfigError) else type(exc).__name__))
        return 2
    if a.check:
        print("family-map-alerts: config ok, %d users" % len(users))
        return 0
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    if a.rules is not None and not os.path.isabs(a.rules):
        ap.error("--rules must be an absolute path")
    rules = Rules(a.rules) if a.rules else None
    w = Watcher(a.store, users, a.max_age, rules=rules)
    w.poll()
    log("watching %d users" % len(users))
    sent = collections.Counter()
    last_report = time.monotonic()
    while not stop:
        for user, event, place, tst in w.poll():
            who = dict(rules.names, **names) if rules else names
            sent[send(url, token, message(user, who, event, place, tst))] += 1
        if time.monotonic() - last_report > 3600:
            c = dict(sent) | {k: v for k, v in w.counts.items()} | (dict(rules.counts) if rules else {})
            log("last hour: " + (", ".join("%s %d" % kv for kv in sorted(c.items())) or "nothing"))
            sent.clear()
            w.counts.clear()
            if rules:
                rules.counts.clear()
            last_report = time.monotonic()
        for _ in range(a.interval):
            if stop:
                break
            time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())

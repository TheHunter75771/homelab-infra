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


def message(user, names, event, place, tst):
    who = names.get(user) or user.capitalize()
    verb = "arrived at" if event == "enter" else "left"
    title = clean_text("%s %s %s" % (who, verb, place), MAX_TITLE)
    # The body carries the event's own time (the unit's TZ, family_map_alerts_timezone). It also keeps Mission Control's dedupe (same sender,
    # tag, title and body within 30 minutes) from swallowing a real second arrival at the same place.
    body = time.strftime("at %H:%M", time.localtime(tst))
    # One tag per person: a newer alert about the same person replaces the older one on the phone.
    return {"title": title, "body": body, "tag": "family-" + user, "url": "/"}


class Watcher:
    def __init__(self, store, users, max_age, now=time.time):
        self.store = store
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
        """Returns the list of (user, event, place) to alert, oldest first."""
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
                t = parse_transition(raw.decode("utf-8", "replace"))
                if t is None:
                    continue
                out.extend(self._fresh(user, *t))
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
    w = Watcher(a.store, users, a.max_age)
    w.poll()
    log("watching %d users" % len(users))
    sent = collections.Counter()
    last_report = time.monotonic()
    while not stop:
        for user, event, place, tst in w.poll():
            sent[send(url, token, message(user, names, event, place, tst))] += 1
        if time.monotonic() - last_report > 3600:
            c = dict(sent) | {k: v for k, v in w.counts.items()}
            log("last hour: " + (", ".join("%s %d" % kv for kv in sorted(c.items())) or "nothing"))
            sent.clear()
            w.counts.clear()
            last_report = time.monotonic()
        for _ in range(a.interval):
            if stop:
                break
            time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())

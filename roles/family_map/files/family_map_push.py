#!/usr/bin/env python3
"""Family map push sender (docs/CONTRACTS.md §18.13). Runs on ai-box as uid 10210 with Mission Control's venv
(pywebpush), because the accounts container has no internet and no Web Push library.

  family-map-push --data <accounts dir> --vapid <vapid.json>      the service: send the outbox, forever
  family-map-push --keygen <vapid.json> <public file> <subject>   once: make the key pair (never replaces one)

Every 2 s it sends each <data>/outbox/*.json (written by the accounts service: endpoint, keys, note) as a Web Push,
then deletes it. 404 or 410 from the push service: the subscription is gone; it writes <data>/gone/<sha256 of the
endpoint> so the accounts service drops it. Other failures are retried with a growing wait until the item is an
hour old. It accepts only https endpoints of the known push services (the accounts service checks the same), and
logs only counts and status codes: an endpoint is a capability for that device, and notes hold messages.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys
import time
import urllib.parse

PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com")
INTERVAL = 2
MAX_AGE = 3600
ITEM_MAX = 8192
NAME_RE = re.compile(r"[0-9]{1,16}-[a-f0-9]{12}\.json\Z")
B64U_RE = re.compile(r"[A-Za-z0-9_-]+\Z")


def log(msg):
    print("family-map-push: " + msg, file=sys.stderr, flush=True)


def endpoint_ok(endpoint):
    """The same rule as family_members.push_endpoint_ok."""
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


def b64u_len(s, n):
    return isinstance(s, str) and len(s) == (4 * n + 2) // 3 and B64U_RE.match(s) is not None


def parse_item(raw):
    """The outbox item, or None when it is malformed (then it is deleted unsent)."""
    try:
        it = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(it, dict) or it.get("v") != 1 or not isinstance(it.get("t"), int):
        return None
    keys, note = it.get("keys"), it.get("note")
    if not endpoint_ok(it.get("endpoint")) or not isinstance(keys, dict) or not isinstance(note, dict):
        return None
    if not b64u_len(keys.get("p256dh"), 65) or not b64u_len(keys.get("auth"), 16):
        return None
    if not all(isinstance(note.get(k), str) for k in ("title", "body", "tag", "url")):
        return None
    if not note["url"].startswith("/") or note["url"].startswith("//") or "\\" in note["url"]:
        return None
    ttl = it.get("ttl", MAX_AGE)
    if not isinstance(ttl, int) or not 0 < ttl <= MAX_AGE:
        return None
    return it


class Sender:
    def __init__(self, data, send, now=time.time):
        self.outbox, self.gone = os.path.join(data, "outbox"), os.path.join(data, "gone")
        self.send, self.now = send, now
        self.wait = {}          # name -> (next try, delay)
        self.bad = set()        # names that couldn't be removed (not regular files): never read again
        self.counts = {"sent": 0, "gone": 0, "failed": 0, "dropped": 0}

    def _drop(self, name):
        self.wait.pop(name, None)
        try:
            os.unlink(os.path.join(self.outbox, name))
        except FileNotFoundError:
            pass
        except OSError:
            self.bad.add(name)   # not removable (a directory): never read again

    def run_once(self):
        try:
            names = sorted(os.listdir(self.outbox))
        except FileNotFoundError:
            return
        now = self.now()
        for name in names:
            if not NAME_RE.match(name) or name in self.bad:
                continue        # the accounts service's temporary files
            w = self.wait.get(name)
            if w and w[0] > now:
                continue
            path = os.path.join(self.outbox, name)
            try:
                # Non-blocking, so a FIFO can't hang the loop; only a regular file is read.
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as fh:
                    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                        raise OSError("not a regular file")
                    raw = fh.read(ITEM_MAX + 1)
            except FileNotFoundError:
                continue
            except OSError:
                self._drop(name)
                self.counts["dropped"] += 1
                continue
            it = parse_item(raw) if len(raw) <= ITEM_MAX else None
            if it is None or it["t"] < now - MAX_AGE:
                self._drop(name)
                self.counts["dropped"] += 1
                continue
            payload = json.dumps(it["note"], ensure_ascii=False, separators=(",", ":"))
            try:
                status = self.send(it["endpoint"], it["keys"], payload, max(1, it["t"] + it["ttl"] - int(now)))
            except Exception as e:     # network errors: keep it and try again later
                status = None
                log("send failed: %s" % type(e).__name__)
            if status is not None and 200 <= status < 300:
                self._drop(name)
                self.counts["sent"] += 1
            elif status in (404, 410):
                h = hashlib.sha256(it["endpoint"].encode()).hexdigest()
                try:
                    fd = os.open(os.path.join(self.gone, h), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                except OSError:
                    pass
                self._drop(name)
                self.counts["gone"] += 1
            elif status is not None and 400 <= status < 500 and status != 429:
                self._drop(name)          # the push service refused it for good (bad key, too big)
                self.counts["failed"] += 1
                log("push refused: HTTP %d" % status)
            else:
                delay = min(600, (w[1] * 2) if w else 15)
                self.wait[name] = (now + delay, delay)
                self.counts["failed"] += 1
                if status is not None:
                    log("push service busy: HTTP %d, retry in %d s" % (status, delay))
        for name in [n for n in self.wait if n not in names]:
            del self.wait[name]
        self.bad &= set(names)


def make_send(vapid):
    from py_vapid import Vapid               # Mission Control's venv
    from pywebpush import WebPushException, webpush

    key = Vapid.from_string(vapid["privateKey"])
    subject = vapid["subject"]

    def send(endpoint, keys, payload, ttl):
        try:
            r = webpush(subscription_info={"endpoint": endpoint, "keys": keys}, data=payload, vapid_private_key=key,
                        vapid_claims={"sub": subject}, ttl=ttl, timeout=10, headers={"Urgency": "high"})
        except WebPushException as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            if code is not None:
                return int(code)
            raise
        return int(r.status_code)

    return send


def load_vapid(path):
    with open(path, encoding="ascii") as fh:
        v = json.load(fh)
    if not isinstance(v, dict) or not b64u_len(v.get("privateKey"), 32) or not b64u_len(v.get("publicKey"), 65) \
            or not isinstance(v.get("subject"), str):
        raise SystemExit("family-map-push: %s is not a VAPID key file" % path)
    return v


def b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def keygen(path, public_path, subject):
    """Makes the key pair once. An existing key file is never replaced (that would orphan every subscription);
    the public file is rewritten from it. Prints created or exists, never key material."""
    if not re.fullmatch(r"mailto:[^@\s]+@[^@\s]+|https://[A-Za-z0-9.-]+", subject):
        raise SystemExit("family-map-push: the subject must be mailto:<address> or https://<host>")
    if os.path.lexists(path):
        state = "exists"
    else:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        body = json.dumps({"privateKey": b64u(key.private_numbers().private_value.to_bytes(32, "big")),
                           "publicKey": b64u(key.public_key().public_bytes(
                               serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
                           "subject": subject}, sort_keys=True) + "\n"
        tmp = path + ".tmp%d" % os.getpid()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, body.encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, path)       # fails if a key appeared meanwhile: never replaced
        finally:
            os.unlink(tmp)
        state = "created"
    v = load_vapid(path)
    if v["subject"] != subject:
        state += " (subject differs from the file's; the file's is kept)"
    cur = None
    try:
        with open(public_path, encoding="ascii") as fh:
            cur = fh.read()
    except FileNotFoundError:
        pass
    if cur != v["publicKey"] + "\n":
        tmp = public_path + ".tmp%d" % os.getpid()
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(v["publicKey"] + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, public_path)
        state += ", public key written"
    print(state)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data")
    ap.add_argument("--vapid")
    ap.add_argument("--keygen", nargs=3, metavar=("VAPID", "PUBLIC", "SUBJECT"))
    a = ap.parse_args(argv)
    if a.keygen:
        return keygen(*a.keygen)
    if not a.data or not a.vapid:
        ap.error("--data and --vapid are required")
    sender = Sender(a.data, make_send(load_vapid(a.vapid)))
    log("running")
    last_log = time.time()
    while True:
        sender.run_once()
        if time.time() - last_log >= 3600:
            log("last hour: %(sent)d sent, %(gone)d gone, %(failed)d failed, %(dropped)d dropped" % sender.counts)
            sender.counts = dict.fromkeys(sender.counts, 0)
            last_log = time.time()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())

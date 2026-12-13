#!/usr/bin/python3 -I
"""Load the accounts service's friends file into the Recorder's friends database (docs/CONTRACTS.md §18.9).

The accounts service (uid 10210, inside its container) writes <accounts dir>/friends.wanted: one line per member,
'<user>-phone ["<user>/phone",...]'. This root oneshot, started by a .path unit whenever that file changes, checks
every line strictly (the file is written by a network-facing service, so it is untrusted), compares it with
`ocat --dump=friends` inside the Recorder container, loads only the differences (and DELETE for keys that are gone),
then dumps again and fails unless the database equals the file. Exit 0 on success or nothing to do, 1 on failure.
"""
import argparse
import json
import os
import re
import stat
import subprocess
import sys

USER = r"[a-z][a-z0-9]{2,15}"
LINE_RE = re.compile(r"(%s)-phone (\[.*\])\Z" % USER)
TUPLE_RE = re.compile(r"(%s)/phone\Z" % USER)
MAX_LINES = 1000
MAX_BYTES = 512 * 1024
MAX_FRIENDS = 100


class Bad(Exception):
    pass


def parse_wanted(text):
    """Text -> {key: value line part}; raises Bad on anything unexpected."""
    out = {}
    lines = [ln for ln in text.split("\n") if ln != ""]
    if len(lines) > MAX_LINES:
        raise Bad("too many lines")
    for n, ln in enumerate(lines, 1):
        m = LINE_RE.fullmatch(ln)
        if not m:
            raise Bad("line %d: not '<user>-phone [...]'" % n)
        user, raw = m.groups()
        try:
            friends = json.loads(raw)
        except ValueError:
            raise Bad("line %d: not a JSON list" % n) from None
        if (not isinstance(friends, list) or not 1 <= len(friends) <= MAX_FRIENDS
                or not all(isinstance(f, str) and TUPLE_RE.fullmatch(f) for f in friends)
                or len(set(friends)) != len(friends) or "%s/phone" % user not in friends):
            raise Bad("line %d: bad friends list" % n)
        key = "%s-phone" % user
        if key in out:
            raise Bad("line %d: duplicate" % n)
        out[key] = json.dumps(sorted(friends), separators=(",", ":"))
    return out


def parse_dump(text):
    out = {}
    for ln in text.splitlines():
        ln = ln.strip()
        if ln:
            k, _, v = ln.partition(" ")
            out[k] = v.strip()
    return out


def plan(wanted, current):
    lines = ["%s %s" % (k, v) for k, v in sorted(wanted.items()) if current.get(k) != v]
    lines += ["%s DELETE" % k for k in sorted(set(current) - set(wanted))]
    return lines


def read_wanted(path, uid):
    # O_NONBLOCK: opening a FIFO must not hang (it is refused below as not a regular file).
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mode & 0o022 or st.st_size > MAX_BYTES:
            raise Bad("friends file must be a regular file owned by uid %d, not group/other writable, <= %d bytes"
                      % (uid, MAX_BYTES))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read(MAX_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)


def ocat(container, args, stdin=None, run=subprocess.run):
    r = run(["docker", "exec"] + (["-i"] if stdin is not None else []) + [container, "ocat"] + args,
            input=stdin, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def sync(path, container, uid, run=subprocess.run):
    try:
        wanted = parse_wanted(read_wanted(path, uid))
    except FileNotFoundError:
        print("family-map-friends-sync: no friends file yet, nothing to do")
        return 0
    except (Bad, OSError, UnicodeDecodeError) as exc:
        print("family-map-friends-sync: refused: %s" % exc, file=sys.stderr)
        return 1
    rc, out, err = ocat(container, ["--dump=friends"], run=run)
    if rc != 0:
        print("family-map-friends-sync: dump failed (rc %d)" % rc, file=sys.stderr)
        return 1
    changes = plan(wanted, parse_dump(out))
    if not changes:
        print("family-map-friends-sync: in sync, %d members" % len(wanted))
        return 0
    rc, out, err = ocat(container, ["--load=friends"], stdin="\n".join(changes) + "\n", run=run)
    if rc != 0 or err.strip():
        print("family-map-friends-sync: load failed (rc %d)" % rc, file=sys.stderr)
        return 1
    rc, out, err = ocat(container, ["--dump=friends"], run=run)
    if rc != 0 or parse_dump(out) != wanted:
        print("family-map-friends-sync: the database doesn't match after loading", file=sys.stderr)
        return 1
    print("family-map-friends-sync: %d change(s), %d members" % (len(changes), len(wanted)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", required=True)
    ap.add_argument("--container", required=True)
    ap.add_argument("--uid", type=int, required=True)
    a = ap.parse_args(argv)
    return sync(a.file, a.container, a.uid)


if __name__ == "__main__":
    sys.exit(main())

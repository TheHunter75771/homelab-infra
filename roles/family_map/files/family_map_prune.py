#!/usr/bin/python3 -I
"""Drop OwnTracks Recorder history older than N days (docs/CONTRACTS.md §18.5).

The Recorder appends each point to <store>/rec/<user>/<device>/YYYY-MM.rec, one line per point, starting with an
ISO-8601 UTC timestamp. This script:
  * never touches the current month's file (the Recorder appends to it), so history can run up to 31 days;
  * also checks later months' files, which only a phone with its clock ahead creates;
  * also skips any file modified in the last hour: the Recorder files a point by the phone's own timestamp, so a
    phone that was offline appends to an older month's file when it reconnects;
  * checks size and mtime before and after reading, and leaves the file for the next run if it changed meanwhile;
  * drops lines stamped more than a day in the future (a wrong phone clock would otherwise keep them forever);
  * deletes an older month's file when every line is older than the cutoff;
  * otherwise rewrites it without the old lines (temp file in the same dir, same mode, then rename);
  * never follows a symlink, and leaves anything that is not a regular *.rec file alone.
Exit 0 on success, 1 if any file failed (the others are still processed). Prints one summary line.
"""
import argparse
import datetime as dt
import os
import re
import sys
import tempfile

NAME_RE = re.compile(r"^(\d{4})-(\d{2})\.rec$")
TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z")


def parse_ts(line):
    m = TS_RE.match(line)
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


RECENT = dt.timedelta(hours=1)
FUTURE = dt.timedelta(days=1)


def _keep(line, cutoff, ceiling):
    ts = parse_ts(line)
    return ts is None or cutoff <= ts <= ceiling


def prune_file(path, cutoff, now):
    """Returns 'deleted', 'rewritten', 'kept' or 'busy'. Lines without a timestamp are kept."""
    before = os.lstat(path)
    if now.timestamp() - before.st_mtime < RECENT.total_seconds():
        return "busy"
    with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
        lines = fh.readlines()
    ceiling = now + FUTURE
    keep = [ln for ln in lines if _keep(ln, cutoff, ceiling)]
    if len(keep) == len(lines):
        return "kept"
    st = os.lstat(path)
    if (st.st_size, st.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        return "busy"
    if not keep:
        os.unlink(path)
        return "deleted"
    fd, tmp = tempfile.mkstemp(prefix=".prune-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as out:
            out.writelines(keep)
        os.chmod(tmp, st.st_mode & 0o7777)
        now_st = os.lstat(path)
        if (now_st.st_size, now_st.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            os.unlink(tmp)
            return "busy"
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    return "rewritten"


def run(store, days, now):
    cutoff = now - dt.timedelta(days=days)
    current = "%04d-%02d.rec" % (now.year, now.month)
    rec = os.path.join(store, "rec")
    counts = {"deleted": 0, "rewritten": 0, "kept": 0, "busy": 0, "skipped": 0, "failed": 0}
    if not os.path.isdir(rec) or os.path.islink(rec):
        print("family-map-prune: no rec dir at %s, nothing to do" % rec)
        return 0
    for root, dirs, files in os.walk(rec, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
        for name in sorted(files):
            path = os.path.join(root, name)
            m = NAME_RE.match(name)
            if not m or os.path.islink(path) or not os.path.isfile(path):
                counts["skipped"] += 1
                continue
            if name == current:
                counts["kept"] += 1
                continue
            # A later month's file only exists when a phone's clock is ahead: every line is after the cutoff, so only
            # the future ceiling can drop anything there.
            try:
                counts[prune_file(path, cutoff, now)] += 1
            except OSError as exc:
                counts["failed"] += 1
                print("family-map-prune: %s: %s" % (path, exc.strerror), file=sys.stderr)
    print("family-map-prune: cutoff %s, %s" % (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                               ", ".join("%s %d" % kv for kv in counts.items())))
    return 1 if counts["failed"] else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", required=True)
    ap.add_argument("--days", type=int, required=True)
    ap.add_argument("--now", help="ISO time, for tests (default: the current UTC time)")
    a = ap.parse_args(argv)
    if a.days < 1:
        ap.error("--days must be at least 1")
    now = (dt.datetime.strptime(a.now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
           if a.now else dt.datetime.now(dt.timezone.utc))
    return run(a.store, a.days, now)


if __name__ == "__main__":
    sys.exit(main())

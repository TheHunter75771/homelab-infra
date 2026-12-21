#!/usr/bin/env bash
# Local test for files/homelab-pull.sh. The "server" is a temp dir filled by the real
# roles/backups/files/homelab-backup.sh, and a fake ssh runs the forced command the server's
# authorized_keys uses (rrsync -ro <dir>) when rrsync is available, so the rsync options are
# checked against the same restriction. No network, no host.
#   bash roles/backup_pull/tests/test_pull.sh
# sh -c bodies are single-quoted on purpose (they read "$1"); run_* get extra args through check().
# shellcheck disable=SC2016,SC2119,SC2120
set -euo pipefail
export LC_ALL=C

HERE=$(cd "$(dirname "$0")" && pwd)
PULL="$HERE/../files/homelab-pull.sh"
BACKUP="$HERE/../../backups/files/homelab-backup.sh"
FAKE_SQ="$HERE/../../backups/tests/fake_sqlite3.py"
T=$(mktemp -d)
trap 'chmod -R u+rwX "$T" 2>/dev/null || true; rm -rf "$T"' EXIT

if command -v sqlite3 >/dev/null; then SQ=$(command -v sqlite3); else SQ=$FAKE_SQ; fi
RRSYNC=${RRSYNC:-} # set RRSYNC=/path/to/rrsync to test a specific copy (e.g. the server's)
if [ -z "$RRSYNC" ]; then
  for c in /usr/bin/rrsync /usr/share/doc/rsync/support/rrsync; do
    if [ -f "$c" ]; then RRSYNC=$c && break; fi
  done
fi
echo "rrsync under test: ${RRSYNC:-none (fake ssh runs the command unrestricted)}"

PASS=0
FAILS=0
ok() { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
bad() { FAILS=$((FAILS + 1)); printf 'FAIL %s\n' "$1"; }
check() {
  local what=$1
  shift
  if "$@"; then ok "$what"; else bad "$what"; fi
}

SRV="$T/server" # the server's backups dir (rrsync root)
DATA="$T/data"
DEST="$T/home/backups/v2"
mkdir -p "$SRV" "$DATA/app" "$T/home/.ssh"
echo key >"$T/home/.ssh/pull_key"
python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("create table t(i)"); c.execute("insert into t values (1)"); c.commit()' "$DATA/app/app.db"
echo conf >"$DATA/app/config.xml"
mkdir -p "$T/dash/uptime" "$T/notify" # dashboard state + alert history, outside DATA (CONTRACTS §11)
echo '{"jellyfinApiKey":"k"}' >"$T/dash/settings.json"
chmod 0600 "$T/dash/settings.json"
printf '{"ts":1,"free":10}\n' >"$T/dash/samples.jsonl"
printf '{"ts":"a","title":"t"}\n' >"$T/notify/history.jsonl"

# Fake ssh: log the options, drop them and the host, then behave like sshd's forced command.
cat >"$T/fakessh" <<EOF
#!/bin/bash
printf '%s\n' "\$*" >>"$T/ssh.log"
[ -e "$T/ssh.down" ] && { echo "ssh: connect to host: Connection refused" >&2; exit 255; }
while [ \$# -gt 0 ]; do
  case "\$1" in -i|-o|-p|-l) shift 2 ;; -*) shift ;; *) break ;; esac
done
shift # host
if [ -n "$RRSYNC" ]; then
  export SSH_ORIGINAL_COMMAND="\$*" SSH_CONNECTION="127.0.0.1 50000 127.0.0.1 22"
  exec python3 "$RRSYNC" -ro "$SRV"
fi
cd "$SRV" && exec "\$@"
EOF
chmod +x "$T/fakessh"

make_backup() { # one real nightly run into $SRV
  sleep 1.1 # archive names have one-second resolution
  env BACKUP_ROOT="$SRV" DATA_DIR="$DATA" PUSH_DIR="$T/nopush" BOOTGATE_DIR="$T/nogate" \
    DASHBOARD_DIR="$T/dash" NOTIFY_STATE_DIR="$T/notify" \
    KEEP="${KEEP:-14}" BACKUP_GROUP="$(id -gn)" NOTIFY_BIN=/nonexistent SQLITE3="$SQ" STATUS_DIR="$T/status" \
    bash "$BACKUP" >/dev/null
}
run_pull() {
  local rc=0
  env HOME="$T/home" PULL_USER=backuppull PULL_HOST=server.invalid PULL_KEY='~/.ssh/pull_key' \
    PULL_DEST='~/backups/v2' PULL_SSH="$T/fakessh" "$@" timeout 60 bash "$PULL" >"$T/out.log" 2>&1 || rc=$?
  return "$rc"
}
srv_list() { find "$SRV/appdata" -maxdepth 1 -name 'appdata-*.tar' -printf '%f\n' | sort; }
dest_list() { find "$DEST/appdata" -maxdepth 1 -name 'appdata-*.tar' -printf '%f\n' 2>/dev/null | sort; }
dest_state() { (cd "$DEST" && find . -path ./.incoming -prune -o -type f -printf '%P %s %T@\n' | sort); }
snapshot() { dest_state >"$T/before"; }
unchanged() { dest_state | cmp -s - "$T/before"; }
newest_srv() { srv_list | tail -n 1; }
member_offset() { # byte offset of a member's header inside a tar
  python3 -c 'import sys,tarfile; print(next(m.offset for m in tarfile.open(sys.argv[1]) if m.name == sys.argv[2]))' "$1" "$2"
}

# --- 0. No archives on the server yet ------------------------------------------------------------
mkdir -p "$SRV/appdata"
echo 2026-01-01T00:00:00Z >"$SRV/LAST_OK"
if run_pull; then bad "empty server: should fail"; else ok "empty server: exits non-zero"; fi
check "empty server: no .last_pull" [ ! -e "$DEST/.last_pull" ]
rm -f "$SRV/LAST_OK"

# --- 1. First pull --------------------------------------------------------------------------------
make_backup
make_backup
check "first pull exits 0" run_pull
check "first pull: same archives as the server" [ "$(dest_list)" = "$(srv_list)" ]
check "first pull: LAST_OK copied" cmp -s "$SRV/LAST_OK" "$DEST/LAST_OK"
check "first pull: .last_pull is ISO-8601 UTC" grep -qxE '[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z' "$DEST/.last_pull"
n=$(newest_srv)
check "promoted copy is a hard link to staging (no second copy on disk)" [ "$DEST/appdata/$n" -ef "$DEST/.incoming/appdata/$n" ]
check "both archives were verified" [ "$(grep -c 'verified' "$T/out.log")" = 2 ]
members=$(tar -xOf "$DEST/appdata/$n" MANIFEST.sha256 | wc -l)
check "archive carries the dashboard and notify members" \
  sh -c 'tar -tf "$1" | grep -qx dashboard.tar.gz && tar -tf "$1" | grep -qx notify.tar.gz' _ "$DEST/appdata/$n"
check "verified count is the manifest's (4: app.db, files, dashboard, notify)" \
  sh -c '[ "$2" = 4 ] && grep -q "$1: verified $2 members" "$3"' _ "$n" "$members" "$T/out.log"
check "pulled dashboard member keeps settings.json 0600" \
  sh -c 'tar -xOf "$1" dashboard.tar.gz | tar -tvzf - | grep -qE "^-rw------- .* \./settings\.json$"' _ "$DEST/appdata/$n"
check "ssh offered only the pull key, non-interactively" \
  grep -qE -- "-i $T/home/.ssh/pull_key -o BatchMode=yes -o IdentitiesOnly=yes" "$T/ssh.log"
check "no temp dir left behind" [ -z "$(find "$DEST" -maxdepth 1 -name '.tmp.*')" ]
check "dest is private (0700)" [ "$(stat -c %a "$DEST")" = 700 ]
check "pulled archives are private (0600)" [ "$(stat -c %a "$DEST/appdata/$n")" = 600 ]

# --- 2. Nothing new: nothing re-verified ------------------------------------------------------------
sleep 1.1
check "repeat pull exits 0" run_pull
check "repeat pull: unchanged archives are not re-verified" [ "$(grep -c 'verified' "$T/out.log" || true)" = 0 ]
check "repeat pull: .last_pull survives the promotion" [ -s "$DEST/.last_pull" ]

# --- 3. Rotation on the server does not remove copies here ----------------------------------------
dest_list >"$T/first"
KEEP=2 make_backup
KEEP=2 make_backup
check "rotation pull exits 0" run_pull
check "rotation: the server kept 2" [ "$(srv_list | wc -l)" = 2 ]
check "rotation: dest has the server's archives and the older ones" [ "$(dest_list)" = "$(sort -u "$T/first" <(srv_list))" ]

# --- 4. A copy cut short at a member boundary (lists cleanly!) is rejected ------------------------
snapshot
cp "$DEST/.last_pull" "$T/last_pull.before"
make_backup
n=$(newest_srv)
off=$(member_offset "$SRV/appdata/$n" MANIFEST.sha256)
truncate -s "$off" "$SRV/appdata/$n"
check "control: the cut archive passes tar -tf" sh -c 'tar -tf "$1" >/dev/null' _ "$SRV/appdata/$n"
if run_pull; then bad "cut at boundary: should fail"; else ok "cut at boundary: exits non-zero"; fi
check "cut at boundary: reason is the missing manifest" grep -q 'no MANIFEST.sha256' "$T/out.log"
check "cut at boundary: dest untouched" unchanged
check "cut at boundary: .last_pull not advanced" cmp -s "$DEST/.last_pull" "$T/last_pull.before"
check "cut at boundary: bad copy dropped from staging" [ ! -e "$DEST/.incoming/appdata/$n" ]

# --- 5. A copy cut mid-member is rejected ----------------------------------------------------------
size=$(stat -c %s "$SRV/appdata/$n")
truncate -s $((size / 2)) "$SRV/appdata/$n"
if run_pull; then bad "cut mid-member: should fail"; else ok "cut mid-member: exits non-zero"; fi
check "cut mid-member: dest untouched" unchanged

# --- 6. Same-size corruption is caught by the manifest hashes ----------------------------------------
rm -f "$SRV/appdata/$n"
make_backup
n=$(newest_srv)
off=$(member_offset "$SRV/appdata/$n" files.tar.gz)
printf 'XXXXXXXX' | dd of="$SRV/appdata/$n" bs=1 seek=$((off + 512 + 20)) conv=notrunc status=none
if run_pull; then bad "bit flip: should fail"; else ok "bit flip: exits non-zero"; fi
check "bit flip: reason is a hash mismatch" grep -q 'bad-hash' "$T/out.log"
check "bit flip: dest untouched" unchanged

# --- 6b. The manifest, not a fixed member count, decides: a dropped or swapped member is caught ---
rm -f "$SRV/appdata/$n"
make_backup
n=$(newest_srv)
rm -rf "$T/re" && mkdir -p "$T/re" && tar -xf "$SRV/appdata/$n" -C "$T/re"
rm "$T/re/dashboard.tar.gz"
(cd "$T/re" && tar -cf "$SRV/appdata/$n" sqlite files.tar.gz notify.tar.gz MANIFEST.sha256)
if run_pull; then bad "dropped dashboard member: should fail"; else ok "dropped dashboard member: exits non-zero"; fi
check "dropped dashboard member: named as missing" grep -q "missing=\['dashboard.tar.gz'\]" "$T/out.log"
check "dropped dashboard member: dest untouched" unchanged
rm -f "$SRV/appdata/$n"
make_backup
n=$(newest_srv)
rm -rf "$T/re" && mkdir -p "$T/re/other" && tar -xf "$SRV/appdata/$n" -C "$T/re"
echo '{"jellyfinApiKey":"swapped"}' >"$T/re/other/settings.json"
tar -czf "$T/re/dashboard.tar.gz" -C "$T/re/other" .
(cd "$T/re" && tar -cf "$SRV/appdata/$n" sqlite files.tar.gz dashboard.tar.gz notify.tar.gz MANIFEST.sha256)
if run_pull; then bad "swapped dashboard member: should fail"; else ok "swapped dashboard member: exits non-zero"; fi
check "swapped dashboard member: named as a bad hash" grep -q "bad-hash=\['dashboard.tar.gz'\]" "$T/out.log"
check "swapped dashboard member: dest untouched" unchanged

# --- 7. An already-pulled archive that goes bad on the server never replaces the good copy ----------
rm -f "$SRV/appdata/$n"
check "recovery pull exits 0" run_pull
old=$(srv_list | head -n 1)
sha_before=$(sha256sum <"$DEST/appdata/$old")
truncate -s 10240 "$SRV/appdata/$old"
if run_pull; then bad "bad re-sync of a kept archive: should fail"; else ok "bad re-sync of a kept archive: exits non-zero"; fi
check "kept archive: reason given" grep -q 'differs from the copy already kept' "$T/out.log"
check "kept archive: good copy still in dest, byte for byte" [ "$(sha256sum <"$DEST/appdata/$old")" = "$sha_before" ]
rm -f "$SRV/appdata/$old"

# --- 8. The server's in-progress work dir (root 0700) is skipped ----------------------------------
mkdir -p "$SRV/.work.abc123" && echo partial >"$SRV/.work.abc123/out.tar" && chmod 0700 "$SRV/.work.abc123"
chmod 0000 "$SRV/.work.abc123"
check "work dir present: pull exits 0" run_pull
check "work dir present: not in staging" [ ! -e "$DEST/.incoming/.work.abc123" ]
check "work dir present: not in dest" [ ! -e "$DEST/.work.abc123" ]
chmod 0700 "$SRV/.work.abc123" && rm -rf "$SRV/.work.abc123"

# --- 9. Stale server: archives kept, but the unit fails loudly ----------------------------------------
echo 2020-01-01T00:00:00Z >"$SRV/LAST_OK"
touch -d 2020-01-01T00:00:00Z "$SRV/LAST_OK" # same size: make sure rsync's size+mtime check sees it
if run_pull; then bad "stale LAST_OK: should fail"; else ok "stale LAST_OK: exits non-zero"; fi
check "stale LAST_OK: message names the timer" grep -q 'homelab-backup.timer' "$T/out.log"
check "stale LAST_OK: archives still promoted" [ -z "$(comm -13 <(dest_list) <(srv_list))" ]
echo garbage >"$SRV/LAST_OK"
touch -d 2020-01-02T00:00:00Z "$SRV/LAST_OK"
if run_pull; then bad "garbage LAST_OK: should fail"; else ok "garbage LAST_OK: exits non-zero"; fi
check "garbage LAST_OK: clear message" grep -q 'not a timestamp' "$T/out.log"
make_backup # fresh LAST_OK again

# --- 10. Transfer failure leaves dest alone ------------------------------------------------------------
snapshot
touch "$T/ssh.down"
if run_pull; then bad "ssh down: should fail"; else ok "ssh down: exits non-zero"; fi
check "ssh down: reason is rsync" grep -q 'rsync exited' "$T/out.log"
check "ssh down: dest untouched" unchanged
rm -f "$T/ssh.down"
check "back up: pull exits 0" run_pull
check "summary counts the archives kept in dest" grep -q "$(dest_list | wc -l) archive(s) kept" "$T/out.log"

# --- 11. The server's state never removes good copies here ------------------------------------------
all_kept() { [ -z "$(comm -23 "$T/had" <(dest_list))" ]; }
dest_list >"$T/had"
rm -f "$SRV"/appdata/* "$SRV/LAST_OK"
make_backup # a rebuilt server: one new archive, nothing else
check "rebuilt server: pull exits 0" run_pull
check "rebuilt server: every older copy kept" all_kept
check "rebuilt server: the new archive arrived" [ -e "$DEST/appdata/$(newest_srv)" ]

dest_list >"$T/had"
cp "$DEST/LAST_OK" "$T/last_ok.before"
rm -f "$SRV"/appdata/*
make_backup
truncate -s 5000 "$SRV/appdata/$(newest_srv)"
if run_pull; then bad "only archive is bad: should fail"; else ok "only archive is bad: exits non-zero"; fi
check "only archive is bad: every copy kept" [ "$(dest_list)" = "$(cat "$T/had")" ]
check "only archive is bad: LAST_OK not advanced" cmp -s "$DEST/LAST_OK" "$T/last_ok.before"

mv "$SRV/appdata" "$T/aside"
ln -s "$T/aside" "$SRV/appdata"
if run_pull; then bad "archive dir is not a directory: should fail"; else ok "archive dir is not a directory: exits non-zero"; fi
check "archive dir is not a directory: every copy kept" [ "$(dest_list)" = "$(cat "$T/had")" ]
check "archive dir is not a directory: dest keeps a real directory" [ ! -L "$DEST/appdata" ]
rm "$SRV/appdata"
mv "$T/aside" "$SRV/appdata"

rm -f "$SRV"/appdata/*
make_backup
echo note >"$SRV/appdata/other.txt"
echo note >"$SRV/other.txt"
check "unexpected files: pull exits 0" run_pull
check "unexpected files: not copied" [ -z "$(find "$DEST" -name other.txt)" ]
rm -f "$SRV/appdata/other.txt" "$SRV/other.txt"

# --- 12. Pruning: beyond the newest N *and* older than the minimum age, and only after a clean run ---
rm -rf "$DEST/appdata" "$DEST/.incoming/appdata"
rm -f "$SRV"/appdata/*
mkdir -p "$DEST/appdata"
make_backup
n=$(newest_srv)
recent="appdata-$(date -u -d '3 days ago' +%Y%m%dT%H%M%SZ).tar"
for a in appdata-2020010{1,2,3,4}T000000Z.tar appdata-20200105T000000Z.partial.tar "$recent"; do
  cp "$SRV/appdata/$n" "$DEST/appdata/$a"
done
dest_list >"$T/had"
touch "$T/ssh.down"
run_pull PULL_KEEP=1 PULL_MIN_AGE_DAYS=30 || true
rm -f "$T/ssh.down"
check "prune: nothing removed after a failed run" [ "$(dest_list)" = "$(cat "$T/had")" ]
check "prune: pull exits 0" run_pull PULL_KEEP=3 PULL_MIN_AGE_DAYS=30
check "prune: the newest 3 complete archives stay, however old" \
  [ "$(dest_list)" = "$(printf '%s\n' appdata-20200104T000000Z.tar "$recent" "$n")" ]
check "prune: pull with keep 1 exits 0" run_pull PULL_KEEP=1 PULL_MIN_AGE_DAYS=30
check "prune: an archive younger than the minimum age stays" [ "$(dest_list)" = "$(printf '%s\n' "$recent" "$n")" ]
if run_pull PULL_KEEP=0; then bad "PULL_KEEP=0: should fail"; else ok "PULL_KEEP=0: refused"; fi

# --- 13. A kept copy that went bad is repaired from a good one on the server --------------------------
rm -rf "$DEST/appdata" "$DEST/.incoming/appdata"
rm -f "$SRV"/appdata/*
make_backup
n=$(newest_srv)
check "repair: first pull exits 0" run_pull
truncate -s 5000 "$DEST/appdata/$n" # staging holds the same file, so it is fetched again
check "repair: pull exits 0" run_pull
check "repair: the kept copy is the server's again" cmp -s "$SRV/appdata/$n" "$DEST/appdata/$n"
check "repair: logged" grep -q "$n: the kept copy was damaged; replaced" "$T/out.log"
check "repair: no second copy on disk" [ "$DEST/appdata/$n" -ef "$DEST/.incoming/appdata/$n" ]
truncate -s 5000 "$DEST/appdata/$n"
snapshot
truncate -s 6000 "$SRV/appdata/$n"
if run_pull; then bad "repair: both copies bad: should fail"; else ok "repair: both copies bad: exits non-zero"; fi
check "repair: both copies bad: the kept one is left as it was" unchanged

# --- 14. Only regular files count as archives; anything else is rejected and the rest goes on ---------
rm -rf "$DEST/appdata" "$DEST/.incoming/appdata"
rm -f "$SRV"/appdata/*
make_backup
n=$(newest_srv)
odd() { # odd WHAT: a pull next to one entry that isn't a regular file
  local rc=0
  rm -rf "$DEST/appdata"
  run_pull || rc=$?
  check "$1: exits non-zero" [ "$rc" -eq 1 ]
  check "$1: counted as rejected" grep -q 'pull FAILED: 1 archive(s)' "$T/out.log"
  check "$1: the good archive is still kept, and nothing else" [ "$(find "$DEST/appdata" -mindepth 1 -printf '%f\n')" = "$n" ]
  check "$1: the pull is recorded" [ -s "$DEST/.last_pull" ]
  check "$1: gone from staging" [ "$(find "$DEST/.incoming/appdata" -mindepth 1 -printf '%f\n')" = "$n" ]
  rm -f "$DEST/.last_pull"
}
rm -f "$DEST/.last_pull"
mkdir "$SRV/appdata/appdata-20990101T000000Z.tar"
odd "a directory"
rmdir "$SRV/appdata/appdata-20990101T000000Z.tar"
mkfifo "$SRV/appdata/appdata-20990101T000000Z.tar"
odd "a FIFO"
rm "$SRV/appdata/appdata-20990101T000000Z.tar"
ln -s "$n" "$SRV/appdata/appdata-20990101T000000Z.tar"
odd "a symlink"
rm "$SRV/appdata/appdata-20990101T000000Z.tar"
mkdir -p "$DEST/.incoming/appdata"
mkfifo "$DEST/.incoming/appdata/appdata-20990101T000000Z.tar" # left in staging by an earlier version
check "a FIFO left in staging: cleared, pull exits 0" timeout 60 env HOME="$T/home" PULL_USER=backuppull \
  PULL_HOST=server.invalid PULL_KEY='~/.ssh/pull_key' PULL_DEST='~/backups/v2' PULL_SSH="$T/fakessh" bash "$PULL"
mkdir "$DEST/appdata/x" && mv "$DEST/appdata/$n" "$DEST/appdata/x/" && mv "$DEST/appdata/x" "$DEST/appdata/$n"
if run_pull; then bad "kept path is a directory: should fail"; else ok "kept path is a directory: exits non-zero"; fi
check "kept path is a directory: left as it was" [ "$(ls "$DEST/appdata/$n")" = "$n" ]

# --- 15. Partial archives stay bounded while the server has no complete success ------------------------
rm -rf "$DEST/appdata" "$DEST/.incoming/appdata"
rm -f "$SRV"/appdata/*
mkdir -p "$DEST/appdata"
make_backup
n=$(newest_srv)
young=()
for d in 5 4 3 2; do young+=("appdata-$(date -u -d "$d days ago" +%Y%m%dT%H%M%SZ).partial.tar"); done
for a in appdata-2020010{1,2,3}T000000Z.tar appdata-20200105T000000Z.partial.tar "${young[@]}"; do
  cp "$SRV/appdata/$n" "$DEST/appdata/$a"
done
echo 2020-01-01T00:00:00Z >"$SRV/LAST_OK"
touch -d 2020-01-03T00:00:00Z "$SRV/LAST_OK"
if run_pull PULL_KEEP=2; then bad "partials, stale LAST_OK: should fail"; else ok "partials, stale LAST_OK: exits non-zero"; fi
check "partials, stale LAST_OK: the newest 2 partial ones kept, every complete one kept" \
  [ "$(dest_list)" = "$(printf '%s\n' appdata-2020010{1,2,3}T000000Z.tar "${young[@]:2}" "$n" | sort)" ]
check "partials, stale LAST_OK: age counts too" sh -c '! ls "$1" | grep -q 20200105' _ "$DEST/appdata"
for a in "${young[@]:0:2}"; do cp "$SRV/appdata/$n" "$DEST/appdata/$a"; done
dest_list >"$T/had"
echo junk >"$SRV/appdata/appdata-20200101T000001Z.tar"
if run_pull PULL_KEEP=2; then bad "partials, one rejected: should fail"; else ok "partials, one rejected: exits non-zero"; fi
check "partials, one rejected: nothing removed" [ "$(dest_list)" = "$(cat "$T/had")" ]
rm "$SRV/appdata/appdata-20200101T000001Z.tar"

echo
echo "pull tests: $PASS passed, $FAILS failed"
[ "$FAILS" -eq 0 ]

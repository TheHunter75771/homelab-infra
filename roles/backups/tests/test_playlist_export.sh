#!/usr/bin/env bash
# Local test for files/homelab-playlist-export.sh: runs the real script against a temp tree
# with a fake `docker` that behaves like `docker exec navidrome navidrome pls ...` (Navidrome
# v0.65.0 cmd/pls.go: `pls list -f json` prints a JSON array; `pls export -o DIR` needs DIR
# to exist, writes one <name>.m3u per playlist, prints `Exported N playlists to DIR`, and
# exits 1 with "There must be at least one admin user" when there is no admin).
#   bash roles/backups/tests/test_playlist_export.sh
# sh -c bodies are single-quoted on purpose (they read "$1").
# shellcheck disable=SC2016
set -euo pipefail
export LC_ALL=C

HERE=$(cd "$(dirname "$0")" && pwd)
SCRIPT="$HERE/../files/homelab-playlist-export.sh"
T=$(mktemp -d)
trap 'chmod -R u+rwX "$T" 2>/dev/null || true; rm -rf "$T"' EXIT

PASS=0
FAILS=0
ok() { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
bad() { FAILS=$((FAILS + 1)); printf 'FAIL %s\n' "$1"; }
check() {
  local what=$1
  shift
  if "$@"; then ok "$what"; else bad "$what"; fi
}

APP="$T/data/navidrome" # the host dir mounted at /data in the container
OUT="$APP/playlists-export"
UID_=$(id -u)
GID_=$(id -g)

# The fake docker. FAKE_* settings come from the environment of each run:
#   FAKE_RUNNING   what `docker inspect -f {{.State.Running}}` prints ("" = no such container)
#   FAKE_PLS       playlist names, one per line (the JSON list and the export use them)
#   FAKE_MODE      ok | noadmin | exportfail | partial | badcount | nosummary | badlist | hang
cat >"$T/docker" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"$FAKE_LOG"
case $1 in
  inspect)
    if [ -z "${FAKE_RUNNING:-}" ]; then echo "Error: No such object: navidrome" >&2; exit 1; fi
    printf '%s\n' "$FAKE_RUNNING"
    exit 0
    ;;
  exec) ;;
  *) echo "fake docker: unexpected $1" >&2; exit 2 ;;
esac
shift
[ "$1" = --user ] || { echo "fake docker: no --user" >&2; exit 2; }
shift 2
[ "$1" = navidrome ] && [ "$2" = navidrome ] && [ "$3" = --nobanner ] && [ "$4" = pls ] || { echo "fake docker: bad argv" >&2; exit 2; }
shift 4
mode=${FAKE_MODE:-ok}
echo 'time="x" level=info msg="Loading configuration file"' >&2
if [ "$mode" = noadmin ]; then
  echo 'time="x" level=fatal msg="There must be at least one admin user to run this command."' >&2
  exit 1
fi
if [ "$mode" = hang ]; then sleep 5; fi
mapfile -t names < <(printf '%s' "${FAKE_PLS:-}" | sed '/^$/d')
case $1 in
  list)
    if [ "$mode" = badlist ]; then echo 'playlist id,playlist name'; exit 0; fi
    printf '%s\n' "${names[@]+"${names[@]}"}" | jq -Rsc 'split("\n") | map(select(length > 0)) | map({id: ., name: ., ownerName: "u", ownerId: "u", public: false})'
    ;;
  export)
    [ "$2" = -o ] || exit 2
    dir=$FAKE_APP${3#/data}
    if [ ! -d "$dir" ]; then echo 'level=fatal msg="Output path must be an existing directory"' >&2; exit 1; fi
    if [ "$mode" = exportfail ]; then echo 'level=fatal msg="Failed to retrieve playlists"' >&2; exit 1; fi
    n=0
    for name in "${names[@]+"${names[@]}"}"; do
      if [ "$mode" = partial ] && [ "$n" -ge 1 ]; then
        echo 'level=error msg="Error writing playlist"' >&2
        continue
      fi
      if [ "$mode" = badcount ] && [ "$n" -ge 1 ]; then n=$((n + 1)); continue; fi
      printf '#EXTM3U\n#PLAYLIST:%s\n/music/a.flac\n' "$name" >"$dir/$name.m3u"
      chmod 0600 "$dir/$name.m3u"
      echo "Exported \"$name\" to $3/$name.m3u"
      n=$((n + 1))
    done
    [ "$mode" = nosummary ] || printf '\nExported %d playlists to %s\n' "$n" "$3"
    ;;
  *) exit 2 ;;
esac
EOF
chmod +x "$T/docker"
printf '#!/bin/sh\nprintf "%%s\\n" "$*" >>"%s/notify.log"\n' "$T" >"$T/notify"
chmod +x "$T/notify"

setup() {
  chmod -R u+rwX "$T/data" 2>/dev/null || true
  rm -rf "$T/data" "$T/victim"
  mkdir -p "$APP"
  : >"$T/notify.log"
  : >"$T/docker.log"
}

run_export() { # extra VAR=value pairs may be passed
  local rc=0
  env APP_DIR="$APP" CONTAINER=navidrome CONTAINER_DATA=/data EXPORT_NAME=playlists-export \
    OWNER_UID="$UID_" OWNER_GID="$GID_" EXEC_TIMEOUT=30 DOCKER="$T/docker" NOTIFY_BIN="$T/notify" \
    FAKE_LOG="$T/docker.log" FAKE_APP="$APP" FAKE_RUNNING=true FAKE_MODE=ok \
    FAKE_PLS=$'Road Trip\nGym\nCar - Daily' "$@" \
    bash "$SCRIPT" >"$T/out.log" 2>&1 || rc=$?
  return "$rc"
}

listing() { find "$OUT" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null | sort | tr '\n' '|'; }
no_stage() { [ ! -e "$APP/.playlists-export.new" ]; }
nothing_pushed() { [ ! -s "$T/notify.log" ]; }

# --- 1. Not deployed / not running: no-op, exit 0, logged -----------------------------------
setup
check "not running: exits 0" run_export FAKE_RUNNING=false
check "not running: logged" grep -q 'container navidrome is not running; nothing exported' "$T/out.log"
check "not running: no exec, no dirs" sh -c '! grep -q "^exec" "$1" && [ ! -e "$2" ]' _ "$T/docker.log" "$OUT"
check "not running: no push" nothing_pushed
setup
check "no such container: exits 0" run_export FAKE_RUNNING=
check "no such container: logged" grep -q 'is not running' "$T/out.log"
setup
check "docker not installed: exits 0" run_export DOCKER="$T/no-such-docker"
check "docker not installed: logged" grep -q 'docker is not installed; nothing exported' "$T/out.log"
setup
rm -rf "$APP"
check "app dir missing: exits 0" run_export
check "app dir missing: logged, nothing created" sh -c 'grep -q "does not exist yet" "$1" && [ ! -e "$2" ]' _ "$T/out.log" "$APP"

# --- 2. No Navidrome admin yet (first-run window): no-op ------------------------------------
setup
mkdir -p "$OUT" && echo keep >"$OUT/Old.m3u"
check "no admin: exits 0" run_export FAKE_MODE=noadmin
check "no admin: logged" grep -q 'Navidrome has no admin user yet; nothing exported' "$T/out.log"
check "no admin: no push" nothing_pushed
check "no admin: earlier export untouched, staging gone" sh -c '[ "$(cat "$1/Old.m3u")" = keep ]' _ "$OUT"
check "no admin: staging removed" no_stage

# --- 3. Happy path ---------------------------------------------------------------------------
setup
check "export: exits 0" run_export
check "export: one file per playlist" [ "$(listing)" = "Car - Daily.m3u|Gym.m3u|Road Trip.m3u|" ]
check "export: logged with the count" grep -qx 'playlist export ok: 3 playlist(s)' "$T/out.log"
check "export: staging removed" no_stage
check "export: no push" nothing_pushed
check "export: dir created 0750 with the app owner" [ "$(stat -c '%a %u:%g' "$OUT")" = "750 $UID_:$GID_" ]
check "export: file content is the M3U" grep -qx '#PLAYLIST:Road Trip' "$OUT/Road Trip.m3u"
check "exec runs as the app user" grep -q "^exec --user $UID_:$GID_ navidrome navidrome --nobanner pls export -o /data/.playlists-export.new$" "$T/docker.log"
check "exec counts first with pls list -f json" grep -q "^exec --user $UID_:$GID_ navidrome navidrome --nobanner pls list -f json$" "$T/docker.log"

# --- 4. A later run follows deletes and renames; other files are left alone -----------------
echo notes >"$OUT/README.txt"
chmod 0755 "$OUT"
check "rerun: exits 0" run_export FAKE_PLS=$'Gym\nRoad Trip 2'
check "rerun: deleted/renamed playlists' files are gone" [ "$(listing)" = "Gym.m3u|README.txt|Road Trip 2.m3u|" ]
check "rerun: existing dir mode left alone (owned by stacks)" [ "$(stat -c '%a' "$OUT")" = 755 ]
check "zero playlists: exits 0" run_export FAKE_PLS=
check "zero playlists: no M3U left, other file kept" [ "$(listing)" = "README.txt|" ]
check "zero playlists: logged" grep -qx 'playlist export ok: 0 playlist(s)' "$T/out.log"

# --- 5. Failures: exit 1, push with --tag playlist-export, last good set untouched ----------
fail_case() { # NAME EXPECTED-BODY-REGEX VAR=value...
  local name=$1 body=$2
  shift 2
  setup
  mkdir -p "$OUT" && echo keep >"$OUT/Old.m3u"
  if run_export "$@"; then bad "$name: should fail"; else ok "$name: exits non-zero"; fi
  check "$name: pushed with --tag playlist-export" \
    grep -qE -- "^--tag playlist-export --title Playlist export failed --body $body$" "$T/notify.log"
  check "$name: push body has no paths" sh -c '! grep -qF "$1" "$2"' _ "$T" "$T/notify.log"
  check "$name: last good export untouched" [ "$(listing)" = "Old.m3u|" ]
  check "$name: staging removed" no_stage
}
fail_case "export error" 'navidrome pls export failed \(exit 1\)' FAKE_MODE=exportfail
fail_case "playlist not written" 'only 1 of 3 playlists exported' FAKE_MODE=partial
fail_case "count mismatch" 'playlist export wrote 1 file\(s\) but reported 3' FAKE_MODE=badcount
fail_case "no summary" 'navidrome pls export gave no summary' FAKE_MODE=nosummary
fail_case "bad list" 'navidrome pls list gave no playlist list' FAKE_MODE=badlist
fail_case "hung CLI" 'navidrome pls list failed \(exit 124\)' FAKE_MODE=hang EXEC_TIMEOUT=1
fail_case "bad owner" 'OWNER_UID/OWNER_GID must be numeric' OWNER_UID=mediasvc
setup
run_export FAKE_MODE=exportfail || true
check "journal has the CLI's message" grep -q 'Failed to retrieve playlists' "$T/out.log"

# --- 6. Planted links and wrong owners in the app dir (writable by the app's user) ---------
refuse_case() { # NAME BODY-REGEX VAR=value...
  local name=$1 body=$2
  shift 2
  if run_export "$@"; then bad "$name: should fail"; else ok "$name: exits non-zero"; fi
  check "$name: pushed with --tag playlist-export" \
    grep -qE -- "^--tag playlist-export --title Playlist export failed --body $body$" "$T/notify.log"
  check "$name: no navidrome command ran" sh -c '! grep -q "^exec" "$1"' _ "$T/docker.log"
}
setup
mkdir -p "$T/victim" && echo precious >"$T/victim/Gym.m3u"
ln -s "$T/victim" "$OUT"
refuse_case "export dir is a symlink" 'the export dir is a symlink or not a directory; refusing'
check "export dir is a symlink: link and its target untouched" \
  sh -c '[ -L "$1" ] && [ "$(cat "$2/Gym.m3u")" = precious ] && [ "$(ls "$2")" = Gym.m3u ]' _ "$OUT" "$T/victim"
setup
mkdir -p "$T/victim" && echo precious >"$T/victim/keep"
ln -s "$T/victim" "$APP/.playlists-export.new"
refuse_case "staging dir is a symlink" 'the staging dir is a symlink or not a directory; refusing'
check "staging dir is a symlink: link and its target untouched" \
  sh -c '[ -L "$1" ] && [ "$(cat "$2/keep")" = precious ] && [ "$(ls "$2")" = keep ]' _ "$APP/.playlists-export.new" "$T/victim"
setup
echo file >"$OUT"
refuse_case "export dir is a file" 'the export dir is a symlink or not a directory; refusing'
setup
mkdir -p "$OUT"
refuse_case "export dir has another owner" 'the export dir is not owned by the app user; refusing' OWNER_GID=$((GID_ + 1))
setup
mkdir -p "$APP/.playlists-export.new"
refuse_case "staging dir has another owner" 'the staging dir is not owned by the app user; refusing' OWNER_UID=$((UID_ + 1))

# Links inside the export dir: replaced or removed as links, never followed.
setup
mkdir -p "$OUT" "$T/victim"
echo precious >"$T/victim/a"
echo precious >"$T/victim/b"
echo precious >"$T/victim/c"
ln -s "$T/victim/a" "$OUT/Gym.m3u"      # same name as a playlist
ln -s "$T/victim/b" "$OUT/Deleted.m3u"  # no such playlist any more
ln -s "$T/victim/c" "$OUT/notes.txt"    # not an export file: left alone
ln -s "$T/victim" "$OUT/Road Trip.m3u"  # a link to a directory with a playlist's name
check "links in export dir: exits 0" run_export
check "links in export dir: link targets untouched" \
  sh -c 'for f in a b c; do [ "$(cat "$1/$f")" = precious ] || exit 1; done; [ "$(ls "$1")" = "$(printf "a\nb\nc")" ]' _ "$T/victim"
check "links in export dir: playlist names are now regular files" \
  sh -c '[ -f "$1/Gym.m3u" ] && [ ! -L "$1/Gym.m3u" ] && [ -f "$1/Road Trip.m3u" ] && [ ! -L "$1/Road Trip.m3u" ]' _ "$OUT"
check "links in export dir: a stale link is removed, others kept" \
  sh -c '[ ! -e "$1/Deleted.m3u" ] && [ ! -L "$1/Deleted.m3u" ] && [ -L "$1/notes.txt" ]' _ "$OUT"
check "links in export dir: Gym.m3u holds the export" grep -qx '#PLAYLIST:Gym' "$OUT/Gym.m3u"

# --- 7. Missing notifier: still fails, says so --------------------------------------------
setup
if run_export FAKE_MODE=exportfail NOTIFY_BIN="$T/no-notify"; then bad "no notifier: should fail"; else ok "no notifier: exits non-zero"; fi
check "no notifier: logged" grep -q 'failure not pushed' "$T/out.log"

echo
echo "playlist export tests: $PASS passed, $FAILS failed"
[ "$FAILS" -eq 0 ]

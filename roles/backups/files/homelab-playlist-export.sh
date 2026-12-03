#!/usr/bin/env bash
# homelab-playlist-export: nightly plain-text (M3U) copy of every Navidrome playlist, so the
# 03:30 app-data backup (homelab-backup) holds the playlists as files, not only inside
# navidrome.db. Installed by the Ansible role `backups` (docs/CONTRACTS.md §16.7), run by
# homelab-playlist-export.timer before the backup.
#
# Uses Navidrome's own CLI (cmd/pls.go, v0.65.0): inside the running container,
#   navidrome --nobanner pls list -f json      every playlist of every user (admin context)
#   navidrome --nobanner pls export -o <dir>   one <name>.m3u per playlist into an EXISTING dir
# The CLI reads the same /data database as the server; it needs at least one admin user.
#
# Steps:
#   1. No-op (exit 0, logged) when Docker or the container is not running, or the app dir
#      does not exist yet (music stack not deployed), or Navidrome has no admin user yet.
#   2. Export into a fresh staging dir $APP_DIR/.playlists-export.new (mounted at
#      $CONTAINER_DATA in the container), as $OWNER_UID:$OWNER_GID.
#   3. Check the export: Navidrome's "Exported N playlists" line, N files on disk, and N not
#      below the playlist count from `pls list` (a playlist that failed to write is only
#      logged by Navidrome, not reported in its exit code).
#   4. Replace the *.m3u files in $APP_DIR/$EXPORT_NAME/ with the new set (a deleted playlist's
#      file goes away; other files are left alone). The old set stays untouched on failure.
# $APP_DIR is writable by the app's user, so every file operation inside it runs with that
# user's rights (setpriv, when started as root), the staging and export dirs must be real
# directories owned $OWNER_UID:$OWNER_GID (a symlink or a wrong owner fails the run), and no
# step follows a symlink.
# On failure: exit 1 and `homelab-notify --tag playlist-export`.
#
# Every setting can be overridden from the environment (the systemd unit sets them; the
# role's tests point them at a temp dir and a fake docker).
set -Eeuo pipefail
umask 027
export LC_ALL=C

APP_DIR=${APP_DIR:-/srv/homelab/data/navidrome}
CONTAINER=${CONTAINER:-navidrome}
CONTAINER_DATA=${CONTAINER_DATA:-/data}
EXPORT_NAME=${EXPORT_NAME:-playlists-export}
OWNER_UID=${OWNER_UID:-1001}
OWNER_GID=${OWNER_GID:-1002}
EXEC_TIMEOUT=${EXEC_TIMEOUT:-600}
DOCKER=${DOCKER:-docker}
NOTIFY_BIN=${NOTIFY_BIN:-/usr/local/bin/homelab-notify}

# Navidrome's message when no admin user exists yet (cmd/utils.go getAdminContext).
NO_ADMIN_MSG='There must be at least one admin user'
STAGE_NAME=".$EXPORT_NAME.new"

STAGE=""
WORK=""
pub="unexpected error"    # path-free summary: the push body
reason="unexpected error" # full detail: journal only

log() { printf '%s\n' "$*"; }

# fail SUMMARY [DETAIL]: SUMMARY must hold no paths or secrets; DETAIL is journal-only.
fail() {
  pub=$1
  reason=$1${2:+: $2}
  exit 1
}

notify_failure() {
  local rc=0
  if [ ! -x "$NOTIFY_BIN" ]; then
    log "notifier $NOTIFY_BIN is missing; failure not pushed" >&2
    return 0
  fi
  "$NOTIFY_BIN" --tag playlist-export --title "Playlist export failed" --body "$1" || rc=$?
  if [ "$rc" -ne 0 ]; then
    log "homelab-notify exited $rc" >&2
  fi
}

on_exit() {
  local rc=$?
  if [ -n "$STAGE" ]; then as_owner rm -rf -- "$STAGE" || true; fi
  if [ -n "$WORK" ]; then rm -rf -- "$WORK" || true; fi
  if [ "$rc" -ne 0 ]; then
    log "playlist export FAILED: $reason" >&2
    notify_failure "${pub:0:300}"
  fi
  exit "$rc"
}

trap on_exit EXIT
trap 'pub="unexpected error (line $LINENO)"; reason="failed at line $LINENO: $BASH_COMMAND"' ERR
trap 'pub="interrupted by a signal"; reason=$pub; exit 143' TERM INT HUP

# nd OUT ARGS...: run `navidrome --nobanner ARGS...` in the container as the app's user;
# stdout goes to OUT, stderr (Navidrome's log) to OUT.err. Returns the command's exit code.
nd() {
  local out=$1 rc=0
  shift
  timeout "$EXEC_TIMEOUT" "$DOCKER" exec --user "$OWNER_UID:$OWNER_GID" "$CONTAINER" \
    navidrome --nobanner "$@" </dev/null >"$out" 2>"$out.err" || rc=$?
  return "$rc"
}

# as_owner CMD...: run a file operation inside $APP_DIR as $OWNER_UID:$OWNER_GID with no
# supplementary groups, so a link planted there can't turn it into a root write. Unprivileged
# runs (the tests) run CMD as they are.
as_owner() {
  if [ "$(id -u)" -eq 0 ]; then
    setpriv --reuid "$OWNER_UID" --regid "$OWNER_GID" --clear-groups -- "$@"
  else
    "$@"
  fi
}

# check_dir PATH LABEL: if PATH exists at all, it must be a real directory (not a symlink)
# owned $OWNER_UID:$OWNER_GID. Otherwise the run fails and pushes.
check_dir() {
  local own
  [ -e "$1" ] || [ -L "$1" ] || return 0
  if [ -L "$1" ] || [ ! -d "$1" ]; then
    fail "$2 is a symlink or not a directory; refusing" "$1"
  fi
  own=$(stat -c '%u:%g' -- "$1")
  [ "$own" = "$OWNER_UID:$OWNER_GID" ] ||
    fail "$2 is not owned by the app user; refusing" "$1 is $own, want $OWNER_UID:$OWNER_GID"
}

# no_admin OUT: true when Navidrome refused because no admin user exists yet.
no_admin() { cat -- "$1" "$1.err" 2>/dev/null | grep -qF "$NO_ADMIN_MSG"; }

# detail OUT: the last 300 bytes of a run's stdout + stderr, for the journal.
detail() { cat -- "$1" "$1.err" 2>/dev/null | tail -c 300; }

main() {
  local running rc listed exported on_disk target stage f name
  [[ $OWNER_UID =~ ^[0-9]+$ && $OWNER_GID =~ ^[0-9]+$ ]] || fail "OWNER_UID/OWNER_GID must be numeric"
  [[ $EXEC_TIMEOUT =~ ^[1-9][0-9]*$ ]] || fail "EXEC_TIMEOUT must be a positive integer"
  [[ $EXPORT_NAME =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "EXPORT_NAME must be a plain directory name"

  # 1. Nothing to do yet.
  if ! command -v "$DOCKER" >/dev/null; then
    log "docker is not installed; nothing exported"
    return 0
  fi
  running=$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null) || running=""
  if [ "$running" != true ]; then
    log "container $CONTAINER is not running; nothing exported"
    return 0
  fi
  if [ ! -d "$APP_DIR" ]; then
    log "$APP_DIR does not exist yet; nothing exported"
    return 0
  fi
  command -v jq >/dev/null || fail "jq is not installed"

  WORK=$(mktemp -d)
  target="$APP_DIR/$EXPORT_NAME"
  stage="$APP_DIR/$STAGE_NAME"
  check_dir "$stage" "the staging dir"
  check_dir "$target" "the export dir"
  STAGE=$stage # from here on the EXIT trap removes it
  as_owner rm -rf -- "$STAGE"
  as_owner mkdir -m 0750 -- "$STAGE"

  # 2. Count, then export.
  rc=0
  nd "$WORK/list.out" pls list -f json || rc=$?
  if [ "$rc" -ne 0 ]; then
    if no_admin "$WORK/list.out"; then
      log "Navidrome has no admin user yet; nothing exported"
      return 0
    fi
    fail "navidrome pls list failed (exit $rc)" "$(detail "$WORK/list.out")"
  fi
  # stdout holds only the JSON array (`[]` when there are no playlists).
  listed=$(jq -se 'if length == 1 and (.[0] | type) == "array" then .[0] | length else error("not one array") end' "$WORK/list.out" 2>/dev/null) ||
    fail "navidrome pls list gave no playlist list" "$(detail "$WORK/list.out")"

  rc=0
  nd "$WORK/export.out" pls export -o "$CONTAINER_DATA/$STAGE_NAME" || rc=$?
  if [ "$rc" -ne 0 ]; then
    if no_admin "$WORK/export.out"; then
      log "Navidrome has no admin user yet; nothing exported"
      return 0
    fi
    fail "navidrome pls export failed (exit $rc)" "$(detail "$WORK/export.out")"
  fi

  # 3. Check what was written (only regular files count; links are never moved).
  check_dir "$STAGE" "the staging dir"
  exported=$(sed -n 's/^Exported \([0-9][0-9]*\) playlists to .*/\1/p' "$WORK/export.out" | tail -n 1)
  [ -n "$exported" ] || fail "navidrome pls export gave no summary" "$(detail "$WORK/export.out")"
  on_disk=$(find "$STAGE" -mindepth 1 -maxdepth 1 -type f -name '*.m3u' | wc -l)
  [ "$on_disk" -eq "$exported" ] ||
    fail "playlist export wrote $on_disk file(s) but reported $exported" "$(detail "$WORK/export.out")"
  [ "$exported" -ge "$listed" ] ||
    fail "only $exported of $listed playlists exported" "$(detail "$WORK/export.out")"

  # 4. Swap in the new set: drop the files (or links) of deleted playlists, then move the new
  # files over. rm -f and mv -T replace a link itself, never what it points to.
  check_dir "$target" "the export dir"
  [ -d "$target" ] || as_owner mkdir -m 0750 -- "$target"
  while IFS= read -r -d '' f; do
    name=${f##*/}
    if [ ! -f "$STAGE/$name" ] || [ -L "$STAGE/$name" ]; then as_owner rm -f -- "$f"; fi
  done < <(find "$target" -mindepth 1 -maxdepth 1 '(' -type f -o -type l ')' -name '*.m3u' -print0)
  while IFS= read -r -d '' f; do
    as_owner mv -fT -- "$f" "$target/${f##*/}"
  done < <(find "$STAGE" -mindepth 1 -maxdepth 1 -type f -name '*.m3u' -print0)

  log "playlist export ok: $exported playlist(s)"
}

main "$@"

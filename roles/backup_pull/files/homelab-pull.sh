#!/usr/bin/env bash
# homelab-pull: copy the media server's nightly backup archives to this workstation.
# Installed by the Ansible role `backup_pull` (docs/CONTRACTS.md §8), run by the user timer
# homelab-pull.timer.
#
# The server side only allows a read-only rsync of its backups dir (rrsync -ro), so the
# remote path is empty: "<user>@<host>:" is the root of that dir.
#
# Never lets the server's state remove or replace a good copy here:
#   1. rsync mirrors the server's archives and LAST_OK (regular files by those names, nothing else)
#      into $PULL_DEST/.incoming (staging). Only staging follows the server's deletions. Anything
#      else under an archive's name (directory, link, pipe) counts as a rejected archive.
#   2. Every archive that is new or changed there is checked: `tar -tf` must succeed and its
#      MANIFEST.sha256 (written last by homelab-backup) must be present and match every
#      member. A copy cut short at a member boundary still lists cleanly with tar -tf; the
#      missing manifest is what catches it.
#   3. Each one that passes is added to $PULL_DEST/appdata (a hard link, so no second copy on
#      disk). One that fails is deleted from staging (re-fetched next run). One that differs from
#      the copy already kept under its name replaces it only if the kept copy no longer verifies
#      and the new one does; otherwise it is rejected, too, and the kept copy stays.
#   4. $PULL_DEST/.last_pull gets the time (ISO 8601, UTC) once the newest archive verified;
#      the server's LAST_OK is only carried over then, too.
#   5. Retention, only when nothing was rejected. Partial archives (appdata-*.partial.tar, some
#      database missing) go when they are beyond the newest $PULL_KEEP partial ones or dated more
#      than $PULL_MIN_AGE_DAYS days ago, even while the server has no recent complete success.
#      Complete ones go only after a run without any error, and only when they are beyond the
#      newest $PULL_KEEP complete ones and dated more than $PULL_MIN_AGE_DAYS days ago.
# Exits non-zero (a failed unit in `systemctl --user --failed`) when anything was rejected,
# the transfer failed, or the server's LAST_OK is older than $PULL_MAX_AGE_HOURS.
set -euo pipefail
umask 077
export LC_ALL=C

: "${PULL_USER:?set PULL_USER}" "${PULL_HOST:?set PULL_HOST}" "${PULL_KEY:?set PULL_KEY}" "${PULL_DEST:?set PULL_DEST}"
PULL_KEY=${PULL_KEY/#\~/$HOME}
PULL_DEST=${PULL_DEST/#\~/$HOME}
PULL_DEST=${PULL_DEST%/}
PULL_SSH=${PULL_SSH:-ssh}
PULL_MAX_AGE_HOURS=${PULL_MAX_AGE_HOURS:-48}
PULL_KEEP=${PULL_KEEP:-14}
PULL_MIN_AGE_DAYS=${PULL_MIN_AGE_DAYS:-30}
PULL_SOURCE=${PULL_SOURCE:-"$PULL_USER@$PULL_HOST:"}

STAGE="$PULL_DEST/.incoming"
TMP=""

log() { printf '%s\n' "$*"; }
die() {
  log "pull FAILED: $*" >&2
  exit 1
}
cleanup() { if [ -n "$TMP" ]; then rm -rf -- "$TMP"; fi; }
trap cleanup EXIT

# tar -tf, then every member against MANIFEST.sha256 in one streaming pass (no extraction).
verify_archive() {
  local a=$1
  if ! tar -tf "$a" >/dev/null 2>"$TMP/tar.err"; then
    log "  ${a##*/}: tar -tf failed: $(head -c 200 "$TMP/tar.err")" >&2
    return 1
  fi
  python3 - "$a" <<'PY'
import hashlib, sys, tarfile

def unescape(name):
    # sha256sum escapes "\" and newlines in names (and then prefixes the line with "\").
    out, i = [], 0
    while i < len(name):
        if name[i] == "\\" and i + 1 < len(name):
            out.append({"n": "\n", "r": "\r", "\\": "\\"}.get(name[i + 1], name[i + 1]))
            i += 2
        else:
            out.append(name[i])
            i += 1
    return "".join(out)

path = sys.argv[1]
label = path.rsplit("/", 1)[-1]
try:
    got, manifest = {}, None
    with tarfile.open(path, mode="r:") as tf:
        for m in tf:
            if not m.isfile():
                continue
            f = tf.extractfile(m)
            if m.name == "MANIFEST.sha256":
                manifest = f.read().decode("utf-8")
                continue
            h = hashlib.sha256()
            while chunk := f.read(1 << 20):
                h.update(chunk)
            got[m.name] = h.hexdigest()
    if manifest is None:
        raise ValueError("no MANIFEST.sha256 (archive cut short?)")
    want = {}
    for line in manifest.splitlines():
        if not line:
            continue
        escaped = line.startswith("\\")
        if escaped:
            line = line[1:]
        digest, sep, name = line.partition(" ")
        if not sep or len(digest) != 64:
            raise ValueError(f"malformed manifest line: {line[:80]!r}")
        name = name[1:] if name[:1] in (" ", "*") else name
        want[unescape(name) if escaped else name] = digest
    missing = sorted(set(want) - set(got))
    extra = sorted(set(got) - set(want))
    wrong = sorted(n for n in want if n in got and got[n] != want[n])
    if missing or extra or wrong:
        raise ValueError(f"manifest mismatch: missing={missing[:3]} unlisted={extra[:3]} bad-hash={wrong[:3]}")
    print(f"  {label}: verified {len(want)} members")
except (tarfile.TarError, OSError, EOFError, ValueError, UnicodeDecodeError) as e:
    print(f"  {label}: REJECTED: {e}", file=sys.stderr)
    sys.exit(1)
PY
}

# prune partial|complete: see step 5 above. "z" sorts after every real stamp, so an unusual name
# never counts as old. What staging still holds stays: it would only be added again next run.
prune() {
  local kind=$1 cutoff a stamp i old beyond
  local -a all=()
  cutoff=$(date -u -d "$PULL_MIN_AGE_DAYS days ago" +%Y%m%dT%H%M%SZ)
  shopt -s nullglob
  case $kind in
    partial) all=("$PULL_DEST"/appdata/appdata-*Z.partial.tar) ;;
    complete) all=("$PULL_DEST"/appdata/appdata-*Z.tar) ;;
  esac
  shopt -u nullglob
  for ((i = 0; i < ${#all[@]}; i++)); do
    a=${all[i]}
    stamp=${a##*/appdata-}
    stamp=${stamp%%.*}
    [[ $stamp =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || stamp=z
    old=0 beyond=0
    [[ ! $stamp < $cutoff ]] || old=1
    [ "$i" -ge $((${#all[@]} - PULL_KEEP)) ] || beyond=1
    case $kind$old$beyond in partial00 | complete0? | complete10) continue ;; esac
    [ ! "$a" -ef "$STAGE/appdata/${a##*/}" ] || continue
    rm -f -- "$a"
    log "  ${a##*/}: past retention ($PULL_KEEP $kind, $PULL_MIN_AGE_DAYS days); removed"
  done
}

main() {
  local rc=0 a name kept_copy newest="" newest_ok=0 rejected=0 last_ok="" ok_epoch age_h
  local -a staged=() archives=() kept=()

  [[ $PULL_MAX_AGE_HOURS =~ ^[0-9]+$ ]] || die "PULL_MAX_AGE_HOURS must be a whole number"
  [[ $PULL_KEEP =~ ^[1-9][0-9]*$ ]] || die "PULL_KEEP must be a whole number, 1 or more"
  [[ $PULL_MIN_AGE_DAYS =~ ^[0-9]+$ ]] || die "PULL_MIN_AGE_DAYS must be a whole number"
  mkdir -p -- "$STAGE" "$PULL_DEST/appdata"
  [ ! -L "$PULL_DEST/appdata" ] || die "$PULL_DEST/appdata is a symlink; it must be a directory"
  TMP=$(mktemp -d "$PULL_DEST/.tmp.XXXXXX")

  # 1. Mirror into staging. IdentitiesOnly: offer only the pull key (the server allows 3 tries).
  #    The filters leave out all else, the server's in-progress /.work.* too, and --no-links any
  #    symlink, --no-D any device, pipe or socket (rsync names each one it skips; counted below).
  #    Exit 24 = a file vanished mid-run (rotation).
  #    --chmod: the copies hold secrets (VAPID key, app configs), so they stay private here, and
  #    readable to us whatever modes the server has.
  rsync -a --no-links --no-D --delete-after --chmod=Du=rwx,Fu=rw,go= \
    --include=/LAST_OK --include=/appdata/ --include='/appdata/appdata-*.tar' --exclude='*' \
    -e "$PULL_SSH -i '$PULL_KEY' -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=20" \
    "$PULL_SOURCE" "$STAGE/" >"$TMP/rsync.out" || rc=$?
  cat -- "$TMP/rsync.out"
  case $rc in
    0) ;;
    24) log "note: a file vanished on the server during the transfer (rotation); continuing" ;;
    *) die "rsync exited $rc; $PULL_DEST left as it was" ;;
  esac

  # 2. Verify what is new since the last promotion (same inode = already verified) and add it.
  shopt -s nullglob
  staged=("$STAGE"/appdata/appdata-*.tar)
  shopt -u nullglob
  rejected=$(grep -c '^skipping non-regular file "appdata/appdata-.*\.tar"' "$TMP/rsync.out") || true
  for a in "${staged[@]}"; do
    if [ -f "$a" ] && [ ! -L "$a" ]; then
      archives+=("$a")
    else
      log "  ${a##*/}: REJECTED: not a regular file" >&2
      rejected=$((rejected + 1))
      rm -rf -- "$a"
    fi
  done
  [ $((${#archives[@]} + rejected)) -gt 0 ] || die "no archives on the server yet; $PULL_DEST left as it was"
  [ "${#archives[@]}" -eq 0 ] || newest=${archives[-1]##*/}
  for a in "${archives[@]}"; do
    name=${a##*/}
    kept_copy="$PULL_DEST/appdata/$name"
    if [ -L "$kept_copy" ] || { [ -e "$kept_copy" ] && [ ! -f "$kept_copy" ]; }; then
      rc=1
      log "  $name: REJECTED: $kept_copy is in the way and is not a regular file" >&2
    elif [ "$a" -ef "$kept_copy" ]; then
      rc=0
    elif [ -e "$kept_copy" ]; then
      # Fetched again: the same bytes become one file again. Other bytes never replace a good copy.
      rc=0
      if cmp -s -- "$a" "$kept_copy"; then
        ln -f -- "$a" "$kept_copy"
      elif verify_archive "$kept_copy"; then
        rc=1
        log "  $name: REJECTED: differs from the copy already kept" >&2
      elif verify_archive "$a"; then
        ln -- "$a" "$TMP/$name"
        mv -fT -- "$TMP/$name" "$kept_copy"
        log "  $name: the kept copy was damaged; replaced by the server's, which verified"
      else
        rc=1
        log "  $name: REJECTED: neither the server's copy nor the one kept here verifies" >&2
      fi
    else
      rc=0
      verify_archive "$a" || rc=1
      [ "$rc" -ne 0 ] || ln -- "$a" "$kept_copy"
    fi
    if [ "$rc" -ne 0 ]; then
      rejected=$((rejected + 1))
      rm -f -- "$a"
    elif [ "$name" = "$newest" ]; then
      newest_ok=1
    fi
  done

  # 3. Record the pull. LAST_OK only moves together with a verified newest archive.
  if [ "$newest_ok" -eq 1 ]; then
    if [ -f "$STAGE/LAST_OK" ]; then
      cp -- "$STAGE/LAST_OK" "$TMP/LAST_OK"
      mv -f -- "$TMP/LAST_OK" "$PULL_DEST/LAST_OK"
    fi
    date -u +%Y-%m-%dT%H:%M:%SZ >"$TMP/last_pull"
    mv -f -- "$TMP/last_pull" "$PULL_DEST/.last_pull"
  fi
  [ "$rejected" -eq 0 ] || die "$rejected archive(s) failed verification and were not kept (newest: ${newest:-none})"
  prune partial # before the check below, which fails every night while one database stays broken

  # 4. Judge the server's own freshness.
  last_ok=$(head -n 1 "$STAGE/LAST_OK" 2>/dev/null || true)
  [ -n "$last_ok" ] || die "the server has no LAST_OK yet"
  ok_epoch=$(date -u -d "$last_ok" +%s 2>/dev/null) || die "the server's LAST_OK is not a timestamp: ${last_ok:0:40}"
  age_h=$((($(date -u +%s) - ok_epoch) / 3600))
  [ "$age_h" -le "$PULL_MAX_AGE_HOURS" ] ||
    die "the server's last good backup ($last_ok) is ${age_h}h old: is homelab-backup.timer running?"

  # 5. Everything above went well: retention of the complete ones.
  prune complete
  shopt -s nullglob
  kept=("$PULL_DEST"/appdata/appdata-*.tar)
  shopt -u nullglob
  log "pull ok: newest $newest, ${#kept[@]} archive(s) kept, server LAST_OK $last_ok"
}

main "$@"

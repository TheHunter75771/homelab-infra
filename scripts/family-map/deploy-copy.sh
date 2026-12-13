#!/usr/bin/env bash
# Build the family-map deploy copy: PR #18's head + the `voice` branch + voice's uncommitted work, in the worktree.
# The voice checkout is only read (git --no-optional-locks: no index refresh, no lock files). Nothing is pushed.
#
#   deploy-copy.sh [--dry-run] [SRC=~/Dev/homelab-infra] [DST=~/Dev/homelab-infra-fm]
#
# Result: DST on local branch `deploy-fm` with two local commits on top of the PR head:
#   "deploy: merge voice"   (only if voice has commits the PR lacks)
#   "deploy: voice WIP"     (voice's uncommitted tracked changes + untracked, non-ignored files)
# Stops on any conflict and leaves DST as it is so you can look. Re-running rebuilds the branch from scratch.
set -euo pipefail
DRY=0; [ "${1:-}" = "--dry-run" ] && { DRY=1; shift; }
SRC=${1:-$HOME/Dev/homelab-infra}; DST=${2:-$HOME/Dev/homelab-infra-fm}
PR_BRANCH=claude/project-thread-wjh79z; DEPLOY=deploy-fm
g()  { git --no-optional-locks -C "$SRC" "$@"; }
d()  { git -C "$DST" "$@"; }
die(){ echo "deploy-copy: $*" >&2; exit 1; }

[ -d "$SRC/.git" ] || [ -f "$SRC/.git" ] || die "$SRC is not a git checkout"
[ -e "$DST/.git" ] || die "$DST is not a git checkout (make it with: git -C $SRC worktree add --detach $DST)"
[ "$(cd "$SRC" && pwd -P)" != "$(cd "$DST" && pwd -P)" ] || die "SRC and DST are the same folder"
src_branch=$(g rev-parse --abbrev-ref HEAD)
[ -z "$(d status --porcelain --untracked-files=no)" ] || die "$DST has uncommitted changes; commit or discard them first"

d fetch -q origin "$PR_BRANCH"
pr=$(d rev-parse FETCH_HEAD)
src_head=$(g rev-parse HEAD)
# The voice commits must be reachable from DST (true for a `git worktree`; otherwise fetch them from SRC).
d cat-file -e "$src_head^{commit}" 2>/dev/null || d fetch -q "$SRC" "$src_head"
ahead=$(d rev-list --count "$pr..$src_head")
tracked=$(g diff HEAD --name-only | wc -l)
untracked=$(g ls-files --others --exclude-standard | wc -l)
echo "PR head        $pr"
echo "$src_branch head    $src_head ($ahead commit(s) not in the PR)"
echo "uncommitted    $tracked tracked file(s) changed, $untracked untracked file(s)"
if [ "$DRY" = 1 ]; then
  echo "--- tracked changes"; g diff HEAD --stat | tail -n 25
  echo "--- untracked";       g ls-files --others --exclude-standard | head -n 40
  echo "--- would overlap the PR's own changes:"
  comm -12 <( (g diff HEAD --name-only; g ls-files --others --exclude-standard) | sort -u) \
           <(d diff --name-only "$(d merge-base "$pr" "$src_head")" "$pr" | sort -u) || true
  exit 0
fi

d checkout -q -B "$DEPLOY" "$pr"
if [ "$ahead" -gt 0 ]; then
  d merge -q --no-ff --no-edit -m "deploy: merge $src_branch" "$src_head" \
    || die "merge of $src_branch conflicts; see 'git -C $DST status', then 'git -C $DST merge --abort'"
fi
if [ "$tracked" -gt 0 ]; then
  g diff HEAD --binary | d apply --3way --index \
    || die "uncommitted $src_branch changes conflict; see 'git -C $DST status' (undo: git -C $DST reset --hard $DEPLOY)"
fi
if [ "$untracked" -gt 0 ]; then
  while IFS= read -r -d '' f; do
    if [ -e "$DST/$f" ] && ! cmp -s "$SRC/$f" "$DST/$f"; then
      die "untracked $f in $SRC differs from the tracked one in the PR; merge it by hand"
    fi
  done < <(g ls-files --others --exclude-standard -z)
  (cd "$SRC" && git --no-optional-locks ls-files --others --exclude-standard -z | tar --null -T - -cf -) | tar -xf - -C "$DST"
  d add -A
fi
if ! d diff --cached --quiet; then
  d -c user.name=deploy -c user.email=deploy@localhost commit -q -m "deploy: $src_branch WIP (local only, never push)"
fi
echo "OK: $DST is on $DEPLOY = $(d rev-parse --short HEAD). $SRC was only read."
d log --oneline -3

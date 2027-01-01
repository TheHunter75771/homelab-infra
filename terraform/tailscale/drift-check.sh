#!/usr/bin/env bash
# drift-check.sh: does the live tailnet policy match this code? Read-only, never applies.
#
# plan-guard.sh only stops deletes. Here the dangerous plan is an update: the policy is one object,
# so "1 to change" replaces all of it. This check passes on exactly two plans:
#   before adoption:  Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.
#   after adoption:   No changes.
# It prints the summary line only, never the policy (it holds logins).
#
# Exit codes: 0 no drift, 1 drift, 2 or 3 plan-guard's own error.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
rc=0
summary=$("$here/plan-guard.sh") || rc=$?
summary=$(head -n 1 <<<"$summary")
[ -z "$summary" ] || printf '%s\n' "$summary"
[ "$rc" -eq 0 ] || exit "$rc"

case $summary in
"No changes." | "Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.")
  printf 'drift-check: OK, the live policy matches the code\n' >&2
  ;;
*)
  printf 'drift-check: DRIFT, do not apply. Find it with ./policy.py compare (README.md)\n' >&2
  exit 1
  ;;
esac

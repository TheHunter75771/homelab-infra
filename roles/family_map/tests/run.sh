#!/usr/bin/env bash
# Offline test for role family_map (no root, no Docker):
# 1. Python unit tests: the prune script (files/family_map_prune.py) and the role's filter and test plugins.
# 2. test_family_map.yml: preflight passes on good inputs and refuses each bad one (fake `docker` in tests/bin for
#    the host-network check), and the templates render with the contract's settings (docs/CONTRACTS.md §18).
# 3. If a `caddy` binary is on PATH: `caddy validate` on the rendered Caddyfile, then proxy_check.sh runs it against a
#    fake Recorder (identity pinned to the login, only POST /pub, body cap, web map login).
#   roles/family_map/tests/run.sh            (from anywhere; uses the repo's .venv)
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../../.." && pwd)"
(cd "$here" && "$repo/.venv/bin/python" -m unittest -q test_prune test_filters test_alerts test_accounts test_members test_friends_sync)
# The web map's stop and trip logic (files/web/segment.js), when node is installed.
if command -v node >/dev/null 2>&1; then node "$here/test_segment.js"; fi
tmp="$(mktemp -d --suffix=.family-map)"
trap '[ -n "${KEEP:-}" ] || rm -rf "$tmp"' EXIT
export FAMILY_MAP_TEST_NETWORKS="$tmp/networks"
printf 'research 172.29.16.0/28\n' >"$FAMILY_MAP_TEST_NETWORKS"
export PATH="$here/bin:$PATH"
export ANSIBLE_FILTER_PLUGINS="$here/../filter_plugins" ANSIBLE_TEST_PLUGINS="$here/../test_plugins"
cd "$repo"
set +e
"$repo/.venv/bin/ansible-playbook" -i localhost, -c local "$here/test_family_map.yml" -e "test_tmp=$tmp" \
  -e "family_map_docker_defaults_file=$repo/roles/docker/defaults/main.yml" \
  -e family_map_caddy_hash=test -e family_map_nginx_hash=test -e family_map_accounts_hash=test -e family_map_members_hash=test </dev/null >"$tmp/run.log" 2>&1
rc=$?
set -e
tail -n 4 "$tmp/run.log"
if [ "$rc" -ne 0 ]; then
  grep -E 'FAILED|fatal|msg' "$tmp/run.log" | head -n 40
  exit "$rc"
fi
# Each refusal case on its own run, as extra vars over the good inputs.
n="$("$repo/.venv/bin/python" -c 'import sys, yaml; print(len(yaml.safe_load(open(sys.argv[1]))))' "$here/refusal_cases.yml")"
for i in $(seq 0 $((n - 1))); do
  "$repo/.venv/bin/python" - "$here/refusal_cases.yml" "$i" "$tmp/case.json" "$FAMILY_MAP_TEST_NETWORKS" <<'PY'
import json, sys, yaml
case = yaml.safe_load(open(sys.argv[1]))[int(sys.argv[2])]
json.dump(case.get("vars", {}), open(sys.argv[3], "w"))
open(sys.argv[4], "w").write(case.get("networks", "research 172.29.16.0/28") + "\n")
print("refusal case:", case["name"])
PY
  if ! "$repo/.venv/bin/ansible-playbook" -i localhost, -c local "$here/expect_refusal.yml" -e "@$tmp/case.json" \
      -e "family_map_docker_defaults_file=$repo/roles/docker/defaults/main.yml" </dev/null >"$tmp/case.log" 2>&1 \
      || ! grep -q REFUSED-AS-EXPECTED "$tmp/case.log"; then
    tail -n 30 "$tmp/case.log"
    echo "refusal case $i was not refused" >&2
    exit 1
  fi
done
printf 'research 172.29.16.0/28\n' >"$FAMILY_MAP_TEST_NETWORKS"
if command -v caddy >/dev/null 2>&1; then
  XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy validate --config "$tmp/Caddyfile" --adapter caddyfile 2>/dev/null
  XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy validate --config "$tmp/Caddyfile-ts" --adapter caddyfile 2>/dev/null
  "$here/proxy_check.sh" "$tmp/Caddyfile" "$tmp" "$tmp/Caddyfile-ts"
  XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy validate --config "$tmp/Caddyfile-acc" --adapter caddyfile 2>/dev/null
  "$repo/.venv/bin/python" "$here/accounts_check.py" "$tmp/Caddyfile-acc" "$tmp"
  XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy validate --config "$tmp/Caddyfile-mem" --adapter caddyfile 2>/dev/null
  "$repo/.venv/bin/python" "$here/members_check.py" "$tmp/Caddyfile-mem" "$tmp"
fi
echo "family_map: offline tests passed"

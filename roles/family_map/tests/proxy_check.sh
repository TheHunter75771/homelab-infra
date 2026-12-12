#!/usr/bin/env bash
# Functional check of the rendered Caddyfile with a real caddy binary (run.sh calls it when `caddy` is on PATH):
# the phone site pins the Recorder user to the login, drops u/d and Authorization, refuses everything but POST /pub,
# caps the body; the web map needs a login. With a third argument (the Caddyfile rendered with
# family_map_web_tailscale_login), also checks that the web map refuses a request without that Tailscale-User-Login.
# Usage: proxy_check.sh <rendered Caddyfile> <scratch dir> [<Caddyfile with the Tailscale login check>]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
src="$1" tmp="$2" ts="${3:-}"
hash="$(caddy hash-password --plaintext s3cret)"
sed -e 's/172\.29\.17\.2:8083/127.0.0.1:19083/; s/172\.29\.17\.3:8080/127.0.0.1:19080/; s/^:8086 {/:19086 {/; s/^:8087 {/:19087 {/' \
    -e "s|\\\$2a\\\$14\\\$ABCDEFGHIJKLMNOPQRSTUuabcdefghijklmnopqrstuvwxyz01234|$hash|g" "$src" >"$tmp/Caddyfile.check"
python3 "$here/fake_recorder.py" 19083 & rec=$!
XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy run --config "$tmp/Caddyfile.check" --adapter caddyfile \
  >"$tmp/caddy.log" 2>&1 & cad=$!
trap 'kill $rec $cad 2>/dev/null || true' EXIT
for _ in $(seq 50); do curl -sf -o /dev/null http://127.0.0.1:19086/healthz && break; sleep 0.1; done
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
fail() { echo "proxy_check: $*" >&2; exit 1; }
got="$(curl -s -u alice:s3cret -H 'X-Limit-U: bob' -H 'X-Limit-D: x' -d '{}' 'http://127.0.0.1:19086/pub?u=bob&d=x')"
[ "$got" = '{"path": "/pub", "u": "alice", "d": "phone", "auth": null}' ] || fail "identity not pinned: $got"
got="$(curl -s -u alice:s3cret -d '{}' 'http://127.0.0.1:19086/PUB?u=bob')"
[ "$got" = '{"path": "/pub", "u": "alice", "d": "phone", "auth": null}' ] || fail "/PUB not normalised: $got"
[ "$(code -u alice:nope -d '{}' http://127.0.0.1:19086/pub)" = 401 ] || fail "wrong password not 401"
[ "$(code -d '{}' http://127.0.0.1:19086/pub)" = 401 ] || fail "no login not 401"
[ "$(code -u alice:s3cret http://127.0.0.1:19086/pub)" = 404 ] || fail "GET /pub not 404"
[ "$(code -u alice:s3cret http://127.0.0.1:19086/api/0/list)" = 404 ] || fail "/api not 404"
[ "$(code --path-as-is -u alice:s3cret -X POST 'http://127.0.0.1:19086/pub/../api/0/list')" = 404 ] || fail "traversal not 404"
[ "$(head -c 300000 /dev/zero | code -u alice:s3cret --data-binary @- http://127.0.0.1:19086/pub)" = 413 ] || fail "big body not 413"
[ "$(code http://127.0.0.1:19087/)" = 401 ] || fail "web map without login not 401"
[ "$(code -u alice:s3cret http://127.0.0.1:19087/)" = 401 ] || fail "a phone login opened the web map"
if [ -n "$ts" ]; then
  kill "$cad"; wait "$cad" 2>/dev/null || true
  sed -e 's/172\.29\.17\.2:8083/127.0.0.1:19083/; s/172\.29\.17\.3:8080/127.0.0.1:19080/; s/^:8086 {/:19086 {/; s/^:8087 {/:19087 {/' \
      -e "s|\\\$2a\\\$14\\\$ABCDEFGHIJKLMNOPQRSTUuabcdefghijklmnopqrstuvwxyz01234|$hash|g" "$ts" >"$tmp/Caddyfile.ts"
  XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy run --config "$tmp/Caddyfile.ts" --adapter caddyfile \
    >"$tmp/caddy-ts.log" 2>&1 & cad=$!
  for _ in $(seq 50); do curl -sf -o /dev/null http://127.0.0.1:19086/healthz && break; sleep 0.1; done
  [ "$(code http://127.0.0.1:19087/)" = 403 ] || fail "web map without Tailscale login not 403"
  [ "$(code -H 'Tailscale-User-Login: mallory@example.test' http://127.0.0.1:19087/)" = 403 ] || fail "wrong Tailscale login not 403"
  [ "$(code -H 'Tailscale-User-Login: noah@example.test' http://127.0.0.1:19087/)" = 401 ] || fail "right Tailscale login skipped the password"
  # Both factors: through to the (absent) frontend, so the proxy answers 502.
  [ "$(code -u admin:s3cret -H 'Tailscale-User-Login: noah@example.test' http://127.0.0.1:19087/)" = 502 ] || fail "both factors did not reach the frontend"
fi
echo "proxy_check: passed"

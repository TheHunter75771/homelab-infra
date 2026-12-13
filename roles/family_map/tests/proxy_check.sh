#!/usr/bin/env bash
# Functional check of the rendered Caddyfile with a real caddy binary (run.sh calls it when `caddy` is on PATH):
# the phone site pins the Recorder user to the login, drops u/d and Authorization, refuses everything but POST /pub,
# caps the body; the web map needs a login. With a third argument (the Caddyfile rendered with
# family_map_web_tailscale_login), also checks that the web map refuses a request without that Tailscale-User-Login.
# Usage: proxy_check.sh <rendered Caddyfile> <scratch dir> [<Caddyfile with the Tailscale login check>]
set -euo pipefail
webdir="$(cd "$(dirname "$0")/../files/web" && pwd)"
here="$(cd "$(dirname "$0")" && pwd)"
src="$1" tmp="$2" ts="${3:-}"
hash="$(caddy hash-password --plaintext s3cret)"
sed -e 's/172\.29\.17\.2:8083/127.0.0.1:19083/; s/172\.29\.17\.3:8080/127.0.0.1:19080/; s/^:8086 {/:19086 {/; s/^:8087 {/:19087 {/' -e "s|root \\* /srv/web|root * $webdir|" \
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
# §18.10: with the admin login, the web view's files and only the two read-only API calls reach through.
curl -s -u admin:s3cret http://127.0.0.1:19087/ | grep -q '<title>Family map</title>' || fail "web view not served"
csp="$(curl -s -D - -o /dev/null -u admin:s3cret http://127.0.0.1:19087/app.js | tr -d '\r' | grep -i '^content-security-policy:')"
case "$csp" in *"script-src 'self'"*) ;; *) fail "web view CSP missing: $csp" ;; esac
got="$(curl -s -u admin:s3cret 'http://127.0.0.1:19087/api/0/last')"
[ "$got" = '{"path": "/api/0/last", "u": null, "d": null, "auth": null}' ] || fail "api/0/last not proxied: $got"
[ "$(code -u admin:s3cret http://127.0.0.1:19087/api/0/list)" = 404 ] || fail "other Recorder API reachable"
for raw in '/api/0/list/../last' '/api/0/list/..%2flast' '/view/../api/0/last' '/ws/../api/0/last'; do
  got="$(curl -s --path-as-is -u admin:s3cret "http://127.0.0.1:19087$raw")"
  case "$got" in 404*|'{"path": "/api/0/last", '*) ;; *) fail "raw path reached the Recorder ($raw): $got" ;; esac
done
got="$(curl -s -u admin:s3cret 'http://127.0.0.1:19087/api/0/locations?user=a&from=2026-01-01T00:00:00')"
case "$got" in '{"path": "/api/0/locations?user=a&from=2026-01-01T00:00:00", '*) ;; *) fail "api/0/locations not proxied: $got" ;; esac
[ "$(curl -s -u admin:s3cret http://127.0.0.1:19087/families.json)" = '{"families": []}' ] || fail "families.json without accounts"
[ "$(code http://127.0.0.1:19087/families.json)" = 401 ] || fail "families.json without login not 401"
for u in /api/0/last /config.json /families.json /nope; do
  h="$(curl -s -D - -o /dev/null -u admin:s3cret "http://127.0.0.1:19087$u" | tr -d '\r' | tr '[:upper:]' '[:lower:]')"
  case "$h" in *"cache-control: no-store"*"x-content-type-options: nosniff"*|*"x-content-type-options: nosniff"*"cache-control: no-store"*) ;; *) fail "headers missing on $u" ;; esac
  echo "$h" | grep -q "^content-security-policy: default-src 'none'" || fail "CSP missing on $u"
done
[ "$(code -u admin:s3cret -X DELETE http://127.0.0.1:19087/api/0/last)" = 405 ] || [ "$(code -u admin:s3cret -X DELETE http://127.0.0.1:19087/api/0/last)" = 404 ] || fail "non-GET API reachable"
[ "$(code -u admin:s3cret http://127.0.0.1:19087/api/0/last)" = 200 ] || fail "api with login"
[ "$(code http://127.0.0.1:19087/api/0/last)" = 401 ] || fail "api without login not 401"
[ "$(code -u alice:s3cret http://127.0.0.1:19087/)" = 401 ] || fail "a phone login opened the web map"
if [ -n "$ts" ]; then
  kill "$cad"; wait "$cad" 2>/dev/null || true
  sed -e 's/172\.29\.17\.2:8083/127.0.0.1:19083/; s/172\.29\.17\.3:8080/127.0.0.1:19080/; s/^:8086 {/:19086 {/; s/^:8087 {/:19087 {/' -e "s|root \\* /srv/web|root * $webdir|" \
      -e "s|\\\$2a\\\$14\\\$ABCDEFGHIJKLMNOPQRSTUuabcdefghijklmnopqrstuvwxyz01234|$hash|g" "$ts" >"$tmp/Caddyfile.ts"
  XDG_DATA_HOME="$tmp/d" XDG_CONFIG_HOME="$tmp/c" caddy run --config "$tmp/Caddyfile.ts" --adapter caddyfile \
    >"$tmp/caddy-ts.log" 2>&1 & cad=$!
  for _ in $(seq 50); do curl -sf -o /dev/null http://127.0.0.1:19086/healthz && break; sleep 0.1; done
  [ "$(code http://127.0.0.1:19087/)" = 403 ] || fail "web map without Tailscale login not 403"
  [ "$(code -H 'Tailscale-User-Login: mallory@example.test' http://127.0.0.1:19087/)" = 403 ] || fail "wrong Tailscale login not 403"
  [ "$(code -H 'Tailscale-User-Login: noah@example.test' http://127.0.0.1:19087/)" = 401 ] || fail "right Tailscale login skipped the password"
  # Both factors: through to the web view.
  [ "$(code -u admin:s3cret -H 'Tailscale-User-Login: noah@example.test' http://127.0.0.1:19087/)" = 200 ] || fail "both factors did not reach the web view"
fi
echo "proxy_check: passed"

#!/usr/bin/env bash
# Check ai-box host_vars for the "Next Linux session" switch (runbook section B) before converging.
# Prints only key names and OK/MISSING/WRONG, never values. Run from the deploy worktree:
#   bash check-hostvars.sh [host=ai-box]
set -euo pipefail
host=${1:-ai-box}
ansible-inventory --host "$host" --vars </dev/null 2>/dev/null | python3 -I -c '
import json, sys
v = json.load(sys.stdin)
bad = 0
def say(state, key, why=""):
    global bad
    bad += state in ("MISSING", "WRONG")
    print(f"{state:8} {key}" + (f"  ({why})" if why else ""))
def want(key, test, why):
    if key not in v: say("MISSING", key, why)
    elif not test(v[key]): say("WRONG", key, why)
    else: say("OK", key)
https = lambda s: isinstance(s, str) and s.startswith("https://") and "<" not in s
want("family_map_phones", lambda x: x == [], "must be [] once accounts are on")
want("family_map_accounts_enabled", lambda x: x is True, "true")
want("family_map_accounts_public_url", lambda x: https(x) and x.rstrip("/").endswith(":8451/pub"), "https://<ai-box>:8451/pub")
want("family_map_members_enabled", lambda x: x is True, "true")
want("family_map_member_url", lambda x: https(x) and x.rstrip("/").endswith(":8454"), "https://<ai-box>:8454")
want("family_map_push_subject", lambda x: isinstance(x, str) and x.startswith(("mailto:", "https://")) and "<" not in x, "mailto:<address>")
want("family_map_alerts_enabled", lambda x: x is True, "true")
want("family_map_alert_users", lambda x: isinstance(x, list) and len(x) > 0, "e.g. [kayanna]")
want("family_map_web_tailscale_login", lambda x: isinstance(x, str) and ("@" in x or "{{" in x) and "<" not in x, "your tailnet login: only you can change places and alert levels, even if someone learns the map password")
want("ai_control_serve_remote_backend_ports", lambda x: 8448 in (x or []), "keep 8448")
h = {int(e.get("port", 0)): e.get("backend", "") for e in v.get("ai_control_serve_extra_handlers") or []}
for port, back in ((8451, 8086), (8452, 8087), (8453, 8088), (8454, 8089)):
    key = f"ai_control_serve_extra_handlers[{port}]"
    if port not in h: say("MISSING", key, f"backend http://127.0.0.1:{back}")
    elif h[port] != f"http://127.0.0.1:{back}": say("WRONG", key, f"backend http://127.0.0.1:{back}")
    else: say("OK", key)
for old in ("vault_family_map_noah_hash", "vault_family_map_kayanna_hash"):
    if old in v: say("NOTE", old, "old static login hash, no longer used; safe to delete from the vault")
print("ready" if not bad else f"{bad} problem(s): fix host_vars, then run this again")
sys.exit(1 if bad else 0)
'

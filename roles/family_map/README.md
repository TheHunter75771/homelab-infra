# family_map

The family location map on ai-box (docs/CONTRACTS.md §18, module FM): OwnTracks Recorder, OwnTracks Frontend and a
Caddy login proxy. It replaces Life360. Hosts: `ai_servers`, after role `docker` (`playbooks/family-map.yml`).
Phase 1 is tailnet only: nothing here is reachable from the internet.

| | |
|---|---|
| Images | `images.owntracks_recorder`, `images.owntracks_frontend`, `images.caddy` (versions.yml, tag + digest) |
| Project | `/srv/family-map` (`compose.yaml`, `config/Caddyfile`, `config/nginx.conf`, `store/`), compose project `family-map` |
| Networks | `familymap` (`br-familymap`, `172.29.17.0/28`, internal, host gateway isolated): recorder `.2`, frontend `.3`, proxy `.4`; `familymap-pub` (`br-familymappub`, `172.29.17.16/28`): proxy `.18` only, for the publishes |
| Published | proxy only: `127.0.0.1:8086` (phones), `127.0.0.1:8087` (web map). Nothing on the LAN, the tailnet or 0.0.0.0 |
| Tailnet | `tailscale serve` https `:8451` → 8086 and `:8452` → 8087, declared in `ai_control_serve_extra_handlers` |
| History | 30 days (`family-map-prune.timer`, daily) |

## What a run does
1. **Preflight:** the three images are pinned by digest; the publish is loopback; phone and web logins are valid
   Recorder names with bcrypt hashes (never a plain password); friends name declared phones only; both pinned subnets
   fit role docker's address plan and overlap neither each other nor an existing Docker network.
2. **Layout:** `/srv/family-map` and `config/` root 0755; `store/` owned by uid 10210, mode 0700. Each path is checked
   first to be absent or a real directory.
3. **Config:** the Caddyfile (root:10210 0640, `no_log`, it holds the hashes) and the frontend's `nginx.conf`, each
   validated by its pinned image before install. Their hashes are container labels, so a change recreates the container.
4. **Compose:** `compose.yaml` validated by `docker compose config`, then `up --wait` (healthchecks must pass).
5. **Friends:** `ocat --dump=friends` inside the recorder; only the differences are loaded, and phones that are no
   longer declared are deleted. Any stderr from the load fails the run, and a fresh dump must equal the declared lines.
   Skipped in check mode.
6. **Retention:** `/usr/local/libexec/family-map-prune` plus `family-map-prune.service` and `.timer`.
6b. **Alerts** (when `family_map_alerts_enabled`): `/usr/local/libexec/family-map-alerts`, `/etc/family-map/` (config
   and token, root:10210 0640), `family-map-alerts.service` enabled and running. Off: all of it removed, the
   directory included.
7. **Checks:** field-limited `docker inspect` of every container (user, read-only root, capabilities, networks), the
   exact loopback publishes, that the host can't reach the Recorder, and the proxy's answers (healthz 200, `POST /pub` without a login 401, everything else on
   the phone port 404, the web map 401).

A second run is `changed=0`.

## Security
- **Only the proxy publishes.** The Recorder's own pages and API, and the frontend, are reachable only on the internal
  `familymap` network, which the host has no address on. The web map (all users' data) sits behind the admin login,
  and optionally also requires `family_map_web_tailscale_login`.
- **No history in logs:** the Recorder runs `--quiet` (by default it prints every point to stdout).
- **The phone site accepts `POST /pub` only.** The Recorder user is taken from the login: the client's `u`/`d`
  query parameters are deleted, `X-Limit-U` and `X-Limit-D` are overwritten, `Authorization` is not forwarded, the
  path is rewritten to exactly `/pub`, and bodies over 256 KB get 413. `tests/proxy_check.sh` proves each of these
  against a real Caddy.
- **The web map is our own page** (`family_map_web_ui: family`, the default; `classic` serves the stock OwnTracks
  Frontend instead). It is served from `files/web/` behind the same login, may call only `GET /api/0/last` and
  `GET /api/0/locations`, writes data with `textContent` only and runs under a strict CSP (CONTRACTS §18.10).
- **No reverse geocoding** (`--norevgeo`): no location leaves ai-box for an address lookup. The web map's tiles do
  come from OpenStreetMap in the viewer's browser.
- **Containers:** read-only roots, `cap_drop: [ALL]`, `no-new-privileges`, unprivileged users, mem and pids limits.
  Caddy keeps `NET_BIND_SERVICE` only because its binary carries that file capability.
- **The prune job** runs as uid 10210 with no network and write access to `store/rec` only. It leaves files changed
  in the last hour alone (late uploads from an offline phone land in older months).
- **Removing a phone** removes its login and friends entry; delete `store/{last,rec,cards}/<user>` by hand to drop
  its data before the prune does.
- **Known limit:** a payload's `topic` member can change the label friends see, not where the point is filed.

## Invite links and approval (optional, §18.9)
With `family_map_accounts_enabled: true`, people join through links instead of `family_map_phones`:
1. Open the admin site at `https://<ai-box tailnet name>:8453/admin/` (the web map's login; its own origin, so
   nothing a member types into the map can act on it). Create a family, then an invite
   link (days valid, number of uses). Send the link.
2. The person opens it, types their name and picks a user name, and keeps the status page it gives them.
3. You approve on `/admin/`. Their status page turns into a one-tap "Set up OwnTracks" button (works once).
4. Everyone in a family sees each other. "New setup link" replaces a lost login; "Remove" ends one at once.

```yaml
family_map_accounts_enabled: true
family_map_accounts_public_url: https://<ai-box tailnet name>:8451/pub
family_map_phones: []      # accounts own the logins now
family_map_friends: {}
ai_control_serve_extra_handlers:   # add beside 8451 and 8452
  - { port: 8453, mount: /, backend: "http://127.0.0.1:8088" }
```
Give family phones only `tcp:8451`; 8453 is for admins like 8452. The role makes the admin key
(`config/admin.key`) itself; there is nothing to put in the vault. Until Phase 2, invite links and phones work on the tailnet only (each person needs the Tailscale app).

## Arrive and leave alerts (optional, §18.8)
`family-map-alerts.service` watches the opted-in phones' new arrive and leave events and pushes "Alice arrived at
Home" to your devices through Mission Control's notify API on loopback. Places are set in OwnTracks on each phone
(Regions); the place name is what the alert says.

To turn it on:
1. Ask each person. Only list people who agreed.
2. Make a token: `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Put it in the vault twice: as
   `mission_control_notify_tokens['family-map']` (role mission_control) and as `family_map_alerts_token` here.
3. Converge Mission Control first (`mission_control` on ai-box), then this role with:
```yaml
family_map_alerts_enabled: true
family_map_alert_users: [<name>, ...]          # declared phones whose owners agreed
family_map_alert_names: { <name>: <shown name> }  # optional, 1-24 characters
family_map_alerts_token: "{{ vault_family_map_alerts_token }}"
```
Turning it off (`false`) stops the service and deletes its unit, script, config, token and `/etc/family-map/`. Mission Control's quiet
hours hold non-urgent alerts until they end.

## Host vars (git-ignored) and the vault
```yaml
# inventory/host_vars/ai-box/main.yml
family_map_phones:
  - { user: <name>, password_hash: "{{ vault_family_map_<name>_hash }}" }
family_map_friends: { <name>: [<other name>] }
family_map_web_user: <admin name>
family_map_web_password_hash: "{{ vault_family_map_web_hash }}"
family_map_web_tailscale_login: <your tailnet login>   # optional second factor on the web map
ai_control_serve_extra_handlers:
  # keep the existing entries (Mission Control's :8443) and add:
  - { port: 8451, mount: /, backend: "http://127.0.0.1:8086" }
  - { port: 8452, mount: /, backend: "http://127.0.0.1:8087" }
```
Make each hash with `docker run --rm -it caddy:2.11.9-alpine caddy hash-password --algorithm bcrypt --bcrypt-cost 12`
(it prompts) and put it in the vault. Cost 12 keeps each phone post cheap; preflight accepts 10 to 14.

Tailnet policy (private copy): give family phones ai-box `tcp:8451` only; keep `tcp:8452` for admins.

## Phone setup (Phase 1)
OwnTracks → Settings → Connection: mode **HTTP**, URL `https://<ai-box tailnet name>:8451/pub`, the phone's user name
and password. The phone needs the Tailscale app connected in Phase 1.

## Tests
`roles/family_map/tests/run.sh` (offline, no root, no Docker): unit tests for the prune script and the plugins, the
alerts daemon and the accounts service, the preflight on good inputs and 31 refusal cases, and with caddy on
PATH `accounts_check.py`: invite, join, approval and a phone post through a real Caddy and the real service, template checks, and with `caddy` on PATH the proxy check (including
the optional Tailscale login gate).

## Everyone's own map (§18.13, `family_map_members_enabled`)
With accounts on, each member gets their own map at `https://<ai-box tailnet name>:8454` (Caddy site 8089, serve
8454; host_vars `family_map_member_url`, `family_map_push_subject`, a serve handler and a `tag:family` grant for
tcp:8454). The admin page's "Map link" button (and the setup page after approval) gives a one-time link where the
member picks a map password; after that they sign in with user name and password. They see only their own family,
places read only, and can message and ping each other. Pushes go through `family-map-push.service`, which uses
Mission Control's venv for pywebpush and the role's own VAPID key in `/etc/family-map-push/`.


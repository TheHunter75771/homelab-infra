# Role: movie_request

Movie requests from a phone Shortcut, with no Jellyseerr login: `apps/movie-request` as a hardened host
service on the media server. Module MR, docs/CONTRACTS.md §19.

The relay holds Jellyseerr's API key. A phone holds nothing secret. `tailscale serve` tells the relay who is
calling (`Tailscale-User-Login`), and the relay files the request in Jellyseerr as that person's own Jellyseerr
user (`X-API-User`), with their permissions, auto-approve setting and quota. A login that isn't in
`movie_request_users` gets a 403, and so does every tagged device.

The relay listens on `127.0.0.1:5056` only. `tailscale_serve` publishes it on `https://<node>:8448/` (its own
origin, §19.3). Nothing in this role touches Docker or the boot gate.

**Deploy only with `playbooks/movie-request.yml`** (§19.6). It doesn't run `tailscale_serve`, because the
committed serve role resets the whole serve config on drift. The 8448 handler is added through the live
safe-apply serve role, as in §16.1. The setup steps are in `docs/runbooks/movie-requests.md`.

## Installed
| Path | What |
|---|---|
| `nftables` | Ubuntu archive, for the guard's `nft` |
| user/group `movreq` | system account, no fixed uid, `/usr/sbin/nologin`, home `/nonexistent`, no supplementary groups, password locked |
| `/opt/homelab-movie-request/` | the app: launcher `movie-request` (0755) and package `movie_request/` (0644), all root-owned. Anything else there is removed |
| `/etc/homelab-movie-request/` | root:movreq 0750 |
| `/etc/homelab-movie-request/config.json` | the app's settings, with the API key (root:movreq 0640, `no_log`), checked by the app's own loader before it's written |
| `/etc/homelab-movie-request/guard.nft` | the local-access guard (root 0644), checked with `nft -c` before it's written |
| `homelab-movie-request-guard.service` | oneshot: loads the guard into table `inet movie_request_guard` |
| `homelab-movie-request.service` | `/usr/bin/python3 -I -B /opt/homelab-movie-request/movie-request --config /etc/homelab-movie-request/config.json` |

## Inputs
- `movie_request_users` (host_vars, never committed: logins are identifiers). Who may request, 1 to 50 people.
  ```yaml
  movie_request_users:
    - { login: someone@example.com, seerr_user_id: 2, name: Someone }
  ```
  - `login`: the Tailscale login exactly as the admin console shows it. Case doesn't matter.
  - `seerr_user_id`: the number in the person's Jellyseerr profile address (`/users/<id>`).
  - `name`: 1 to 40 characters, used in replies.
- `movie_request_seerr_api_key`: `group_vars/media_servers/main.yml` maps it from the vault
  (`vault_movie_request_seerr_api_key`). It's Jellyseerr's API key, from Jellyseerr > Settings > General.
- Defaults you'd rarely change: `movie_request_port` (5056), `movie_request_seerr_url`
  (`http://127.0.0.1:5055`), `movie_request_ip_allow` (`localhost` plus role docker's container range).

The preflight stops, in plain English, on:
- a listen host other than exactly `127.0.0.1`;
- a privileged port, or Jellyseerr's own 5055;
- a Jellyseerr URL that isn't `http://127.0.0.1:<port>`;
- an IP filter that isn't `localhost` followed only by networks inside 172.16.0.0/12;
- a bad user list;
- a missing or malformed API key. The key's value is never printed.

## homelab-movie-request.service
- **Sandbox:** calendar-view's [Service] set (the dashboard's hardening set plus §14.3's additions), with
  `MemoryMax=96M` and `TasksMax=64`. The test checks every directive against both units.
- **IP filter:** `IPAddressDeny=any` and `IPAddressAllow=localhost 172.16.0.0/12`. The container range is there
  because Docker's DNAT runs before systemd's filter sees the packet, so calls to Jellyseerr's published
  `127.0.0.1:5055` show up as the container's own address (§19.5, the §12.15 lesson).
- **Guard:** `Requires=` and `After=` the guard unit, so the app never listens unguarded.
- **Ordering:** none on docker or the boot gate. With Jellyseerr down, the app keeps answering with a "try
  again" message.
- **Health check after start:** `/healthz` 200 (Jellyseerr takes the key). A 503 for "unreachable" only warns.
  A 503 for a refused key fails the play.

## The guard (§19.4)
The app trusts `Tailscale-User-Login`. Any local process that reached `127.0.0.1:5056` directly could forge
it, so an nftables output-hook rule resets every connection to that port whose socket isn't owned by root.
tailscaled runs as root.

There is no input-hook rule. A local process could go through the box's own serve port instead, but the box
is a tagged node, so serve adds no login and the app refuses the call.

The guard lets root through, so it holds only while tailscaled won't dial loopback as root for other users.
Before Tailscale 1.98, its LocalAPI `dial` did exactly that for any local account. The guard tasks read
`tailscale version` and stop below `movie_request_tailscale_min` (1.98.0).

## Check mode
Install and config report their changes and write nothing. Enabling and starting the units is attempted
with errors ignored, because on a fresh host the units don't exist yet. The health check is skipped. The
Tailscale version check runs in check mode too.

## Tests
- `python3 -m unittest discover -s roles/movie_request/tests -v`: the unit, the guard (parsed with `nft -c` in a
  private namespace when available), sandbox parity, the config the app loads, the serve handler, the policy
  lines, site order, and that every task touching the key is `no_log`.
- `ansible-playbook -i localhost, -c local roles/movie_request/tests/test_offline.yml </dev/null 2>&1 | cat`:
  preflight good and bad inputs, install and prune, config validated by the app, and check mode writing
  nothing.
- The app's own tests: `apps/movie-request/README.md`.

# homelab-infra

Infrastructure as code for a small self-hosted home lab: a media server, an AI host, a
workstation and an off-site edge box, all converged by Ansible from a plain Ubuntu LTS install.
It started as the media server (one run takes a blank host to a hardened media stack that
survives reboots and a flaky USB media drive, and pushes alerts to a phone) and grew from there.
Every module is built to a written contract, reviewed adversarially, and tested offline in CI.

**Hosts** (inventory groups in `inventory/hosts.example.yml`)

| Group | What runs there | Contract |
|---|---|---|
| `media_servers` | Boot gate, media and music stacks, Dashboard v2, household calendar, backups | §3 to §11, §13, §14, §16 |
| `ai_servers` | Local AI stack (Ollama, Open WebUI, SearXNG), Mission Control, AI Control, skill tools | §12 |
| `workstations` | Backup pull, native Ollama with a GPU gate, the dashboard desktop window | §8, §12.9, §12.10 |
| `edge` | Off-site heartbeat and SSH hardening on a VPS that also runs unrelated services | §8 |

**What the media server gets**
- **Boot gate:** nothing starts until the media drive is verified (UUID, sentinel, write test).
  A repair ladder and a single power-cycle come first, then a push alert, with no boot loops.
  A drop-out watcher stops the media apps if the drive disappears while running.
- **Media stack** (Docker Compose, pinned by digest): Jellyfin (QuickSync), Sonarr, Radarr,
  Prowlarr, SABnzbd, Jellyseerr, plus Cloudflare Tunnel for public streaming only.
- **Private access via Tailscale only:** admin UIs behind `tailscale serve` (HTTPS, tailnet
  identity), with no reverse-proxy IP trust rules. The backup Wi-Fi uplink is outbound-only.
- **Dashboard v2:** a PWA that runs as a hardened host service outside Docker (live even when the
  gate holds Docker). Phones subscribe to Web Push here. The host notifier, the alert floor and an off-site
  heartbeat all deliver pushes. Docker actions go through a root helper with an exact allowlist.
- **Backups:** integrity-checked nightly archives, pulled read-only to a workstation.
- **Hardening:** key-only SSH, UFW plus a DOCKER-USER guard, unattended security patches
  (manual reboots), hardware watchdog.

**What the AI host gets**
- **Local AI stack** (Docker Compose, pinned by digest): Ollama behind a GPU broker, Open WebUI,
  SearXNG and Tika, each with a read-only root, dropped capabilities and tailnet-only ports.
- **Mission Control and AI Control:** host services with their own PWAs for a daily briefing,
  model routing, logs and audit. Privileged reads go through a small allowlisted helper.
- **Operator accounts:** a separate, I/O-logged operator account runs the AI playbooks.
- **Nightly backup** of the AI data, with the same integrity checks as the media server.

**Layout**

| Path | What |
|---|---|
| `playbooks/` | One playbook per host or item (table below) |
| `roles/` | 41 roles; each has a README and, where it has logic, offline tests under `tests/` |
| `apps/` | The services the roles deploy: dashboards, PWAs, helpers and tools, each with its own tests |
| `inventory/group_vars/` | Public defaults, the encrypted vault, and `all/versions.yml` (every pinned version) |
| `terraform/cloudflare/` | DNS, tunnel and Pages as code (OpenTofu, encrypted local state, plan guard) |
| `terraform/tailscale/` | The tailnet policy as code, with offline access tests ([ADR 0020](docs/adr/0020-tailnet-policy-as-code.md); not adopted yet) |
| `docs/CONTRACTS.md` | The spec between modules. Section numbers are cited throughout the code |
| `docs/adr/` · `docs/runbooks/` | Decision records and operating procedures |

**Playbooks**

| Playbook | Target | Purpose |
|---|---|---|
| `bootstrap.yml` | media server | Run once by a human as the admin user |
| `site.yml` | media server | Full converge |
| `calendar.yml` | media server | Household calendar and the wall-screen view |
| `movie-request.yml` | media server | Movie requests from a phone Shortcut, no Jellyseerr login (CONTRACTS §19) |
| `sync-pins.yml` | media server | Adopt image pins the dashboard moved forward on the host |
| `edge.yml` | edge VPS | Heartbeat and SSH hardening |
| `gaming-pc.yml`, `gaming-pc-ai.yml` | workstation | Backup pull; native Ollama and the GPU gate |
| `operator.yml` | AI host | Operator and service accounts |
| `ai-server.yml` | AI host | Host baseline and the AI stack |
| `ai-control.yml`, `mission-control.yml` | AI host | The two control apps |
| `ai-library.yml`, `skills.yml`, `voice.yml`, `research.yml`, `finance.yml` | AI host | Library share and the tools built on it |
| `ai-backup.yml` | AI host | Nightly backup |
| `mqtt-lan.yml` | AI host | Home-network access to the MQTT broker for room devices (CONTRACTS §17.7) |
| `room-audio.yml` | AI host | PC sound on the Wi-Fi room speakers (CONTRACTS §20) |
| `unit-hardening.yml` | AI host, workstation | Hide the tailscaled local API from sandboxed units |

**Usage**
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-tools.txt
.venv/bin/ansible-galaxy collection install -r requirements.yml -p ./collections
cp inventory/hosts.example.yml inventory/hosts.yml   # then fill inventory/host_vars/
.venv/bin/ansible-playbook playbooks/bootstrap.yml -K  # once, as the admin user
.venv/bin/ansible-playbook playbooks/site.yml
```
Identifiers (hostnames, addresses, domains) live only in the git-ignored `inventory/host_vars/`.
Secrets live only in the ansible-vault file.

**Updates:** by hand, security fixes first ([ADR 0019](docs/adr/0019-updates-by-hand-security-fixes-first.md)).
Dependabot opens PRs only for security fixes in GitHub Actions, the dashboard npm packages and the
control-node tools; its weekly version PRs are off. The image pins in `versions.yml` are bumped by hand:
watch the Jellyfin and cloudflared releases on GitHub (the two pieces the internet can reach) and bump
them when a release fixes a security issue. `.github/renovate.json5` is kept but unused (the app isn't
installed). Nothing merges without green CI and a human.

## Runbooks
- [Media drive lost or failed](docs/runbooks/media-drive-failure.md)
- [Understanding the boot gate](docs/runbooks/failed-boot-gate.md)
- [Rebuild from scratch](docs/runbooks/restore-from-scratch.md)
- [Rotate a secret](docs/runbooks/rotate-a-secret.md)
- [Cloudflare route](docs/runbooks/cloudflare.md) · [First-run app setup](docs/runbooks/first-run-apps.md)
- [Household calendar](docs/runbooks/calendar.md)
- [Movie requests from a phone, and watching together](docs/runbooks/movie-requests.md)
- [MQTT for Wi-Fi devices](docs/runbooks/mqtt-lan.md)
- [Room speakers](docs/runbooks/room-audio.md)
- Dashboard v2: [design brief](docs/design/dashboard-v2-brief.md)

## License
MIT. See [LICENSE](LICENSE).

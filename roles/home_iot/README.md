# Role `home_iot`

Noah's room stack from the Home-AI repo on ai-box: `iot-manager` (127.0.0.1:8099) and `jarvis-voice` (lan_ip:8093),
beside Home Assistant. Contract: `docs/CONTRACTS.md` §17. How to run it: `docs/runbooks/home-iot.md`.

| File | What |
|---|---|
| `tasks/preflight.yml` | inputs, the Home-AI checkout, version and model pins agree, Mosquitto on loopback and (with LAN clients) on lan_ip |
| `tasks/build.yml` | controller: the manager's `npm ci --omit=dev`, model files checked against Home-AI `scripts/models.sha256` |
| `tasks/base.yml` | official Node 22 pinned in versions.yml (`/opt/node22`), python3-venv, rsync, xz-utils; accounts `iot` and `jvoice` |
| `tasks/install.yml` | code to `/opt/home-ai`, venv from `files/requirements.lock`, models to `/opt/jarvis-voice-models` |
| `tasks/config.yml` | devices.json and secrets (0600 root, read through LoadCredential), the voice config |
| `tasks/service.yml` | units, enabled and running |
| `tasks/verify.yml` | health, MQTT login, device list (read-only) |

Offline test: `ansible-playbook -i localhost, -c local roles/home_iot/tests/test_render.yml </dev/null 2>&1 | cat`
Device list script: `python3 -m unittest discover -s roles/home_iot/tests`

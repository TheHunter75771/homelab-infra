# Role `mqtt_lan`

Lets Wi-Fi devices on the home network reach Mosquitto on ai-box, each limited to its own topics. Off by default.
Contract: `docs/CONTRACTS.md` §17.7. Steps: `docs/runbooks/mqtt-lan.md`.

| File | What |
|---|---|
| `tasks/preflight.yml` | reads only: addresses, the container's publish address, `mosquitto.conf`, the login names |
| `tasks/acl.yml` | writes `homelab.acl` beside the password file, points `mosquitto.conf` at it, restarts the broker |
| `tasks/listener.yml` | `homelab-mqtt-lan.socket` on `lan_ip:1883`, passed to `127.0.0.1:1883` by systemd's own proxy |
| `tasks/remove.yml` | `mqtt_lan_enabled: false`: listener gone, access rules stay |

Offline test: `ansible-playbook -i localhost, -c local roles/mqtt_lan/tests/test_render.yml </dev/null 2>&1 | cat`

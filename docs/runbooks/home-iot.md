# Room stack on ai-box (iot-manager + Jarvis voice)

Role `home_iot`, contract §17. Home Assistant keeps running beside it until the side-by-side week passes.

## Before the first run

1. **Home-AI checkout on the tower**, next to this repo (`~/…/Home-AI` beside `~/…/homelab-infra`), on the branch under
   test. Run `scripts/dev-up.sh` there once: it downloads the models and records their checksums
   (`scripts/models.sha256`, commit it). See Home-AI `docs/iot/testing.md`.
2. **Mosquitto accounts** (in the local HA role's Mosquitto, on ai-box):
   ```
   sudo mosquitto_passwd /etc/mosquitto/passwd iot-manager      # the vault's home_iot_mqtt_password
   sudo mosquitto_passwd /etc/mosquitto/passwd room-audio-1     # the node's own password
   ```
   ACL (`acl_file`):
   ```
   user iot-manager
   topic read home/+/availability
   topic read home/+/announce
   topic read home/+/state
   topic read home/+/event
   topic read home/+/ack
   topic write home/+/cmd

   user room-audio-1
   topic write home/room-audio-1/availability
   topic write home/room-audio-1/announce
   topic write home/room-audio-1/state
   topic write home/room-audio-1/event
   topic write home/room-audio-1/ack
   topic read home/room-audio-1/cmd
   ```
   For LAN nodes add `listener 1883 <ai-box LAN address>` with `allow_anonymous false`. Restart Mosquitto. If HA uses
   its own MQTT user, keep its lines.
   Check which process listens: `sudo ss -ltnp 'sport = :1883'`. `docker-proxy` or nothing (Docker DNAT) means Mosquitto
   is a container and UFW rules do not reach it; stop and raise it with the Lead (§17.2).
3. **Vault** (`ansible-vault edit inventory/host_vars/ai-box/vault.yml`):
   ```yaml
   home_iot_api_token: "<openssl rand -hex 24>"
   home_iot_mqtt_password: "<the iot-manager password above>"
   home_iot_device_tokens: {room-audio-1: "<openssl rand -hex 24>"}
   home_iot_devices: []            # bulbs and plug later, same shape as Home-AI iot-manager/devices.example.json
   # home_iot_tapo_email / home_iot_tapo_password once the plug is listed
   ```
4. **host_vars** `inventory/host_vars/ai-box.yml`: `home_iot_lan_clients: ["{{ gaming_pc_lan_ip }}"]` for testing
   from the tower; add each node's fixed lease later.

## Run

```bash
ansible-playbook playbooks/ai-server.yml --check --diff </dev/null 2>&1 | cat   # only the two LAN rules should change
ansible-playbook playbooks/ai-server.yml </dev/null 2>&1 | cat                  # firewall rules
ansible-playbook playbooks/home-iot.yml --check --diff </dev/null 2>&1 | cat
ansible-playbook playbooks/home-iot.yml </dev/null 2>&1 | cat
ansible-playbook playbooks/home-iot.yml </dev/null 2>&1 | cat                  # idempotence: changed=0
```

Then from the tower, Home-AI `docs/iot/testing.md` stage 3 (fake node against ai-box, then the smoke test).

## Logs and rollback

- `journalctl -u iot-manager -f`, `journalctl -u jarvis-voice -f` (transcripts are not logged).
- Stop both: `sudo systemctl disable --now iot-manager jarvis-voice`. HA is untouched, so the room works as before.
- Remove the LAN rules: empty `home_iot_lan_clients` and converge `ai-server.yml`.

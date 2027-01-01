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
4. **host_vars** `inventory/host_vars/ai-box/main.yml` (Ansible ignores `ai-box.yml` once the `ai-box/` folder exists): `home_iot_lan_clients: ["{{ gaming_pc_lan_ip }}"]` for testing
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

## Plug over HomeKit (no cloud account)

For the Tapo P306, or any Wi-Fi plug with a HomeKit setup code. The manager talks to it directly on the LAN; TP-Link's
login is not used. In use since 2026-12-27.

1. If the plug is in Apple's Home app, remove it there. Don't factory reset it: that also clears its Wi-Fi.
2. Unplug it and plug it back in. Pairing closes 10 minutes after power-on.
3. On the tower, in this checkout, with Home-AI beside it (or `HOME_AI_DIR` set) and Node 22.18+:
   ```bash
   python3 scripts/home-iot-devices.py plug
   ```
   It asks for the plug's address and the setup code (hidden), and writes the keys to the encrypted
   `inventory/host_vars/ai-box/vault_devices.yml`.
4. Give the plug a fixed address in the router and deploy (above). Then block its internet access at the router and
   check that it still works, also after pulling its power.

To undo: `python3 scripts/home-iot-devices.py plug-remove`, then deploy. Do this before deleting the vault file, or only
a factory reset frees the plug.

## Bulbs with our own software (no cloud account)

For a Feit OM60/RGBW/CA/AG/3 (N) that runs Home-AI `firmware/feit-bulb` (its README covers the conversion). On the
tower, in this checkout:

```bash
python3 scripts/home-iot-devices.py bulb path/to/secrets.yaml   # the file the bulb was built with
```

It asks for the bulb's name, the ESPHome name it was built with and its address, checks that the bulb accepts the
password, and saves it encrypted beside the plug. Then deploy (above). When the bulb gets another address, the manager
finds it by its ESPHome name.

Another name for the page and for voice: `python3 scripts/home-iot-devices.py rename "Room bulb 1" "Desk lamp"`, then
deploy. The id and the ESPHome name stay as they were. Each name is used once, a plug's parts included. The id works in
place of the old name.

## When the plug or the device list is in trouble

- `vault_devices.yml` holds the only copy of the plug's pairing keys. The version before the last change is beside it, also
  encrypted, as `.vault_devices.yml.bak`. Deploying does not read that one.
- The plug was factory reset or is broken: run `plug-remove`. It says that the plug did not confirm; type `FORGET` to take it
  off the list. Don't do that to a plug that still works: only a factory reset frees it then.
- "Already open in another window": finish or close the other run of the script first.

## Bulbs and plug (with Tuya's and TP-Link's cloud)

On hold since 2026-12-27: Noah wants no cloud provider involved. Kept for reference.

1. Tapo app: Me, Third-Party Services, turn on Third-Party Compatibility. Note the plug's address. Don't update its firmware.
2. Pair each Feit bulb in Smart Life. At iot.tuya.com, make a Smart Home cloud project and link the Smart Life account
   (Devices, Link App Account). IoT Core must be subscribed under Service API.
3. On the tower, in this checkout, with the tower on the same network as the bulbs:
   ```bash
   python3 -m venv ~/.cache/tinytuya && ~/.cache/tinytuya/bin/pip install tinytuya==1.22.0
   ~/.cache/tinytuya/bin/python scripts/home-iot-devices.py
   ```
   It writes `inventory/host_vars/ai-box/vault_devices.yml`, encrypted. That file loads after `vault.yml`, so its
   `home_iot_devices` wins over the empty list there. It also makes `home_iot_web_token`, the web page's sign-in.
4. Give the bulbs and the plug fixed addresses in the router, then deploy (above).

Re-pairing a bulb changes its key: run step 3 again and deploy.

## Web page for phones (§17.5)

1. The sign-in: the script above makes `home_iot_web_token`. To deploy the page before any bulb is set up, put your own
   in `vault.yml` instead (`openssl rand -base64 32`); the script then leaves it alone.
2. `inventory/host_vars/ai-box/main.yml`: add this to `ai_control_serve_extra_handlers`, keeping what is there:
   `{port: 8455, mount: /, backend: "http://127.0.0.1:8098"}`
3. `ansible-playbook playbooks/home-iot.yml --tags web --check --diff`, then without `--check`, then again (`changed=0`).
4. On a phone with Tailscale on, open `https://<ai-box tailnet name>:8455/devices` and sign in with `home_iot_web_token`.
5. To let someone else control the lights: Devices, People, enter their name, Share link. In the tailnet policy, their
   device needs `tcp:8455` on ai-box. Remove on the same page signs them out at once.

Rollback: `sudo systemctl disable --now home-ai-web` and `sudo tailscale serve --https=8455 off`, and take the handler out
of host_vars.

## Restarting Mosquitto

Use `docker restart mosquitto`, never `docker kill -s HUP`. Docker marks a container as stopped by hand after any
`docker kill`, and `unless-stopped` then leaves it down after the next reboot (it happened 2026-12-07 to 12-23).

## Logs and rollback

- `journalctl -u iot-manager -f`, `journalctl -u jarvis-voice -f` (transcripts are not logged).
- Stop both: `sudo systemctl disable --now iot-manager jarvis-voice`. HA is untouched, so the room works as before.
- Remove the LAN rules: empty `home_iot_lan_clients` and converge `ai-server.yml`.

# MQTT for Wi-Fi devices (room sensor, room nodes)

Role `mqtt_lan`, contract §17.7. Lets devices on the home network reach the broker on ai-box.

## Before the first run

1. **Use an up-to-date checkout**: `main`, with the host_vars of the last deploy. The firewall role deletes every UFW
   rule that isn't declared there, such as the room speakers' rule for port 1704 if `room_audio_*` is missing from
   host_vars. `--check` names those rules in `would_delete`.
2. **Make a login for each device**, on ai-box. It asks for the password; use the one built into the device. The broker's
   container is read-only, so a throwaway one makes the line and the shell adds it:
   ```bash
   dir=$(sudo mktemp -d)
   image=$(sudo docker inspect -f '{{.Config.Image}}' mosquitto)
   sudo docker run --rm -it --network none -v "$dir:/w" "$image" mosquitto_passwd -c /w/line room-sensor-1
   sudo sh -c "cat '$dir/line' >> '<config folder>/<password file>'"
   sudo rm -r "$dir"
   ```
   The file's name is on the `password_file` or `plugin_opt_password_file` line of the broker's `mosquitto.conf`, and its
   folder is the host side of `/mosquitto/config`. To change a password, delete that login's old line first. Keep the
   file's owner and mode, or the broker can't read it at its next start. Use a long random password
   (`openssl rand -hex 24`): MQTT here has no encryption of its own, only the Wi-Fi's.
3. **host_vars** for ai-box: `mqtt_lan_enabled: true`, and `lan_cidr` (such as `x.y.z.0/24`) if it isn't there yet.

## Run

```bash
ansible-playbook playbooks/mqtt-lan.yml --check --diff </dev/null 2>&1 | cat   # would_delete must be empty
ansible-playbook playbooks/mqtt-lan.yml </dev/null 2>&1 | cat
ansible-playbook playbooks/mqtt-lan.yml </dev/null 2>&1 | cat                  # again: changed=0
```

The broker restarts once, for a few seconds. The play stops before changing anything when the broker isn't set up the way
it expects, and says what it found.

## Check

From a computer on the home network, with the sensor's login. `read` keeps the password out of your shell history:
```bash
read -rs PW
mosquitto_pub -h <ai-box LAN address> -u room-sensor-1 -P "$PW" -q 1 -t home/room-sensor-1/event -m '{"type":"test"}'
```
A wrong password must be refused. Then switch the device on and look at the Devices page.

## Another device later

Add its id to `mqtt_lan_nodes`, make its login, run the playbook.

## After a Home Assistant deploy

Home Assistant's own role writes `mosquitto.conf`. If it drops the `acl_file` line, the proxy refuses to start again, but
one that is already running stays up. Run `playbooks/mqtt-lan.yml` after every deploy of that role.

## A device on the home network is refused, but the check on ai-box passes

Look for other firewall tables: `sudo nft list tables`. The Home Assistant setup has its own guard
(`home-assistant-guard.service`), which isn't in this repo and blocks 1883 from everywhere but the host unless told
otherwise. `--check` and UFW don't show it.

## Turn it off

`mqtt_lan_enabled: false`, then run the playbook. At once, by hand:
`sudo systemctl disable --now homelab-mqtt-lan.socket homelab-mqtt-lan.service`

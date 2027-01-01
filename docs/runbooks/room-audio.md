# Room speakers

The gaming PC's sound, played on Wi-Fi speaker receivers through the AI host (CONTRACTS §20).

PC (PipeWire, port 4711) → AI host (Snapserver, port 1704) → ESP32 receivers → speakers.

Addresses below are placeholders. Real ones go in host_vars only, never in a commit.

## Set up
1. In the router, reserve a fixed address for the AI host, the PC and each receiver.
2. Add the receivers to the AI host's host_vars:
   ```yaml
   room_audio_receivers:
     - <receiver-1-lan-ip>
   ```
   Router can't reserve addresses? Leave the list out and set `room_audio_lan_receivers: true` and `lan_cidr: <x.y.z.0/24>`
   instead. Every device on the home network can then connect and hear the PC's sound, so use it only on a network you trust. The
   AI host and the PC still need addresses that don't change: set them on the machines themselves.
3. Look at what would change:
   ```bash
   .venv/bin/ansible-playbook playbooks/room-audio.yml --check --diff </dev/null 2>&1 | cat
   ```
   **Stop unless `would_delete` is empty.** The firewall role removes every rule the checkout doesn't declare, so a branch
   without another feature's rules would close that feature's ports. `would_add` should list only port 1704, once per
   receiver, or once in all with `room_audio_lan_receivers`. On a first check, one "Could not find the requested service snapserver" error is expected and ignored.
4. Run it without `--check --diff`, then once more. The second run must say `changed=0`.
5. On the PC, make a "Room speakers" output. Create `~/.config/pipewire/pipewire.conf.d/room-speakers.conf`:
   ```
   context.modules = [
     { name = libpipewire-module-protocol-simple
       args = {
         capture = true
         audio.rate = 48000
         audio.format = S16
         audio.channels = 2
         audio.position = [ FL FR ]
         server.address = [ "tcp:<pc-lan-ip>:4711" ]
         capture.props = {
           node.name = "room_speakers"
           node.description = "Room speakers"
           media.class = Audio/Sink
         }
       }
     }
   ]
   ```
   Run `systemctl --user restart pipewire`. **Room speakers** appears as an output only while the AI host is connected, a few
   seconds later, so if it doesn't, do step 6 first. Pick it.
6. Open port 4711 on the PC to the AI host and nothing else. It has no password: whoever reaches it hears the PC. Some
   zones (`public`) block the port until the first rule below is added. Fedora Workstation's default zone usually leaves
   ports above 1024 open to everyone, which the second rule stops.
   ```bash
   ZONE=$(firewall-cmd --get-zone-of-interface=<pc-lan-interface>)
   sudo firewall-cmd --permanent --zone=$ZONE --add-rich-rule='rule family="ipv4" source address="<ai-host-lan-ip>" port port="4711" protocol="tcp" accept'
   sudo firewall-cmd --permanent --zone=$ZONE --add-rich-rule='rule family="ipv4" source NOT address="<ai-host-lan-ip>" port port="4711" protocol="tcp" reject'
   sudo firewall-cmd --reload
   ```
   If the AI host's address ever changes, remove both old rules (`--remove-rich-rule`) before adding new ones: the old
   reject rule would block the new address. Check from another device that `nc -vz <pc-lan-ip> 4711` is refused.

## Use
A new receiver starts at 40%. The PC's own volume and mute change all of them together while **Room speakers** is the
chosen output. Changes arrive as late as the sound does, about half a second at the default buffer. If the AI host
disconnects, the PC falls back to another output until it returns. Tested on PipeWire 1.6.2 with a stand-in for the AI
host, not yet with real receivers.

One pair at a time, on the AI host. The first command lists each receiver's `id`:
```bash
curl -s http://127.0.0.1:1780/jsonrpc -d '{"id":1,"jsonrpc":"2.0","method":"Server.GetStatus"}' | python3 -m json.tool
curl -s http://127.0.0.1:1780/jsonrpc -d '{"id":1,"jsonrpc":"2.0","method":"Client.SetVolume","params":{"id":"<id>","volume":{"muted":false,"percent":60}}}'
```

There is a control page at `http://<ai-host-lan-ip>:1780`, off by default because it has no login (CONTRACTS §20.3). To
allow it from the PC, set `room_audio_lan_control: true` in the AI host's host_vars and run the playbook. The AI host itself can't open that address; use `127.0.0.1` there.

**After adding, removing or changing a receiver, always run `playbooks/room-audio.yml`.** `ai-server.yml` alone changes only
the firewall.

**Updates:** the host's automatic updates may never bring Snapserver a fix. Now and then:
`sudo apt update && sudo apt install --only-upgrade snapserver`. If it asks about `/etc/snapserver.conf`, keep the current
version (N): the package's own config listens on every address.

## When there is no sound
Stop at the first check that fails.
1. On the AI host, `systemctl status snapserver`. Stuck in `start-pre`: the host doesn't have its LAN address.
2. The playbook says Snapserver's sources are "not just PC", or `systemctl status` shows it crashing:
   `sudo systemctl restart snapserver` loads the source from the config again.
3. A receiver isn't in the list from the first command under "Use": the AI host's address on the receiver's own page is
   wrong, its address isn't in `room_audio_receivers` or changed in the router (neither matters with
   `room_audio_lan_receivers: true`), or only `ai-server.yml` was run.
4. `PC sound is idle` in the playbook's last line while music plays: the PC isn't using the Room speakers output, or its
   firewall blocks 4711 from the AI host. After server restarts the PC can show leftover "Room speakers" outputs. Run
   `systemctl --user restart pipewire` to clear them.
5. Everything is connected but silent: check `muted` in the list, then the receiver's wiring.

Skipping: raise `room_audio_buffer_ms` by 100, up to 700. Late video: lower it by 100 at a time.

## Turn it off
```bash
sudo systemctl disable --now snapserver
```
Then empty `room_audio_receivers`, set `room_audio_lan_receivers: false`, and close the port. With
`room_audio_lan_receivers` there is one rule:
```bash
sudo ufw delete allow in on <lan_iface> from <lan_cidr> to any port 1704 proto tcp
```
With a list there is one per receiver: use its address in place of `<lan_cidr>`. Check with `sudo ufw show added`.
`playbooks/ai-server.yml` closes the ports too, but it stops before the firewall step if anything on the host listens on
UDP 5353, as Home Assistant does. The room-audio playbook can't be used for this: with the speakers off, it stops at its
first check and changes nothing.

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
3. Look at what would change:
   ```bash
   .venv/bin/ansible-playbook playbooks/room-audio.yml --check --diff </dev/null 2>&1 | cat
   ```
   **Stop if the firewall part wants to delete rules.** The firewall role removes every rule the checkout doesn't declare,
   so a branch without another feature's rules would close that feature's ports.
   On a first check, two "Could not find the requested service snapserver" errors are expected and ignored.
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
         server.address = [ "tcp:4711" ]
         capture.props = {
           node.name = "room_speakers"
           node.description = "Room speakers"
           media.class = Audio/Sink
         }
       }
     }
   ]
   ```
   Run `systemctl --user restart pipewire` and pick **Room speakers** as the output. Port 4711 has no password: whoever
   reaches it hears the PC. Allow it from the AI host only in the PC's firewall. This repo doesn't manage that rule.

## Use
Open `http://<ai-host-lan-ip>:1780` on the PC for volume and mute. A new receiver starts at 40%.

## When there is no sound
Stop at the first check that fails.
1. On the AI host, `systemctl status snapserver`. Stuck in `start-pre`: the host doesn't have its LAN address.
2. Open the control page. It doesn't open: check the 1780 rule in `sudo ufw status` and that you're on the PC.
3. A receiver is missing from the page: its address isn't in `room_audio_receivers`, or it changed in the router.
4. `PC sound is idle` in the playbook's last line while music plays: the PC isn't using the Room speakers output, or
   its firewall blocks 4711 from the AI host.
5. Everything is connected but silent: check mute on the page, then the receiver's wiring.

Skipping: raise `room_audio_buffer_ms` by 100, up to 700. Late video: lower it by 100 at a time.

## Turn it off
```bash
sudo systemctl disable --now snapserver
```
Then empty `room_audio_receivers` and run `playbooks/ai-server.yml`, which closes both ports. The room-audio playbook
refuses an empty list.

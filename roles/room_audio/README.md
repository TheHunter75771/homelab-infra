# room_audio

Snapserver on the AI host (docs/CONTRACTS.md §20). It fetches the gaming PC's sound and plays it in step on the ESP32
speaker receivers. Playbook: `playbooks/room-audio.yml`. Steps for the owner: `docs/runbooks/room-audio.md`.

- **Needs** `lan_ip`, `gaming_pc_lan_ip` and `room_audio_receivers` in host_vars. All three are identifiers.
  `room_audio_lan_receivers: true` with `lan_cidr` replaces the list when the router can't keep addresses fixed.
- **Installs** Ubuntu's `snapserver`, a config, a systemd drop-in, and Snapweb (the control page) at the version and
  sha256 in `versions.yml`. Ubuntu's package has only a placeholder page.
- **Order matters:** the config is written before the package, because the package starts the service itself and its own
  config listens on every address.
- **Control API (1780):** loopback only unless `room_audio_lan_control` is true. It has no login; read §20.3 first.
- **Boot:** Snapserver logs an error and keeps running when it can't bind, so systemd would call it healthy while
  nothing listens. The drop-in waits for `lan_ip` first.
- **Firewall:** the rules are in `group_vars/ai_servers` (`room_audio_firewall_rules`), not in this role.

Test (offline): `ansible-playbook -i localhost, -c local roles/room_audio/tests/test_render.yml </dev/null 2>&1 | cat`

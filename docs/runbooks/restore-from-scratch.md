# Runbook: rebuild the server from scratch

Use this for a dead SSD, a reinstall, or a new box. Prerequisites:
- Ubuntu Server LTS installed with OpenSSH
- this repo and its venv on the workstation
- the **ansible-vault password** (it's in the password manager)
- the private `inventory/host_vars/` (it's in the workstation's backups)

Commands on the box run as the admin user, with `sudo` where shown.

## 1. Network identity
1. Tailscale admin console: delete the old node. Join the new box **with the same machine name** (the `tailscale_serve` role checks it equals `tailnet_fqdn`) and **as `tag:server`** (`sudo tailscale up --advertise-tags=tag:server`, or use a tagged auth key). Untagged, the edge heartbeat's grant doesn't match, which means false "offline" alerts. Then set the node's IP back to the old one so the inventory still matches.
2. Put the workstation's admin key on the admin user.
3. **The new box has new SSH host keys.** On the workstation, drop the old ones and re-accept the new ones only after comparing fingerprints (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the box's console):
   ```bash
   ssh-keygen -R <tailnet_fqdn>; ssh-keygen -R <lan_ip>
   ssh <admin>@<tailnet_fqdn> true; ssh <admin>@<lan_ip> true
   ```
   Both entries matter: Ansible uses the tailnet name, and the nightly backup pull uses the LAN IP with `BatchMode`.

## 2. Bootstrap once
You type the sudo password: `.venv/bin/ansible-playbook playbooks/bootstrap.yml -K`

## 3. Converge
**First, on the workstation: set the archive you'll restore aside.** The converge starts the new box's nightly backup, and an empty box makes a valid but empty archive. The pull keeps the older copies (the newest 14 complete ones, and everything from the last 30 days), but a copy that no job touches is safer:
```bash
ls ~/backups/mediaserver/nightly/v2/appdata/
cp -p ~/backups/mediaserver/nightly/v2/appdata/appdata-<stamp>.tar ~/
```
`.venv/bin/ansible-playbook playbooks/site.yml`, then run it again and expect `changed=0`.

**A new or blank media drive.** The `storage` role never formats unless told to, for one run, and even then it refuses any disk that has a filesystem, partition table or readable backup superblock. Retail drives ship formatted (exFAT/NTFS), so wipe the **right** disk first:
1. Identify it by serial, not by `sdX`: `lsblk -o NAME,SIZE,MODEL,SERIAL,TRAN`, then `ls -l /dev/disk/by-id/ | grep -i <serial>`.
2. Dry run: `sudo wipefs -n /dev/disk/by-id/<id>`. It lists what would be erased. Stop if it shows anything you didn't expect.
3. Wipe: `sudo wipefs -a /dev/disk/by-id/<id>`.
4. Format and converge, for this run only:
   ```bash
   .venv/bin/ansible-playbook playbooks/site.yml -e storage_format_media=true -e storage_format_device=/dev/disk/by-id/<id>
   ```
   The role formats with the **existing** `media_uuid` (`mkfs -U`), so `host_vars` needs no change. **Unplug the old drive first**, because both would carry the same UUID.

## 4. Restore app data (optional; the default is a clean start)
There's no restore playbook yet, so do it by hand:
1. **Pick the archive:** the newest `appdata-<stamp>.tar` from **before** the failure. One named `.partial.tar` lacks the database that failed that night; use it only for what is newer in it, on top of a complete one.
   If the box's own `/srv/homelab/backups/appdata/` survived, use its newest archive and check its `sha256sum` matches the workstation's copy (`~/backups/mediaserver/nightly/v2/appdata/`). Otherwise copy that file to the box. Then:
   ```bash
   sudo mkdir -m 0700 /var/tmp/restore &&
     sudo tar -xpf /path/to/appdata-<stamp>.tar -C /var/tmp/restore &&
     sudo sh -c 'cd /var/tmp/restore && sha256sum -c MANIFEST.sha256'
   ```
   `File exists` means an earlier attempt left the folder. Remove it (`sudo rm -rf /var/tmp/restore`) and run all three again: step 4 copies every database it finds there, so it must hold this archive only.
   **Stop if any line isn't OK.** sudo keeps the owners stored in the archive. The extracted tree holds secrets (Usenet login, *arr/SABnzbd/Jellyfin/Jellyseerr API keys, the VAPID private key), so keep it root-only (your own shell can't `cd` into it; the commands below don't need to) and finish with `sudo rm -rf /var/tmp/restore`.
2. Stop what you're restoring:
   ```bash
   sudo docker compose -f /srv/homelab/stacks/media/compose.yaml stop
   sudo systemctl stop homelab-calendar-view   # first: it would start the calendar again
   sudo systemctl stop homelab-calendar
   ```
   and `sudo systemctl stop homelab-dashboard` if you're restoring push devices or dashboard data. If the calendar was already used on this box, move `/srv/homelab/data/calendar` aside first (`calendar.md`, "Restore everything"), so two git histories don't mix.
3. App files, keeping the owners stored in the archive (no blanket chown):
   ```bash
   sudo tar -xpzf /var/tmp/restore/files.tar.gz --numeric-owner -C /srv/homelab/data
   ```
   **The calendar is the exception.** Its account has no fixed uid, so a rebuilt box may have given it another one:
   ```bash
   sudo chown -R calendar:calendar /srv/homelab/data/calendar
   sudo -u calendar rm -f /srv/homelab/data/calendar/collections/.git/index.lock
   ```
4. SQLite databases. Every file under `sqlite/` goes over the same path under `/srv/homelab/data/`, including Jellyseerr's `jellyseerr/db/db.sqlite3`, which isn't a `*.db`:
   ```bash
   sudo sh -c 'cd /var/tmp/restore/sqlite && find . -type f -exec sh -c '\''d="/srv/homelab/data/${1#./}"; rm -f "$d-wal" "$d-shm" "$d-journal" && cp -p "$1" "$d"'\'' _ {} \;'
   ```
   The leftover `-wal`, `-shm` and `-journal` files belong to the old database; SQLite would apply them to the restored one and damage it.
5. Push devices (optional; otherwise phones subscribe again): `sudo tar -xpzf /var/tmp/restore/push.tar.gz -C /srv/homelab/push`, then `sudo chown -R dashboard:dashboard /srv/homelab/push && sudo chown root:dashboard /srv/homelab/push/vapid.json` (archives from before Dashboard v2 carry the old `pushcore` uid, which is the same uid 10101, so this is a no-op for them).
6. Dashboard data and alert history (optional; only archives that contain `dashboard.tar.gz`/`notify.tar.gz`, since older ones don't). With `homelab-dashboard` still stopped:
   ```bash
   sudo tar -xpzf /var/tmp/restore/dashboard.tar.gz -C /var/lib/homelab-dashboard
   sudo tar -xpzf /var/tmp/restore/notify.tar.gz -C /var/lib/homelab-notify
   sudo stat -c '%a %U %n' /var/lib/homelab-dashboard /var/lib/homelab-dashboard/settings.json
   ```
   Expect `750 dashboard` and `600 dashboard`. The archive stores numeric owners and modes, and `tar -p` under sudo restores them, so don't chown. `dashboard.tar.gz` brings back the settings (Jellyfin/Jellyseerr API keys, renewal dates, thresholds), the drive samples and the uptime rollups. `notify.tar.gz` holds only `history.jsonl`, never the notifier's dedupe state. Then `sudo systemctl start homelab-dashboard`.
7. **Don't restore `bootgate.tar.gz`.** Its state is stale and the gate rebuilds it.
8. **Use the same app versions the backup came from:** `inventory/group_vars/all/versions.yml` at that commit, plus any version set from the dashboard that the repo didn't have yet. Those are in the archive (from 2026-12-21 on, and only if there were any):
   ```bash
   sudo tar -xOzf /var/tmp/restore/pins.tar.gz ./pins.json
   ```
   For each entry, put its `image` in `versions.yml` and re-run `playbooks/site.yml` before starting that app. Don't copy the file onto the box: once `versions.yml` has the pins it isn't needed, and a stale record can make role `stacks` stop with a conflict.
   Start the stacks (`sudo docker compose -f ... up -d`), the calendar (`sudo systemctl start homelab-calendar`, then `sudo systemctl start homelab-calendar-view`) and, if you stopped it and skipped step 6, `sudo systemctl start homelab-dashboard`. Check them, then upgrade. Check list:
   - Sonarr/Radarr: series and movies, root folders, download client, Connect.
   - Prowlarr: the indexer and its app links.
   - SABnzbd: the server and categories.
   - Jellyfin: wizard done, libraries present. **Dashboard → Networking → LAN networks** includes `100.64.0.0/10` and `!172.30.10.0/24`, and the admin's *Allow remote connections* is off. A backup from before 2026-10-25 has neither; fix them per `first-run-apps.md` §1 steps 6–7, in that order.
   - Jellyseerr: `initialized`, with its Radarr/Sonarr servers.
   - Lidarr: artists, root folder, download client. Navidrome: users and playlists (the M3U copies are in `navidrome/playlists-export/`). Explo: each user's config is there and its next run succeeds.
   - Calendar: `sudo -u calendar git -C /srv/homelab/data/calendar/collections fsck` shows no errors, a phone syncs, and the wall screen shows today.

   **Rehearsed 2026-10-25:** extract and verify take under a second, each app is up within about 5 s, and the whole thing is about 5 minutes hands-on. In an *offline* restore, Jellyseerr's `/api/v1/status` (its healthcheck) takes about 7 s per call because it checks GitHub releases, so the container can show unhealthy until the network is back. That's harmless.
9. **Start the tunnel:** re-run `playbooks/site.yml`. Role `stacks` holds the tunnel back while Jellyfin's startup wizard is unfinished, so the §3 runs on the empty box left it off. The restored Jellyfin's wizard is done, so this run starts `cloudflared`. Expect `changed` only on the edge stack; a run after that is `changed=0`.

## 5. Off-box pieces
Re-run `playbooks/gaming-pc.yml` and `playbooks/edge.yml`. Check the Cloudflare side with `terraform/cloudflare/plan-guard.sh`: the plan should show no changes (the tunnel route, DNS and zone settings still match the code; see that module's README). Cloudflare isn't on the box, so a box restore doesn't touch it.

## 6. Prove it
- Push test: `sudo homelab-notify --title test --body test` (all devices), or `sudo homelab-notify --test --title test --body test` (devices labelled `test` only).
- A reboot test.

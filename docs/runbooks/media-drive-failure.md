# Runbook: media drive lost or failed

Use this when you get **"Media drive lost"** (it dropped while running) or **"Media drive failed"** (missing at boot, after the one power-cycle).

## What the system already did
- **Lost while running:** the watcher stopped the media stack (Jellyfin, *arr, SABnzbd, Jellyseerr). Everything else keeps running.
- **Failed at boot:** the gate waited 12 min, ran the repair ladder (udev re-trigger, USB port reset or power-cycle, mount retry, read-only `fsck -n`), power-cycled **once**, waited again, then gave up **without rebooting again**. **Docker is held down**, so no containers run, including the tunnel. The dashboard (a host service) and the push alerts keep working. SSH over the tailnet still works.
- In both cases a retry runs every 5 minutes. When the drive comes back, everything restarts on its own and you get **"Media drive back"**. That includes a drive that is still connected but turned read-only after a USB error: the retry unmounts and mounts it once.
- If stopping the media apps, starting Docker or sending a push failed, the gate tries again (every minute or every 5 minutes; a push that keeps failing every 15 minutes) until it works.
- **A recovered drive starts Docker and the media apps again, even if you stopped Docker by hand meanwhile.** To keep them down, pause the gate first (the first command of step 5).

## Steps
1. **Physical check:** is the drive's USB cable seated (rear port, no hub)? Is its power brick on, and is the light on? Re-seat the cable.
2. **Wait up to 5 minutes** for "Media drive back". Or trigger the retry now: `ssh <admin>@<host> touch /run/bootgate/rerun` (works without sudo for the admin user).
3. **Still failing? Look at what the gate saw:**
   ```bash
   cat /var/lib/bootgate/status; tail -5 /var/lib/bootgate/history.jsonl
   sudo journalctl -t bootgate -b --no-pager | tail -30
   sudo journalctl -k -b | grep -iE 'usb|uas|sd[a-z]|reset|disconnect' | tail -30
   lsblk -o NAME,SIZE,TRAN,MOUNTPOINT,LABEL
   ```
   - The drive isn't in `lsblk`: a power, cable or port problem. Try another rear port, or the drive's own power cycle.
   - It's in `lsblk` but the gate says verify failed: check `findmnt /media` and the history detail (wrong UUID, sentinel missing, write test failed).
4. **The journal says "write test failed" on every retry** (`Read-only file system` or `Input/output error`), although the drive is in `lsblk`:
   - **"still in use, so it was not mounted afresh":** a process on the host has files open on `/media`. Find it with `sudo fuser -vm /media`, stop it, then `touch /run/bootgate/rerun`.
   - **"the media apps are not stopped yet":** the gate doesn't renew the mount under running apps. Stop them: `sudo docker compose -f /srv/homelab/stacks/media/compose.yaml stop`. The next retry goes on from there.
   - **Docker was stopped while stopping the media apps was unfinished** (`sudo bootgate status` shows `media stack stop still pending: yes`): the gate never starts Docker just to stop the apps. If their containers live on, they keep the failed mount, and the recovery doesn't complete until you start Docker: `sudo systemctl start docker`. The gate then stops the apps and goes on.
   - **It still fails after mounting afresh:** treat it as filesystem errors, step 5.
5. **Filesystem errors** (the history says `fsck -n` found problems, or step 4 sent you here). The gate never repairs the filesystem itself. After a boot-time failure Docker is held and nothing uses `/media`. With status `media-lost` Docker is running, so check first that the media apps are stopped: `sudo docker compose -f /srv/homelab/stacks/media/compose.yaml ps` should list none. By hand, **in this order**:
   ```bash
   sudo systemctl stop bootgate-watch.timer bootgate-retry.timer bootgate-rerun.path   # pause the gate FIRST
   systemctl is-active bootgate.service bootgate-retry.service bootgate-watch.service   # none may print "activating"; if one does, wait and re-check
   findmnt /media && sudo umount /media      # unmount only if something is mounted
   sudo e2fsck -f /dev/disk/by-uuid/<media_uuid>   # if that link is missing (damaged superblock), use the lsblk name, e.g. /dev/sdX1
   sudo systemctl start bootgate-watch.timer bootgate-retry.timer bootgate-rerun.path
   touch /run/bootgate/rerun
   ```
   - **Don't run any `docker` command while the status is `failed`.** Docker is held by the gate, and any docker CLI call starts it, which starts a new gate run (USB reset, remount) in the middle of your repair.
   - Answer e2fsck's prompts yourself, and read them.
6. **Never** remove the sentinel file or edit `/var/lib/bootgate/attempts` to force things. The attempts counter is what prevents boot loops. A successful retry resets it.

## After recovery
- Check that everything is healthy: the dashboard's Apps screen (it runs outside Docker, so it stays reachable even while the gate holds Docker), or `sudo docker ps`. Expect 8 healthy containers: cloudflared, jellyfin, jellyseerr, prowlarr, radarr, sabnzbd, sonarr, wol-relay.
- **The media apps are still down although the status is `ok`:** if the system disk was full or read-only when the drive was lost, a reboot in that state makes the gate forget that it had stopped them. Free some space (`df -h /`), check `sudo bootgate status`, then start them: `sudo docker compose -f /srv/homelab/stacks/media/compose.yaml up -d`. The same goes if both the disk and `/run` were full: the gate then can't remember anything. It still stops the apps and sends one alert, and the status reads as unknown, never as an old `ok`, unless `/run` can't even take an empty file.
- If this keeps happening, it's hardware (the evidence on file points to power or cabling). Plan a new cable, a powered hub or a replacement drive.

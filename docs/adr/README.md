# Architecture decision records

Short records of why things are the way they are. Format: context, decision, consequences.

- [ADR 0001: Rebuild the app layer from code, keep the OS](0001-rebuild-the-app-layer-from-code-keep-the-os.md)
- [ADR 0002: Claude builds, the owner reviews (team rules)](0002-claude-builds-the-owner-reviews-team-rules.md)
- [ADR 0003: Drop Caddy; tunnel for public, tailscale serve for private](0003-drop-caddy-tunnel-for-public-tailscale-serve-for-private.md)
- [ADR 0004: Everything waits for the media drive (boot gate)](0004-everything-waits-for-the-media-drive-boot-gate.md)
- [ADR 0005: Web Push via a self-hosted PWA instead of ntfy](0005-web-push-via-a-self-hosted-pwa-instead-of-ntfy.md)
- [ADR 0006: Clean start for the media apps](0006-clean-start-for-the-media-apps.md)
- [ADR 0007: Backups pulled to a workstation, read-only](0007-backups-pulled-to-a-workstation-read-only.md)
- [ADR 0008: Security patches automatic, reboots manual](0008-security-patches-automatic-reboots-manual.md)
- [ADR 0009: Public repository, private identifiers](0009-public-repository-private-identifiers.md)
- [ADR 0010: OpenSSH keys over the tailnet instead of Tailscale SSH](0010-openssh-keys-over-the-tailnet-instead-of-tailscale-ssh.md)
- [ADR 0011: Versions pinned in one file; Ubuntu sudo-rs workaround](0011-versions-pinned-in-one-file-ubuntu-sudo-rs-workaround.md)
- [ADR 0012: MVP first, extras after](0012-mvp-first-extras-after.md)
- [ADR 0013: The dashboard runs on the host, outside Docker](0013-dashboard-runs-on-the-host-outside-docker.md)
- [ADR 0014: Dashboard v2.0 is tailnet-only](0014-dashboard-v2-is-tailnet-only.md)
- [ADR 0015: The dashboard has its own origin](0015-the-dashboard-has-its-own-origin.md)
- [ADR 0016: Public Jellyfin moves to a subdomain; the apex is a static homepage](0016-public-jellyfin-on-a-subdomain.md)
- [ADR 0017: The household calendar is Radicale from the distro, on the host, tailnet only](0017-household-calendar-radicale-on-the-host.md)
- [ADR 0018: The wall-screen calendar view is a read-only page fed by a read-only CalDAV login](0018-wall-screen-calendar-view.md)
- [ADR 0019: Updates by hand, security fixes first; no Renovate](0019-updates-by-hand-security-fixes-first.md)
- [ADR 0020: The tailnet policy is code, and only an exact plan passes](0020-tailnet-policy-as-code.md)

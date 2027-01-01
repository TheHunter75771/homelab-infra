# ADR 0004: Everything waits for the media drive (boot gate)

- Status: accepted (2026-10-23/24)

## Context
The USB media drive sometimes appears minutes late at cold boot and has dropped off while running. `nofail` fstab mounts let apps start against an empty folder.

## Decision
A systemd oneshot gate verifies UUID + sentinel + a write test before Docker may start (`Requires=`). Then a repair ladder, at most one power-cycle (and only during boot), then a push alert. A retry timer and a drop-out watcher stop the media apps if the drive is lost.

## Consequences
No silent empty-library state and no boot loops. Docker, and therefore every container, is down while the drive is missing; SSH and Tailscale stay up.

## Update (2026-12-21)
- The gate finishes its own one-shot actions (stopping the media apps, starting Docker) until each has worked once, then leaves them alone, so an owner's manual stop is respected.
- The "lost" and "back" pushes are repeated until sent once, and the notifier sends without dedupe when its state is unusable: an alert matters more than a possible duplicate.
- A recovered drive starts Docker and the media apps again, even if Docker was stopped by hand while it was gone.
- Its decisions no longer depend on the system disk being writable, except the power-cycle, which still needs `attempts` on disk.
- Runtime state the gate relies on is in a root-only directory, apart from the group-writable one for the re-run trigger.

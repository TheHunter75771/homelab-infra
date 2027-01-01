# ADR 0007: Backups pulled to a workstation, read-only

- Status: accepted (2026-10-23/24)

## Context
Off-box copies are needed, but the server should hold no credentials to other machines.

## Decision
Nightly integrity-checked archives on the server (sqlite `.backup` + a manifest). A workstation user timer pulls them through an `rrsync -ro`-restricted, source-restricted key. The workstation's existing restic job adds the second copy.

Amended 2026-12-21: the workstation's copies don't follow the server's. The pull only adds verified archives and applies its own retention (the newest 14 complete ones and every complete one from the last 30 days; of the partial ones, the newest 14 from the last 30 days). A night with one unreadable database still yields an archive of the rest, marked partial and reported as a failure.

## Consequences
A compromised server can't reach the workstation. Rebuilding or losing the server doesn't touch the copies already pulled. The workstation holds about 30 archives instead of 14, and up to about 45 while one database keeps failing: complete ones are only removed after a run without errors, partial ones also while the server has no recent complete success. If an archive is rejected, nothing is removed until a later run accepts everything. A pull that fails on the workstation shows there (`systemctl --user --failed`) and, once no session has connected for 4 days, on the dashboard; there is no push from the workstation. Two copies in one house is an accepted risk. The media library itself is not backed up.

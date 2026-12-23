# ADR 0019: Updates by hand, security fixes first; no Renovate

- Status: accepted (2026-12-19)

## Context
Renovate was configured (PR #14) to open update PRs for the image pins in `versions.yml`, which Dependabot
can't read. It still needed its GitHub app installed. Every update PR needs a human merge and then a deploy,
and nobody does weekly review passes, so update PRs pile up instead of landing: Dependabot's #19 and #20 sat
open with failing checks. A PR nobody merges updates nothing. The host OS already patches itself (ADR 0008);
the app images don't.

## Decision
- The Renovate app is not installed. `.github/renovate.json5` stays, unused, so Renovate can be turned on
  later. This replaces "Renovate later" in ADR 0011.
- Dependabot's version updates are off (`open-pull-requests-limit: 0` for every ecosystem). Its security-fix
  PRs stay on: they're a separate repo setting with their own limit.
- The owner watches GitHub releases for Jellyfin and cloudflared, the two pieces the internet can reach
  (ADR 0003, ADR 0016), and bumps those pins by hand when a release fixes a security issue. Other images move
  when there's a reason: an advisory, a fix that's needed, or other work on that app.

## Consequences
- Fewer PRs, and the ones that arrive are worth merging.
- Pins drift. Tailnet-only apps can run months behind. Nobody outside the tailnet can connect to them, but
  they still fetch from the internet (indexers, Usenet), so a flaw in how they handle a download is the
  risk that's left.
- A security fix inside any image other than Jellyfin or cloudflared can be missed.
- CI can break when GitHub retires an old action runtime. It gets fixed when that happens.
- To go back: install the Renovate app, and set the Dependabot limits back to 5.

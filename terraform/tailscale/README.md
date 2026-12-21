# Tailnet policy as code (OpenTofu)

The Tailscale policy (who may reach which port), managed the way `terraform/cloudflare/` manages
Cloudflare: the live policy is adopted with an `import {}` block, state and plans are encrypted, and
nothing is applied without a reviewed plan.

**Status: not adopted yet.** The module is tested against a fake Tailscale API. Its first run against
the live tailnet is still to do (below), and until then the admin console stays the place to edit.

**Never paste `tofu plan`, `tofu show` or `tofu state` output into a GitHub issue, PR or comment.**
The repo is public and that output holds every login. Share the `Plan:` line only.

| File | What |
|---|---|
| `../../tailscale/policy.example.hujson` | The policy itself: tags, groups, grants, tests. Public, no logins |
| `policy.tf` | Puts the logins from `terraform.tfvars` into the two empty groups; `prevent_destroy` |
| `imports.tf` | Adopts the one live policy |
| `plan-guard.sh` | The Cloudflare guard (a symlink): plans, fails on any delete |
| `drift-check.sh` | Stricter: passes only on "1 to import" with nothing else, or "No changes." |
| `policy.py` | `compare`: does a private copy of the live policy mean the same as the public file? |
| `tests/` | `test_policy.py` (the rules, offline) and `test_drift.py` (real provider, fake API) |

## Why a stricter check than Cloudflare's

The policy is one object, and every update replaces all of it. The provider sends no "only if
unchanged" condition with an update, so an edit made in the admin console between the plan and the
apply is lost without a warning. A plan that only says `1 to change` can therefore cut the heartbeat
or a phone off, and a delete guard would let it through.

## Credentials

An OAuth client (admin console > Settings > Trust credentials) with the **policy file: read** scope
only, in `~/.config/homelab-infra/tailscale.env`, mode 600:

```
TAILSCALE_OAUTH_CLIENT_ID=...
TAILSCALE_OAUTH_CLIENT_SECRET=...
```

With a read-only credential an apply is refused by Tailscale, whatever this code says. Planning also
calls Tailscale's validate endpoint, which runs the policy's `tests` and changes nothing. If the read
scope turns out not to cover it, the plan stops with a permission error: don't widen the scope
without deciding to. The state passphrase is the Cloudflare one (`tofu-state.key`).

## First run (read-only)

```bash
cd terraform/tailscale
cp terraform.tfvars.example terraform.tfvars && chmod 600 terraform.tfvars   # then fill in the logins
set -a; . ~/.config/homelab-infra/tailscale.env; . ~/.config/homelab-infra/tofu-state.key; set +a
tofu init
./drift-check.sh
```

It must print exactly `Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.` If it reports drift:

1. Save the live policy from the admin console to a private file outside the repo (mode 600) and run
   `./policy.py compare <file>`. It names the places that differ, never the values.
2. **"Same meaning":** only comments, or the order of the logins, differ. The provider compares those
   too. Match the logins' order in `terraform.tfvars`, and copy the live comments into the public
   file if they hold no identifiers.
3. **Anything else** is a real difference. Change the public file to match the live policy, not the
   other way round, in a reviewed PR. Tags, groups and ports only: no logins, addresses or device names.
4. Repeat until the check passes. Delete the private copy.

Applying (which only records the import) is a separate decision and needs a plan saved by
`./plan-guard.sh --keep`. After that, change the policy here and not in the console.

## The heartbeat rule

The edge VPS checks the media server every 2 minutes (role `heartbeat`): a Tailscale ping, then TCP
22. The policy gives `tag:edge` that one port and nothing else. `test_policy.py` reads the port from
the role's defaults and fails if the grant is missing, on another port, wider in ports or
destinations, or no longer covered by the policy's own `tests`.

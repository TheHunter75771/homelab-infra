# ADR 0020: The tailnet policy is code, and only an exact plan passes

- Status: proposed (2026-12-21); the live policy has not been imported yet

## Context
The tailnet policy decides who reaches SSH, the dashboard and the admin apps (ADR 0003, ADR 0010, ADR 0014),
but it lived only in the Tailscale admin console. The repo held an example that was pasted in by hand, so
nothing showed when the two differed. Cloudflare is already managed with OpenTofu.

## Decision
- **Same pattern as Cloudflare** (`terraform/tailscale/`): an `import {}` block, encrypted local state,
  `prevent_destroy`, logins only in the git-ignored `terraform.tfvars`.
- **One source.** The module reads `tailscale/policy.example.hujson` and fills its two empty groups. There is
  no second copy of the policy.
- **A stricter guard than Cloudflare's.** The policy is a single object, so an update replaces all of it.
  `drift-check.sh` passes only on a pure import or on no changes.
- **A read-only credential.** The OAuth client gets the policy file's read scope, so an apply can't succeed.
- **Tests at two levels.** Tailscale runs the policy's own `tests` when a plan is made. CI, which has no
  credential, checks the grants offline, including that the edge VPS reaches the server on the heartbeat port
  and nothing else.

## Consequences
- An edit made in the console shows up as drift.
- The provider compares comments as well as rules. Before adoption, the public file has to match the live
  policy's text, not only its meaning. `policy.py compare` separates the two.
- A console edit made between a plan and its apply would be overwritten without a warning. After adoption the
  policy is changed here only.
- Adopting the live policy, and any later apply, needs the owner's explicit decision. An apply also needs a
  credential with write scope, which this setup doesn't have.

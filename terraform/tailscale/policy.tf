# One source for the policy: tailscale/policy.example.hujson, the public file (tags and groups, no
# logins). The logins from terraform.tfvars are put into its two empty groups here, so the public
# file and the managed policy can't drift apart.
locals {
  policy_file = file("${path.module}/../../tailscale/policy.example.hujson")

  admins_slot    = "\"group:admins\": []"
  household_slot = "\"group:household\": []"

  policy = replace(
    replace(local.policy_file, local.admins_slot, "\"group:admins\": ${jsonencode(var.admin_logins)}"),
    local.household_slot, "\"group:household\": ${jsonencode(var.household_logins)}",
  )
}

resource "tailscale_acl" "this" {
  acl = local.policy

  # Never set overwrite_existing_content (it skips the import check) or reset_acl_on_destroy (it
  # resets the tailnet to Tailscale's allow-all default). Unset means off. Writing `false` would show
  # as a change against the imported state, so they stay out; tests/test_policy.py checks that.

  lifecycle {
    prevent_destroy = true

    precondition {
      condition = (
        length(split(local.admins_slot, local.policy_file)) == 2 &&
        length(split(local.household_slot, local.policy_file)) == 2
      )
      error_message = "policy.example.hujson must hold each empty group exactly once; the logins can't be filled in."
    }
  }
}

# Logins identify people, so they have no default and live in the git-ignored terraform.tfvars
# (see terraform.tfvars.example).

variable "state_passphrase" {
  description = "Passphrase for client-side state and plan encryption. Set TF_VAR_state_passphrase from ~/.config/homelab-infra/tofu-state.key."
  type        = string
  sensitive   = true
  nullable    = false

  validation {
    condition     = length(var.state_passphrase) >= 32
    error_message = "state_passphrase must be at least 32 characters (generate it with: openssl rand -base64 32)."
  }
}

variable "admin_logins" {
  description = "Members of group:admins, in the order the live policy lists them."
  type        = list(string)
  nullable    = false

  validation {
    condition     = length(var.admin_logins) > 0
    error_message = "admin_logins is empty: that policy would lock every admin out of the tailnet."
  }

  validation {
    condition     = alltrue([for l in var.admin_logins : can(regex("^[^\\s\"@]+@[^\\s\"@]+$", l))])
    error_message = "admin_logins must be Tailscale logins (name@domain)."
  }
}

variable "household_logins" {
  description = "Members of group:household, in the order the live policy lists them. May be empty."
  type        = list(string)
  nullable    = false

  validation {
    condition     = alltrue([for l in var.household_logins : can(regex("^[^\\s\"@]+@[^\\s\"@]+$", l))])
    error_message = "household_logins must be Tailscale logins (name@domain)."
  }
}

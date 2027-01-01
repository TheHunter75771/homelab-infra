terraform {
  # OpenTofu only: the encryption block below is an OpenTofu feature.
  required_version = "~> 1.11"

  required_providers {
    tailscale = {
      source  = "tailscale/tailscale"
      version = "= 0.30.0"
    }
  }

  # Local backend (the default). The state file is git-ignored and encrypted client-side: it holds
  # the whole live policy, logins included.
  encryption {
    key_provider "pbkdf2" "state" {
      passphrase = var.state_passphrase
    }

    method "aes_gcm" "state" {
      keys = key_provider.pbkdf2.state
    }

    state {
      method   = method.aes_gcm.state
      enforced = true
    }

    plan {
      method   = method.aes_gcm.state
      enforced = true
    }
  }
}

# Credentials come from the environment (TAILSCALE_OAUTH_CLIENT_ID and TAILSCALE_OAUTH_CLIENT_SECRET),
# never from this repo.
provider "tailscale" {}

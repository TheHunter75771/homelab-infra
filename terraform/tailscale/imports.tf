# Adopts the live policy. A tailnet has exactly one, so the id is a fixed word, not an identifier.
# The first plan must read: 1 to import, 0 to add, 0 to change, 0 to destroy (./drift-check.sh).
import {
  to = tailscale_acl.this
  id = "acl"
}

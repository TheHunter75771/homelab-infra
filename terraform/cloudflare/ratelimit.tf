# Sign-in rate limit for public Jellyfin (docs/runbooks/cloudflare.md, section 3). A zone has one
# http_ratelimit ruleset, so any further rate limit belongs in this resource.
#
# Written for the Free plan: one rule, matched on the path only (no host), counted per client
# address over 10 seconds, blocked for 10 seconds. Only this zone's watch. hostname serves such a
# path. Jellyfin ignores letter case in paths, so the rule lowercases it, and it matches every
# Jellyfin sign-in request, whatever comes before or after that part of the path.
#
# It slows password guessing down; it doesn't replace long random passwords.
resource "cloudflare_ruleset" "ratelimit" {
  zone_id = var.zone_id
  name    = "default"
  kind    = "zone"
  phase   = "http_ratelimit"

  rules = [
    {
      description = "Jellyfin sign-in, per client address"
      expression  = "(lower(http.request.uri.path) contains \"/authenticate\")"
      # A plain block: the Jellyfin phone and TV apps cannot solve a challenge.
      action = "block"
      ratelimit = {
        # Cloudflare counts per data center, so its API wants cf.colo.id next to the address.
        characteristics     = ["cf.colo.id", "ip.src"]
        period              = 10
        requests_per_period = 5
        mitigation_timeout  = 10
      }
      enabled = true
    },
  ]

  lifecycle {
    prevent_destroy = true
  }
}

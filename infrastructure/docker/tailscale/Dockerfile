# Mini App ingress (ADR-016): the pinned Tailscale release plus Alpine's latest fixes (ADR-017).
# Bump the tag with Tailscale's security bulletins; the weekly scan reports when it falls behind (ADR-026).
FROM tailscale/tailscale:v1.106.4

# A new OS_REFRESH from deploy.sh re-runs this layer each day.
ARG OS_REFRESH
RUN apk upgrade --no-cache

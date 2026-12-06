#!/usr/bin/env bash
# Inventory for the weekly vulnerability scan (ADR-026): package lists and Go binaries of the
# droplet and its containers, as a tar.gz on stdout. backup.py runs it as root through ssh-gate.sh.
set -euo pipefail
COMPOSE="docker compose -f /opt/maxi_bot/src/infrastructure/docker/docker-compose.yml"
W="$(mktemp -d /tmp/vulnscan.XXXXXX)"
trap 'rm -rf "$W"' EXIT

# The existing paths (globs allowed) of one service's container, under $W/<service>.
# usr/lib/os-release rides along: /etc/os-release links to it, and grype needs it to know the distro.
pull() {
  local service="$1" id
  shift
  id="$($COMPOSE ps -q "$service")"
  if [ -z "$id" ]; then
    echo "skipped $service: not running" >&2
    return
  fi
  mkdir -p "$W/$service"
  docker exec "$id" sh -c 'cd / && ls -d etc/os-release usr/lib/os-release $* 2>/dev/null | tar -cf - -T -' \
    sh "$@" | tar -xf - -C "$W/$service"
}

mkdir -p "$W/host"
tar -C / -cf - etc/os-release usr/lib/os-release var/lib/dpkg/status | tar -xf - -C "$W/host"
pull bot var/lib/dpkg/status 'app/.venv/lib/python3.*/site-packages/*.dist-info/METADATA' \
  'usr/local/lib/python3.*/site-packages/*.dist-info/METADATA'
pull warp lib/apk/db/installed usr/local/bin/wgcf usr/local/bin/wireproxy
# tailscaled faces the internet; the tailscale CLI and containerboot share its Go and modules.
pull funnel lib/apk/db/installed usr/local/bin/tailscaled
tar -C "$W" -cf - . | gzip -1

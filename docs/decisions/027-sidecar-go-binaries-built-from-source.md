# ADR-027: The Funnel and warp Go binaries are built from source

Status: Accepted (2026-12-19). Amends ADR-017 (Funnel image, build cache) and ADR-026 (what to do
with a `funnel` or `warp` Go finding). ADR-028's audit now does point 4 by itself, except a new
`wgcf` or `wireproxy` release.

## Context

After the deploy of 2026-12-19 had installed every OS fix, the scan still showed 33 fixable
High and Critical findings, all in three prebuilt Go programs: 5 in `tailscaled` (the Mini App
ingress, denial of service) and 28 in `wgcf` and `wireproxy` (two Critical). Go had published the
fixes, but no release of the three carried them: Tailscale's newest image was on Go 1.27.4, and
`wgcf` 2.3.1 and `wireproxy` 1.1.3 were the newest releases. The Owner asked to close everything
that can be closed.

## Decision

1. **Build stage per sidecar.** `docker/tailscale/Dockerfile` and `docker/warp/Dockerfile` compile
   the pinned release on `golang:1.27-alpine`, through a small wrapper module that also raises the
   vulnerable modules. The Go checksum database verifies each download, and the binary still
   records the release's version, so the scan keeps matching it. `deploy.sh` builds with `--pull`,
   so each deploy takes the newest 1.27 patch.
2. **The Funnel keeps the official image** as its base and replaces its three binaries.
3. **Build cache is kept a week, not a day**, and Go's caches are build mounts, so a deploy does
   not compile Tailscale from nothing each time.
4. **Acting on a finding** in `funnel` or `warp` Go:
   - the Go standard library: deploy;
   - a module: raise its version in that Dockerfile's `go get`;
   - a Tailscale security bulletin: raise `TAILSCALE_VERSION`, and the `FROM` tag once that image
     is published;
   - a new `wgcf` or `wireproxy` release: raise its version.

## Consequences

+ A Go fix reaches production with the next deploy, without waiting for three projects.
- The ingress runs our build, not Tailscale's binaries, with a module Tailscale has not tested it
  with. `deploy.sh`'s public URL check and YouTube probe are the proof; to roll back, deploy the
  previous Dockerfile.
- A deploy that has to compile takes minutes longer on the droplet's one vCPU.
- A new Go minor release needs the builder tag raised by hand.
- A raised module can fall behind a later release's own requirement. `go get` then fails the
  build, which is the signal to drop the line.

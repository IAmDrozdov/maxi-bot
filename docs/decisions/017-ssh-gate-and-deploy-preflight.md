# ADR-017: SSH closed by default, a deploy preflight, and a thinner image

Status: Accepted (2026-09-30). Amends ADR-008 (firewall, deploy flow, image). Amended 2026-12-06:
OS fixes in every image, a built Funnel image, a CPU cap on it (below).
Amended 2026-12-19 by ADR-027: the Funnel binaries are compiled, and build cache is kept a week.

## Context

A security and resource review of the droplet on 2026-09-30 found login already key-only with a
single authorised key, but port 22 open to the whole internet (616 failed attempts in 24 hours).
Nothing stopped a secret being committed to this public repository, and `grype` never failed a
deploy. The image was pinned to `python:3.12.8-slim`, which had received no OS patches since
February 2025. The disk was 77% full: 9 GB of build cache that nothing pruned, because every
code-only deploy rewrote a 240 MB layer.

## Decision

1. **The firewall has no inbound rule.** `infrastructure/ssh-gate.sh` adds a `/32` rule for the
   operator's current address through the DigitalOcean API, runs a command, and removes every
   tcp/22 rule again. It reads `DO_API_KEY` from `.env`; the token never leaves the operator's
   machine. `ssh_allowed_cidrs` stays as a static break-glass list, empty by default.
2. **`deploy.sh` runs inside the gate.** It re-executes itself under `ssh-gate.sh run`. Every
   other SSH command in the docs goes through `ssh-gate.sh ssh` or `ssh-gate.sh run`.
3. **Preflight before the gate opens.** `tools/check_secrets.sh` (trufflehog, offline: git history
   plus staged files), a trufflehog scan of exactly the files rsync would ship, and
   `grype dir:. --only-fixed`, which now fails on High (`.grype.yaml`). The same secrets check is
   a pre-commit and pre-push hook. `SKIP_PREFLIGHT=1` skips it.
4. **Floating base image.** `python:3.12-slim`, pulled on every build, so Debian and CPython
   patch releases arrive with the next deploy.
5. **Image and cache.** uv and its download cache are build-time mounts, the user is created
   before the dependencies, and `/app` stays root-owned (the container root is read-only). The
   layers went from about 860 MB to about 380 MB, and a code-only deploy writes about 3 MB instead
   of 245 MB and takes under a minute. `deploy.sh` tags the image that was running as
   `maxi_bot:previous` when the new one differs in its layers (the image id changes on every
   build, so it is not the test), and prunes build cache older than a day.
6. **Host.** sshd refuses agent forwarding and remote forwarding and allows three attempts; the
   journal is capped at 100 MB; multipathd, ModemManager, udisks2 and fwupd are off. The droplet
   was changed by hand, and `cloud-init.yml` carries the same settings for a reprovision.

## Consequences

+ No SSH surface on the internet. Access needs the SSH key and the DigitalOcean token together.
+ A secret or a High vulnerability stops a commit, a push and a deploy.
+ Disk use fell from 18 GB to under 7 GB of 24 GB.
- Every deploy calls the DigitalOcean API and an address-echo service (`checkip.amazonaws.com`,
  then `api.ipify.org`).
- Builds are no longer byte-reproducible: the base tag floats.
- The DigitalOcean web Droplet Console cannot connect while the port is closed. Break-glass:
  `ssh-gate.sh open`, or `terraform apply -var 'ssh_allowed_cidrs=["<ip>/32"]'`, or the firewall
  page in the control panel.
- trufflehog and grype are now required on the operator's machine, and trufflehog on a
  contributor's.
- A `terraform apply` while a gate is open closes it, since the state holds no inbound rule.

## Amendment 2026-12-06: OS fixes in every image, the Funnel image, a CPU cap

A review after the nginx2root advisories (nginx runs nowhere here) found that the floating base
tags of decision 4 do not deliver the distributions' fixes in time. Docker Hub's `python:3.12-slim`
still carried OpenSSL 3.5.9 when Debian shipped 3.5.10. The Funnel sidecar ran the upstream image
`tailscale/tailscale:v1.102.5` unchanged, on Go 1.26.6 with a Critical HTTP/2 bug (GO-2026-6612)
that any internet client reaches before the Mini App checks a signature.

1. **An OS upgrade layer in every image.** The bot image ends with `apt-get upgrade`; the warp
   image and the Funnel image end with `apk upgrade`. Each layer sits under `ARG OS_REFRESH`, which
   `deploy.sh` sets to the UTC date. The first deploy of a day re-runs these layers alone and a
   same-day re-run reuses them; the dependency layers stay cached either way.
2. **The Funnel sidecar is built** from `infrastructure/docker/tailscale/Dockerfile`
   (`maxi_bot_funnel:latest`). Its `FROM` line pins the Tailscale release, now v1.106.4 (Go fixes of
   October 2026, bulletins TS-2026-013 to -017).
3. **`cpus: 0.5` on `funnel`**, the only service that parses HTTP/2 from the internet: a future
   parser bug can take half of the single vCPU, not the bot's share.
4. **`maxi_bot:previous`** still moves only when the layers change, but the first deploy of a new
   day always changes them, so it moves then even with no code change.

The weekly scan of what runs (ADR-026) reports what a deploy or a version bump would fix.

+ Every deploy brings Debian's and Alpine's newest fixes into the images.
- The first deploy of a day takes 30–60 s longer and restarts the containers even with no code
  change.
- Rolling the Funnel back means its old `FROM` tag and a deploy (or `docker tag
  tailscale/tailscale:<old> maxi_bot_funnel:latest` and `up -d funnel` on the droplet).

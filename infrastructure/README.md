# infrastructure

Terraform + Docker deployment of the Telegram bot and its Mini App to a
single DigitalOcean droplet.

## What runs where

- **Droplet** (`s-1vcpu-1gb`, ~$6/mo, Ubuntu 24.04 + 2 GB swap): Docker Compose
  with two containers built from one image, plus optional sidecars —
  - `bot` — `telegram-bot`, long polling (outbound only, no public ingress); also
    runs notes Capture and link enrichment (ADR-015)
  - `miniapp` — `telegram-miniapp`, the Mini App (ADR-016): every API call needs
    Telegram-signed data from the Owner. Published on the droplet's loopback
    (`127.0.0.1:8083`) for the health check only
  - `funnel` (optional) — the Tailscale Funnel sidecar that publishes `miniapp` over HTTPS
    through an outbound tunnel; its image is the pinned `tailscale/tailscale` release with
    its binaries rebuilt on a current Go (ADR-027), plus Alpine's fixes (`docker/tailscale/Dockerfile`)
  - `warp` (optional) — the YouTube egress sidecar (ADR-014)
- **sqlite** lives on the named volume `appdata` (`/data/telegram_bot.sqlite3`,
  `/data/notes.sqlite3`, `/data/diary.sqlite3`);
  it survives rebuilds/redeploys and dies only with `docker volume rm` or
  `terraform destroy`.
- **Firewall**: no inbound rule at all; all egress open. SSH is opened for your current address
  only while `ssh-gate.sh` runs a command (ADR-017). The Mini App needs no inbound rule, because
  Funnel is an outbound tunnel.
- **Containers**: non-root, `cap_drop: ALL`, read-only image with `/tmp` in RAM,
  `pids_limit`, memory caps (bot 700 MB, miniapp 160 MB, funnel 96 MB), half a vCPU for funnel,
  the one service that parses HTTP/2 from the internet — a hostile document
  cannot take the host down, only its own container.
- **Host**: fail2ban (systemd backend), key-only root login with forwarding limited to local,
  unattended-upgrades incl. `noble-updates` (ADR-028) and Docker's repo, auto-reboot 04:30 when a
  kernel lands, journal capped at 100 MB, and multipathd, ModemManager, udisks2 and fwupd switched off.

## Configure (once)

Two values are yours to set:

- `infrastructure/terraform/terraform.tfvars` (gitignored) — copy
  `terraform.tfvars.example` and set `ssh_key_name`: the name of an SSH key already
  uploaded to your DigitalOcean account (`doctl compute ssh-key list`, or the control
  panel). Region, droplet size and name have defaults you can override there too.
- `SSH_KEY` (optional) — path to the matching private key, e.g.
  `export SSH_KEY=~/.ssh/id_ed25519`. Unset means ssh-agent / `~/.ssh/config` decide.
  `deploy.sh` and `ssh-gate.sh` both read it.

## Prerequisites

- `terraform` >= 1.5 (`brew install hashicorp/tap/terraform`)
- `trufflehog` and `grype` (`brew install trufflehog grype`): the deploy preflight
- repo `.env` filled: `OPENAI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `OWNER_TELEGRAM_ID`, `DO_API_KEY`
- budget: the default droplet is ~$6/mo, plus your OpenAI usage

## Reaching the droplet

Port 22 is closed. Every SSH command goes through the gate, which opens the port for your
current public address, runs the command and closes the port again:

```bash
./infrastructure/ssh-gate.sh ssh                      # interactive shell
./infrastructure/ssh-gate.sh ssh 'docker ps'          # one remote command
./infrastructure/ssh-gate.sh run scp root@<ip>:/root/x ./x   # anything else that needs the port
./infrastructure/ssh-gate.sh status                   # "closed", or the rule that is open
```

Locked out (the gate fails, or the address-echo service is down): `ssh-gate.sh open` leaves the
port open for your address until `ssh-gate.sh close`; `terraform apply -var
'ssh_allowed_cidrs=["<your-ip>/32"]'` opens it statically; the firewall page in the DigitalOcean
control panel does the same by hand. `close` removes every port-22 rule, a static one included.

## First-time provision

```bash
export TF_VAR_do_token="$(grep '^DO_API_KEY=' .env | cut -d= -f2)"
terraform -chdir=infrastructure/terraform init
terraform -chdir=infrastructure/terraform apply
# wait ~2-3 min for cloud-init (Docker install), then:
./infrastructure/ssh-gate.sh ssh docker version
```

`deploy.sh` trusts whatever host key answers on first connection
(`StrictHostKeyChecking=accept-new`) before it pipes `bot.env` over that same session —
fine for a single operator, but worth a moment: compare the fingerprint SSH prints on
that first connection against the one in the DigitalOcean console for this droplet.

## Deploy (first time and every update)

```bash
./infrastructure/deploy.sh
```

First the security audit's word (ADR-028): one deploy at a time, none while a compromised package
froze deploys, and a fresh audit when the last one failed or is older than 26 hours. A machine that
never ran the audit skips this. Then a preflight, before the SSH port opens: trufflehog over the git
history, the staged files and exactly the files rsync would ship (all but `rsync-excludes`), then
`grype dir:. --only-fixed`, which fails on High. A finding stops the deploy; `SKIP_PREFLIGHT=1`
skips the audit and the preflight for an emergency redeploy. The rest runs inside the SSH gate.

Rsyncs the repo to `/opt/maxi_bot/src`, uploads **only** `OPENAI_API_KEY`,
`TELEGRAM_BOT_TOKEN`, `OWNER_TELEGRAM_ID`, `LOG_LEVEL`, `YTDLP_PROXY` and the `BOT_*`/`NOTES_*`
operator settings from `.env` as `/opt/maxi_bot/bot.env` (0600). The Mini App container gets its
own `miniapp.env`: `OWNER_TELEGRAM_ID`, `LOG_LEVEL` and `MINIAPP_INIT_SECRET`, a key derived from
the bot token on your machine (so `python3` must be on your PATH); the token itself never reaches
it. The Funnel sidecar gets `funnel.env` with `TS_AUTHKEY` only. It builds the image **on the
droplet** (all deps ship manylinux wheels; 1 GB RAM + swap is enough), and runs
`docker compose up -d --remove-orphans`. With `WARP_ACCEPT_TOS=yes` in `.env` it also starts the
optional `warp` egress sidecar (ADR-014), and with `TS_AUTHKEY` set the `funnel` sidecar (ADR-016).
Each image ends with an OS upgrade layer (`apt-get upgrade` or `apk upgrade`) that re-runs on the
first deploy of a UTC day (`OS_REFRESH`, ADR-017), so Debian's and Alpine's fixes do not wait for
Docker Hub to rebuild the base images. With `warp` on, the deploy ends by connecting to YouTube
through it and restarts `warp` once if that fails: a recreated `warp` once came up with a tunnel
that never completed its handshake (2026-12-06).

A deploy that changes an image tags the one it replaced as `:previous` (`maxi_bot`,
`maxi_bot_funnel`, `maxi_bot_warp`) and writes its name to `/opt/maxi_bot/replaced-images`; a re-run
on the same UTC day with no changes leaves both alone and restarts nothing. The first deploy of a
new day rebuilds the OS upgrade layer, so it moves `:previous` and restarts the containers even with
no code change. Build cache older than a week is dropped. To roll back without rebuilding:

```bash
./infrastructure/deploy.sh --rollback   # the images the last deploy replaced, and this tree's files
```

It does not wait for the audit, only for a running deploy and a freeze. It ships the tree it runs
from, so run it from the commit you go back to. A second rollback in a row
changes nothing: only the last deploy can be undone this way.

Fallback if an on-droplet build ever fails: build locally for amd64 and ship
the image without a registry:

```bash
docker buildx build --platform linux/amd64 -f infrastructure/docker/Dockerfile -t maxi_bot:latest .
docker save maxi_bot:latest | ./infrastructure/ssh-gate.sh ssh docker load
```

## Mini App (Tailscale Funnel)

The Mini App is published by the `funnel` sidecar at `https://maxi-bot.<tailnet>.ts.net`.
One-time setup (yours; it needs a Tailscale account):

1. Create a free Tailscale account. In its console under **DNS**, turn on MagicDNS and
   **HTTPS Certificates**, and note the tailnet name (`tailXXXX.ts.net`).
2. Under **Access controls**, the policy file must grant Funnel. Add
   `{"target": ["autogroup:member"], "attr": ["funnel"]}` to `nodeAttrs` if it is missing.
3. Under **Settings → Keys**, generate an auth key: not ephemeral, pre-approved.
4. In `.env` set `TS_AUTHKEY=tskey-auth-…` and `BOT_MINIAPP_URL=https://maxi-bot.<tailnet>.ts.net`,
   then deploy.
5. After the first deploy, open **Machines → maxi-bot → Disable key expiry**. Otherwise the node
   drops off after about 180 days and the app stops loading.

The node's identity lives in the `tsstate` volume; `terraform destroy` deletes it and a new auth
key is then needed. If a machine named `maxi-bot` already exists in the tailnet, the new node
becomes `maxi-bot-1` and the URL no longer matches: delete the old machine in the console.
Never delete the live `maxi-bot` machine: the sidecar's release (v1.106) exits when its node is
gone, and the auth key is single-use.

The Tailscale release is `TAILSCALE_VERSION` in `docker/tailscale/Dockerfile`, compiled there
(ADR-027). Raise it and deploy when a
[Tailscale security bulletin](https://tailscale.com/security-bulletins) names a fix, and raise the
`FROM` tag once that image is published; the security audit (ADR-028) does the first by itself. The
node keeps its identity across the upgrade.

If your own computer is on the tailnet, Chrome on it cannot show the app inside Telegram Web (the
name resolves to a private tailnet address, which Chrome refuses for a public page's frame). Phones
and Telegram Desktop are unaffected, so nothing needs changing (see `docs/verifying.md` §5 to test).

Check: `curl -fsS $BOT_MINIAPP_URL/healthz` answers, and `/api/usage` without Telegram data is 401.
Run it on the droplet (or any machine outside your tailnet): a tailnet member's MagicDNS answers with
a private address, which would pass even if Funnel were off. `deploy.sh` checks from the droplet.
Without Funnel the app is still on the droplet's loopback, for debugging:

```bash
IP=$(terraform -chdir=infrastructure/terraform output -raw droplet_ipv4)
./infrastructure/ssh-gate.sh run ssh ${SSH_KEY:+-i "$SSH_KEY"} -N -L 8083:127.0.0.1:8083 root@$IP   # http://localhost:8083
```

It only shows "open from Telegram" there: the API accepts nothing but signed initData
(`docs/verifying.md` §2).

## Operations

`droplet.sh` covers the routine checks in one gated call each, with short output and secrets
redacted. `status`, `logs` and `sql` only read (`sql` refuses anything but SELECT); `py` runs any
Python inside the bot container:

```bash
./infrastructure/droplet.sh status [since]          # containers, healthz, errors since (default 60m), jobs running, last log lines, disk, memory
./infrastructure/droplet.sh logs [service] [since]  # e.g. logs miniapp 30m (default: bot, 15m), last 60 lines
./infrastructure/droplet.sh sql notes "SELECT ..."  # read-only query on notes or bot; at most 200 rows
./infrastructure/droplet.sh py probe.py             # run a local Python file inside the bot container
G=./infrastructure/ssh-gate.sh
$G ssh 'docker compose -f /opt/maxi_bot/src/infrastructure/docker/docker-compose.yml logs -f bot'
```

Never copy the databases by hand: they are WAL with two writers, and sqlite run as root on the
host can leave root-owned side files that lock the bot out. Take a Backup instead (below).

## Backups

The Owner's Mac pulls a daily **Backup** into iCloud Drive (ADR-018). Each Backup holds both
databases, verified on arrival, plus the bytes of every notes Item that has a file (a File, a Voice, a BotResult). The copies are taken
by a one-off `docker compose run` container of the bot image, as its `app` user, so they work while
the bot is down. Nothing else for it runs on the droplet.

```bash
SSH_KEY=~/.ssh/<key> uv run python infrastructure/backup.py run --force   # a Backup now, e.g. before a schema change
SSH_KEY=~/.ssh/<key> uv run python infrastructure/backup.py install       # hourly and at login (launchd)
uv run python infrastructure/backup.py uninstall
```

- **Where:** `~/Library/Mobile Documents/com~apple~CloudDocs/Backups/maxi-bot/`, or
  `MAXI_BOT_BACKUP_DIR`. It holds one `YYYY-MM-DD/` folder per day (`notes.sqlite3`,
  `telegram_bot.sqlite3`, `diary.sqlite3` once the droplet has one (ADR-020), `manifest.json`) and one shared `files/` folder with
  `<item id>-<file_id hash>-<name>.<ext>`. The hash is there because a restore hands out old Item ids
  again. The newest 30 days are kept.
- **Manifest:** checksums, integrity result and row counts per database. It also lists which Items
  have bytes, what this run downloaded, and what is missing and why (`too_big` means over the Bot
  API's 20 MB download limit).
- **Runs:** without `--force`, a run does nothing once today's Backup exists. With it, a run waits
  for one in progress and keeps today's earlier Backup as `YYYY-MM-DD-HHMMSS/`. `install` writes the
  LaunchAgent `local.maxi-bot.backup` for this machine, carrying over `SSH_KEY` and
  `MAXI_BOT_BACKUP_DIR` from your shell.
- **Log and alerts:** the log is `~/Library/Logs/maxi-bot-backup.log`. A macOS banner plus the bot's
  message "⚠️ maxi-bot backup …" to the Owner, at most once a day per reason, comes for:
  - a failed run: from the second failure in a row, or at once when the last good Backup is over
    48 hours old (one failure right after a wake, before the network is up, says nothing);
  - a file that could not be fetched.

  After a failure alert, the next good Backup sends "✅ maxi-bot backup works again", and a new
  failure alerts again without waiting out the day.

  A schedule that stopped running cannot alert about itself: glance at the folder now and then.
- **Offline check:** `NOTES_DB_PATH=… TELEGRAM_DB_PATH=… MAXI_BOT_BACKUP_DIR=<scratch> uv run python
  infrastructure/backup.py run --source local` runs the whole pipeline on local databases. It sends
  no bot message: it logs "would send" instead.

**Restore** a chosen day. Files, voice messages and BotResults are not put back: they stay plain files under
`files/`, and the bot keeps serving them through their `file_id` while its token is the same.

```bash
G=./infrastructure/ssh-gate.sh
C="docker compose -f /opt/maxi_bot/src/infrastructure/docker/docker-compose.yml"
D="$HOME/Library/Mobile Documents/com~apple~CloudDocs/Backups/maxi-bot/<YYYY-MM-DD>"
$G ssh "$C stop bot miniapp"                                           # 1. stop both writers
for f in notes.sqlite3 telegram_bot.sqlite3 diary.sqlite3; do          # 2. put the copies in place
  $G ssh "cd \$(docker volume inspect -f '{{.Mountpoint}}' docker_appdata) && cat > $f.restore \
    && mv $f $f.before-restore && { [ ! -e $f-wal ] || mv $f-wal $f.before-restore-wal; } \
    && rm -f $f-shm && mv $f.restore $f && chown 10001:10001 $f" < "$D/$f"
done
$G ssh "$C start bot miniapp"                                          # 3. start them again
$G ssh "curl -fsS http://127.0.0.1:8083/healthz && $C logs --since 2m bot | grep 'polling as @'"  # 4.
```

Then open the Mini App and check the Items. Delete the `*.before-restore*` files on the volume once
you are satisfied. The old `-wal` file moves with them: it belongs to the old database, and replaying
it onto the restored file would corrupt it. `10001` is the container's `app` user.

## Security audit

bb on the Owner's Mac runs `audit.py run` at 00:00 and 12:00 (Warsaw, ADR-028). It compares what runs on
the droplet, the lock files, the code and the infrastructure files with the vulnerability databases,
sorts the news about our components, writes to the bot's chat when the Owner is needed, and prepares the
mechanical fixes.

```bash
export SSH_KEY=~/.ssh/<key>
uv run python infrastructure/audit.py run --dry-run    # throwaway state: no message, no fix, about a minute
uv run python infrastructure/audit.py run              # a real run, as the schedule does it
uv run python infrastructure/audit.py approve <fix-id> # or reject: the same as the buttons in bb
uv run python infrastructure/audit.py unfreeze         # after a compromised package: allow deploys again
```

- **In bb:** the Automations tab, automation «Аудит безопасности». Each run shows what proves it was
  real, what was checked and found, and the fix with its pipeline and the buttons «Выкатить» and
  «Не надо». The plugin `security-watch` draws that view; without it bb shows the same as plain text. The
  projects, their checks and the fix mode are in the plugin's settings.
- **State:** `~/Library/Application Support/security-watch/`. `config.json` holds the projects, their checks and
  `fixMode` (`ask`, `auto`, `off`); `runs/`, `fixes/` and `logs/` hold the records. Databases and the
  last inventory are in `~/Library/Caches/security-watch/`.
- **Needs on the Mac:** `grype`, `trufflehog`, `uv` and the `claude` CLI (it sorts the news).
- **A failed run** exits 1 and closes deploys until a run passes. A run cut off by bb's timeout counts
  too; «Mac уснул посреди проверки» means the Mac slept in the middle, and `logs/audit.log` has each run's start and end. The third failure in a row sends one
  message.
- **The code:** `audit.py` is the command line, `security/engine.py` one run, `policy.py` the
  decisions, `fixer.py` the recipes, gates and deploy, `vulns.py` the matching, `news.py` the news, and
  `audit_inventory.sh` reads the droplet.

## Teardown

```bash
terraform -chdir=infrastructure/terraform destroy   # deletes droplet AND the sqlite volume
```

## Notes / tradeoffs

- Terraform state is **local** (`infrastructure/terraform/terraform.tfstate`,
  gitignored). Single-operator setup; if state is lost, the droplet is still
  visible in the DO console for manual import or deletion.
  `.terraform.lock.hcl` is committed.
- `DO_API_KEY` is read only on your machine, by Terraform (as `TF_VAR_do_token`) and by
  `ssh-gate.sh`; `deploy.sh` never uploads it, so no container sees it. It can be a custom-scope
  token: day to day the gate and `terraform plan` need only `droplet:read`, `firewall:read`,
  `firewall:update` and `ssh_key:read`.
- `cloud-init.yml` runs on first boot only and `main.tf` ignores later `user_data`
  drift, so editing it never forces a droplet replacement (which would drop the
  sqlite volume). Apply host changes by hand, or reprovision deliberately.
- Droplet size is a variable; `s-1vcpu-512mb-10gb` ($4/mo) works but leaves
  little RAM headroom for large PDFs.
- The Mini App port (8083) is fixed in `docker-compose.yml`, `deploy.sh` and `tailscale/serve.json`;
  change all three if it collides with something on your host.

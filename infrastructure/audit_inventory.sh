#!/usr/bin/env bash
# What runs in production, for the security audit (ADR-028): package lists, Go binaries and a few
# facts about the host and every running container, as a tar.gz on stdout. It only reads.
# The audit runs it as root through ssh-gate.sh; $1 is the run's own number, sent back as a fact.
set -euo pipefail
W="$(mktemp -d /tmp/audit.XXXXXX)"
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/host" "$W/facts"
printf '%s\n' "${1:-}" >"$W/facts/nonce"
date +%s >"$W/facts/clock"

# /etc/os-release links to usr/lib/os-release, and grype needs it to know the distro.
tar -C / -cf - etc/os-release usr/lib/os-release var/lib/dpkg/status | tar -xf - -C "$W/host"

# Package lists and Go binaries of one container. A container can be hostile: the reader locks itself
# into the container's root, so no link or file name leads to the host, and then loads no more code.
pull() {
  mkdir -p "$W/$1"
  python3 -I - "$2" >"$W/part.tar" <<'PY' || return 1
import glob, mmap, os, stat, sys, tarfile

FIXED = ["etc/os-release", "usr/lib/os-release", "var/lib/dpkg/status", "var/lib/dpkg/status.d/*",
         "lib/apk/db/installed", "usr/lib/apk/db/installed", "usr/local/lib/libpython3.*.so.1.0"]
FIXED += [f"{root}/lib/python3*/{kind}-packages/*.dist-info/METADATA"
          for root in ("app/.venv", "usr", "usr/local") for kind in ("site", "dist")]
MAX_FILE, MAX_ALL = 150 << 20, 400 << 20

"".encode("utf-8", "surrogateescape").decode("utf-8", "replace")  # loaded before the lock
glob.glob("/nowhere*"), tarfile.TarInfo("x").tobuf(tarfile.GNU_FORMAT)
out = tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.GNU_FORMAT)
os.chroot(f"/proc/{int(sys.argv[1])}/root")
os.chdir("/")
sys.path.clear()
sys.meta_path.clear()

names = [n for pattern in FIXED for n in sorted(glob.glob(pattern))]
for top in ("usr/local/bin", "usr/bin", "app"):
    for folder, inner, files in os.walk(top):
        if folder.count("/") > top.count("/"):
            inner.clear()
        names += [f"{folder}/{n}" for n in files
                  # tailscaled faces the internet; the CLI and containerboot share its modules.
                  if n not in ("tailscale", "containerboot") and not os.path.islink(f"{folder}/{n}")]
total = 0
for name in dict.fromkeys(names):
    try:
        if not stat.S_ISREG(os.stat(name).st_mode):
            continue
        with open(os.open(name, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
            size = os.fstat(file.fileno()).st_size
            if not any(name.endswith(x) for x in ("METADATA", "status", "installed", "os-release")) \
                    and "status.d/" not in name and ".so." not in name:
                if size <= 1 << 20:
                    continue
                with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    if data.find(b"\xff Go buildinf:") < 0:
                        continue
            total += size
            if size > MAX_FILE or total > MAX_ALL:
                sys.exit(f"{ascii(name)}: too big to read")
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = size, 0o644
            out.addfile(entry, file)
    except FileNotFoundError:
        continue
out.close()
PY
  tar -xf "$W/part.tar" -C "$W/$1" || return 1
}

# One folder per image: bot and miniapp run the same one. The list itself goes into the facts.
declare -A seen=()
while read -r id; do
  IFS='|' read -r image pid project service name < <(docker inspect -f \
    '{{.Image}}|{{.State.Pid}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.Name}}' "$id")
  name="${name#/}"
  # Only compose gives these names; a label alone would let a stranger pass for one of ours.
  [ "$project|$name" = "docker|docker-$service-1" ] || service="$name"
  [[ "$service" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "ERROR: odd container name" >&2; exit 1; }
  if [ -z "${seen[$image]:-}" ]; then
    seen[$image]="$service"
    # A stranger may be unreadable or gone already; the audit itself insists on reading ours.
    pull "$service" "$pid" || { echo "WARNING: $service is not readable" >&2; rm -rf "${W:?}/$service"; }
  fi
  printf '%s\t%s\n' "$service" "${seen[$image]}" >>"$W/facts/containers"
done < <(docker ps -q --no-trunc | tac)
rm -f "$W/part.tar"

# Addresses other than loopback that something listens on.
ss -Htuln | awk '{print $1, $5}' | grep -vE ' (127\.|\[::1\]|\[?::ffff:127\.)' | sort -u >"$W/facts/listening" || true
authorized() { cat /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys 2>/dev/null || true; }
authorized | grep -cvE '^\s*(#|$)' >"$W/facts/ssh_keys" || true
authorized | sha256sum | cut -d' ' -f1 >"$W/facts/ssh_keys_hash"
[ -e /var/run/reboot-required ] && date -r /var/run/reboot-required +%s >"$W/facts/reboot_required" || true
date -r /var/lib/apt/periodic/unattended-upgrades-stamp +%s >"$W/facts/host_updates" 2>/dev/null || true
uname -r >"$W/facts/kernel"
docker inspect -f '{{.State.StartedAt}}' docker-bot-1 >"$W/facts/bot_started" 2>/dev/null || true
(cd /opt/maxi_bot/src && find . -type f -print0 | xargs -0 sha256sum) >"$W/facts/files"
docker exec docker-bot-1 python -c "import sqlite3; c = sqlite3.connect('file:/data/telegram_bot.sqlite3?mode=ro', uri=True); print(c.execute(\"SELECT count(*) FROM jobs WHERE status='running'\").fetchone()[0])" \
  </dev/null >"$W/facts/jobs_running" 2>/dev/null || true

tar -C "$W" -cf - . | gzip -1

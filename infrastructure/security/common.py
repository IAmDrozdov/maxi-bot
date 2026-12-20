"""Paths, clock, files and processes shared by the audit."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any
from zoneinfo import ZoneInfo

HOME = Path.home()
REPO = Path(__file__).resolve().parents[2]
STATE = Path(
    os.environ.get("SECURITY_WATCH_STATE") or HOME / "Library/Application Support/security-watch"
)
CACHE = Path(os.environ.get("SECURITY_WATCH_CACHE") or HOME / "Library/Caches/security-watch")
RUNS, FIXES, LOGS, OUTBOX = (STATE / name for name in ("runs", "fixes", "logs", "outbox"))
UTC = ZoneInfo("UTC")
# `audit.py run --dry-run`: throwaway state, nothing is sent, fixed or written to the server.
DRY = bool(os.environ.get("SECURITY_WATCH_DRY"))
# The uptime clock stops while the Mac sleeps, the wall clock does not.
_STARTED = (time.time(), time.clock_gettime(time.CLOCK_UPTIME_RAW))
SLEEP_NOTICED_S = 60


def slept() -> bool:
    """True when the Mac slept since this process started."""
    wall = time.time() - _STARTED[0]
    awake = time.clock_gettime(time.CLOCK_UPTIME_RAW) - _STARTED[1]
    return wall - awake > SLEEP_NOTICED_S


def stop_reason(default: str) -> str:
    return "Mac уснул посреди проверки" if slept() else default


log = logging.getLogger("audit")


class StageError(Exception):
    """One part of the audit cannot finish; `stage` names it and the text is shown to the Owner."""

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


def prepare_process() -> None:
    """The same PATH and folders whoever starts the audit: bb, its plugin, deploy.sh or a terminal."""
    extra = ["/opt/homebrew/bin", "/usr/local/bin", str(HOME / ".local/bin"), "/usr/bin", "/bin"]
    path = [*os.environ.get("PATH", "").split(":"), *extra, "/usr/sbin", "/sbin"]
    os.environ["PATH"] = ":".join(dict.fromkeys(p for p in path if p))
    os.environ.pop("VIRTUAL_ENV", None)  # another project's venv makes uv warn on every call
    for folder in (STATE, RUNS, FIXES, LOGS, OUTBOX, CACHE):
        folder.mkdir(parents=True, exist_ok=True)
    STATE.chmod(0o700)


# --- Clock ---------------------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(UTC)


def iso(t: datetime | None = None) -> str:
    return (t or now()).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp() -> str:
    return now().strftime("%Y%m%dT%H%M%SZ")


def parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def age(text: str | None) -> timedelta:
    t = parse(text)
    return now() - t if t else timedelta.max


# --- Files ---------------------------------------------------------------------------------


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, path)


@contextlib.contextmanager
def lock(name: str) -> Iterator[IO[str] | None]:
    """Hold `<name>.lock` while the block runs; yields None when another process holds it."""
    with (STATE / f"{name}.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield handle


# --- Processes -----------------------------------------------------------------------------

SECRETS = [
    (re.compile(r"[0-9]{8,10}:[A-Za-z0-9_-]{30,}"), "<telegram>"),
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "<openai>"),
    (re.compile(r"tskey-[A-Za-z0-9-]+"), "<tailscale>"),
    (re.compile(r"dop_v1_[0-9a-f]+"), "<digitalocean>"),
    (re.compile(r"\b[0-9]{1,3}(?:\.[0-9]{1,3}){3}/32\b"), "<address>"),
    (re.compile(r"(open for|root@)\s*[0-9.]+"), r"\1 <address>"),
]


def redact(text: str) -> str:
    for pattern, name in SECRETS:
        text = pattern.sub(name, text)
    return text


def run(
    cmd: list[str],
    *,
    timeout: float,
    stdin: bytes = b"",
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    log_to: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run to the end in its own process group; a timeout stops the whole group."""
    out: Any = log_to.open("ab") if log_to else subprocess.PIPE
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=subprocess.STDOUT if log_to else subprocess.PIPE,
            cwd=cwd or CACHE,
            env={**os.environ, **(env or {})},
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)  # ssh exits and the gate's trap closes port 22
            try:
                proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
            raise TimeoutError(f"{Path(cmd[0]).name}: no answer in {int(timeout)} s") from None
        except BaseException:  # the run's own time limit or bb's stop: leave no ssh behind
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            raise
    finally:
        if log_to:
            out.close()
            log_to.write_text(redact(log_to.read_text(errors="replace")))
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout or b"", stderr or b"")


def clip(text: str, limit: int) -> str:
    """One line, cut between words."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(".,;: ") + "…"


def last_line(raw: bytes) -> str:
    lines = [x.strip() for x in raw.decode(errors="replace").splitlines() if x.strip()]
    return redact(lines[-1])[:300] if lines else "no output"


def git(*args: str, repo: Path, timeout: float = 60) -> str:
    done = run(["git", "-C", str(repo), *args], timeout=timeout)
    if done.returncode != 0:
        raise StageError("git", f"git {args[0]}: {last_line(done.stderr)}")
    return done.stdout.decode(errors="replace").strip()


def ssh(
    script: str, *args: str, timeout: float, stdin: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    """One gated SSH call (ADR-017); with `stdin` the script goes as an argument instead."""
    gate = str(REPO / "infrastructure" / "ssh-gate.sh")
    env = {"SSH_KEY": os.path.expanduser(str(config().get("sshKey") or ""))}
    if os.environ.get("SSH_KEY"):
        env = {}
    if stdin:
        return run([gate, "ssh", script], timeout=timeout, stdin=stdin, env=env)
    command = " ".join(["bash -s", *args])
    return run([gate, "ssh", command], timeout=timeout, stdin=script.encode(), env=env)


# --- Configuration -------------------------------------------------------------------------

ALL_CHECKS = ("server", "packages", "code", "infra")


def config() -> dict[str, Any]:
    """config.json; the first call writes the default: this repo, every check, fixes wait for a yes."""
    path = STATE / "config.json"
    found = read_json(path, None)
    if isinstance(found, dict) and isinstance(found.get("targets"), list):
        return found
    if path.exists():
        raise StageError("config", "настройки не читаются: исправь config.json или удали его")
    main = main_repo()
    fresh: dict[str, Any] = {
        "version": 1,
        "fixMode": "ask",
        "targets": [
            {
                "id": main.name,
                "name": main.name,
                "path": str(main),
                "checks": list(ALL_CHECKS),
                "enabled": True,
            }
        ],
    }
    if os.environ.get("SSH_KEY"):
        fresh["sshKey"] = os.environ["SSH_KEY"]
    write_json(path, fresh)
    return fresh


def main_repo() -> Path:
    """The main checkout, also when this code runs from one of its worktrees."""
    done = run(
        ["git", "-C", str(REPO), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        timeout=20,
        cwd=REPO,
    )
    common = Path(done.stdout.decode().strip() or REPO / ".git")
    return common.parent if common.name == ".git" else REPO

"""The twice-daily security audit of production and of the repositories in its list (ADR-028).

bb's automation runs `run` at 00:00 and 12:00; the bb plugin security-watch uses the JSON commands."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import FrameType
from typing import Any

RUN_LIMIT_S = 13 * 60  # bb kills a script after 15 minutes; this leaves time to write the record

if "--dry-run" in sys.argv:  # before the import: the folders are read once
    os.environ["SECURITY_WATCH_DRY"] = "1"
    os.environ["SECURITY_WATCH_STATE"] = tempfile.mkdtemp(prefix="security-watch-")

from security import common, engine, fixer, policy  # noqa: E402
from security.common import StageError, age, iso  # noqa: E402
from security.record import Fix  # noqa: E402


@contextlib.contextmanager
def limited(seconds: int) -> Iterator[None]:
    """Turn a hang or bb's SIGTERM into an ordinary failure with a record and a message."""

    def late(_signal: int, _frame: FrameType | None) -> None:
        raise StageError(
            "run", common.stop_reason(f"проверка не уложилась в {seconds // 60} минут")
        )

    def stopped(_signal: int, _frame: FrameType | None) -> None:
        raise SystemExit(1)

    signal.signal(signal.SIGALRM, late)
    signal.signal(signal.SIGTERM, stopped)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)


def answer(data: dict[str, Any]) -> int:
    print(json.dumps(data, ensure_ascii=False))
    return 1 if "error" in data else 0


def run(trigger: str) -> int:
    with common.lock("audit") as mine:
        if not mine:
            print("Проверка уже идёт, эта не нужна.")
            return 0
        keep_awake()
        began = time.monotonic()
        logging.info("run starts (%s)", trigger)
        with limited(RUN_LIMIT_S):
            code = engine.audit(trigger)
        logging.info("run ends: exit %s after %.0f s", code, time.monotonic() - began)
    sys.stdout.flush()
    # A download thread that still hangs must not keep bb waiting for an answer it already has.
    os._exit(code)


def keep_awake() -> None:
    """bb may start the run in a short dark wake; the Mac must not fall asleep in the middle of it."""
    if caffeinate := shutil.which("caffeinate"):
        subprocess.Popen([caffeinate, "-i", "-s", "-w", str(os.getpid())])


def approve(fix_id: str, yes: bool) -> int:
    with common.lock("approve") as mine:
        if not mine:
            return answer({"error": "Ответ уже принят"})
        return _approve(Fix.load(fix_id), yes)


def _approve(fix: Fix, yes: bool) -> int:
    if fix.data["status"] != "awaiting-approval":
        return answer({"error": "Это исправление уже не ждёт ответа"})
    if yes and policy.load_state().get("frozen"):
        return answer({"error": "Деплой закрыт: в проде был заражённый пакет"})
    fix.data["approval"].update(decision="approved" if yes else "rejected", at=iso())
    note = "ты сказал «да»" if yes else "ты сказал «нет»"
    fix.step("approval").update(status="ok" if yes else "skipped", note=note, finishedAt=iso())
    if yes:
        fix.data["pid"] = None
        fix.finish("running")
        fixer.detach("deploy", fix.id)
    else:
        fix.finish("rejected")
    return answer({"ok": True})


def prepare(ids: list[str]) -> int:
    for fix_id in ids:
        if fixer.prepare(fix_id):
            fixer.deploy(fix_id)
    return 0


def deploy(fix_id: str) -> int:
    fixer.deploy(fix_id)
    return 0


def before_deploy(command: list[str]) -> int:
    """deploy.sh runs itself through this: one deploy at a time, and never over a failed audit."""
    with common.lock("deploy") as mine:
        if not mine:
            print("ERROR: another deploy is running", file=sys.stderr)
            return 1
        state = policy.load_state()
        if _frozen(state):
            return 1
        last = (state.get("lastGood") or {}).get("at")
        if "--rollback" in command:
            pass  # a sick server fails the audit, and going back is the cure
        elif not (common.STATE / "config.json").exists():
            print("==> no security audit is set up on this machine (ADR-028), deploying without it")
        elif state["failures"].get("streak") or age(last) > engine.OVERDUE:
            print("==> the last security audit failed or is old, running it first")
            with common.lock("audit") as free, limited(RUN_LIMIT_S):
                code = engine.audit("deploy") if free else 1
            if code != 0:
                print(
                    "ERROR: the security audit did not pass, so the deploy stays closed",
                    file=sys.stderr,
                )
                return 1
            if _frozen(policy.load_state()):  # this very audit may have stopped production
                return 1
        # exec keeps the lock (its file stays open) and gives Ctrl-C to deploy.sh itself, whose
        # exit closes the SSH port.
        os.set_inheritable(mine.fileno(), True)
        sys.stdout.flush()
        os.execvpe(command[0], command, {**os.environ, "DEPLOY_LOCK_HELD": "1"})


def _frozen(state: dict[str, Any]) -> bool:
    frozen = state.get("frozen")
    if frozen:
        what = f"{frozen['component']} {frozen['version']}"
        print(f"ERROR: deploys are closed: {what} in production was compromised.", file=sys.stderr)
        print("       After the keys are changed: audit.py unfreeze", file=sys.stderr)
    return bool(frozen)


def unfreeze() -> int:
    with common.lock("audit") as mine:
        if not mine:
            return answer({"error": "Идёт проверка, попробуй через пару минут"})
        state = policy.load_state()
        state.pop("frozen", None)
        policy.save_state(state)
    return answer({"ok": True})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="audit now; exit 1 when something could not be checked")
    run_p.add_argument("--trigger", choices=("schedule", "manual"), default="schedule")
    run_p.add_argument("--dry-run", action="store_true", help="throwaway state: no message, no fix")
    sub.add_parser("describe", help="which folders can have the server check and fixes")
    sub.add_parser("unfreeze", help="allow deploys again after a compromised package")
    for name, text in (
        ("approve", "deploy a prepared fix"),
        ("reject", "drop it"),
        ("deploy", "internal"),
    ):
        sub.add_parser(name, help=text).add_argument("fix")
    sub.add_parser("prepare", help="internal").add_argument("fixes", nargs="+")
    sub.add_parser("before-deploy", help="used by deploy.sh").add_argument(
        "cmd", nargs=argparse.REMAINDER
    )
    args = parser.parse_args()
    common.prepare_process()
    os.chdir(common.REPO)
    # bb shows the first line of stderr under a failed run, so the log has a file of its own.
    seen = sys.stderr.isatty() or common.DRY
    own_file = RotatingFileHandler(common.LOGS / "audit.log", maxBytes=1_000_000, backupCount=2)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler() if seen else own_file],
    )
    try:
        match args.command:
            case "run":
                return run(args.trigger)
            case "approve" | "reject":
                return approve(args.fix, args.command == "approve")
            case "prepare":
                return prepare(args.fixes)
            case "deploy":
                return deploy(args.fix)
            case "unfreeze":
                return unfreeze()
            case "before-deploy":
                return before_deploy([x for x in args.cmd if x != "--"])
            case _:
                main_path = str(Path(common.main_repo()).resolve())
                return answer({"serverCapable": [main_path], "fixable": [main_path]})
    except StageError as e:
        return answer({"error": str(e)})


if __name__ == "__main__":
    sys.exit(main())

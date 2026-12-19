"""Records of runs and fixes: JSON files the bb plugin security-watch reads while they change."""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .common import (
    FIXES,
    LOGS,
    RUNS,
    StageError,
    age,
    iso,
    last_line,
    log,
    read_json,
    redact,
    stamp,
    write_json,
)
from .feeds import Source

KEEP_RUNS = 400
CHECK_TITLES = {"server": "Сервер", "packages": "Пакеты", "code": "Код", "infra": "Инфра-файлы"}
_writing = threading.Lock()


def explain(e: BaseException) -> str:
    """A short reason for the Owner; an unexpected error also goes to the log in full."""
    if isinstance(e, StageError | TimeoutError):
        return redact(str(e))
    log.error("unexpected", exc_info=e)
    return redact(f"{type(e).__name__}: {last_line(str(e).encode())}")


class Run:
    def __init__(self, trigger: str, slot: str, targets: list[dict[str, Any]]) -> None:
        self.id = stamp()
        self.path = RUNS / f"{self.id}.json"
        self.failed: StageError | None = None
        self.data: dict[str, Any] = {
            "version": 1,
            "id": self.id,
            "trigger": trigger,
            "slot": slot,
            "startedAt": iso(),
            "finishedAt": None,
            "status": "running",
            "verdict": None,
            "headline": "Идёт проверка",
            "error": None,
            "pid": os.getpid(),
            "targets": [
                {
                    "id": t["id"],
                    "name": t["name"],
                    "path": t["path"],
                    "status": "pending",
                    "checks": [
                        {
                            "id": c,
                            "title": CHECK_TITLES[c],
                            "status": "pending",
                            "durationMs": None,
                            "scope": "",
                            "findings": 0,
                            "details": [],
                        }
                        for c in t["checks"]
                    ],
                }
                for t in targets
            ],
            "sources": [],
            "news": {"seen": 0, "aboutUs": 0, "kept": 0, "items": []},
            "findings": [],
            "fixIds": [],
            "messages": [],
            "stdout": "",
        }
        self.save()

    def save(self) -> None:
        with _writing:
            write_json(self.path, self.data)

    def fail(self, e: BaseException, stage: str) -> None:
        """Keep the first failure; the run goes on with what else it can check."""
        name = e.stage if isinstance(e, StageError) else stage
        if self.failed is None:
            self.failed = StageError(name, explain(e))
            self.data["error"] = {"stage": name, "message": str(self.failed)}

    def source(self, source: Source) -> None:
        self.data["sources"].append(source.record())

    @contextlib.contextmanager
    def check(self, target: str, name: str) -> Iterator[dict[str, Any]]:
        """Time one check; its failure is recorded and does not stop the others."""
        row = next(
            c
            for t in self.data["targets"]
            if t["id"] == target
            for c in t["checks"]
            if c["id"] == name
        )
        row["status"] = "running"
        self.save()
        started = time.monotonic()
        try:
            yield row
            row["status"] = "ok"
        except Exception as e:
            row["status"] = "failed"
            row["details"] = [explain(e)]
            self.fail(e, name)
        finally:
            row["durationMs"] = int((time.monotonic() - started) * 1000)
            for t in self.data["targets"]:
                states = {c["status"] for c in t["checks"]}
                order = ("running", "pending", "failed")
                t["status"] = next((s for s in order if s in states), "ok")
            self.save()

    def finish(self, verdict: str, headline: str) -> None:
        self.data["status"] = "failed" if self.failed else "ok"
        self.data["verdict"] = verdict
        self.data["headline"] = headline if not self.failed else f"Проверка упала: {self.failed}"
        self.data["finishedAt"] = iso()
        self.save()


def close_dead_runs() -> None:
    """A killed run leaves `running` behind; only the holder of the audit lock calls this."""
    for path in sorted(RUNS.glob("*.json"))[-20:]:
        data = read_json(path, {})
        if data.get("status") == "running":
            data["status"] = "failed"
            data["finishedAt"] = iso()
            data["error"] = {"stage": "run", "message": "Прогон прервали, до конца он не дошёл"}
            data["headline"] = "Прогон прервали"
            write_json(path, data)
    for path in sorted(RUNS.glob("*.json"))[:-KEEP_RUNS]:
        path.unlink(missing_ok=True)


def runs(since_days: float) -> list[dict[str, Any]]:
    found = (read_json(p, {}) for p in sorted(RUNS.glob("*.json")))
    return [r for r in found if r and age(r["startedAt"]).total_seconds() < since_days * 86400]


# --- Fixes -----------------------------------------------------------------------------------

STEPS = (
    ("prepare", "fix", "Обновление версии"),
    ("verify", "fix", "Дыра закрыта"),
    ("checks", "cicd", "Проверки"),
    ("approval", "cicd", "Твоё «да»"),
    ("deploy", "cicd", "Сборка и выкладка"),
    ("health", "cicd", "Бот жив"),
    ("rescan", "cicd", "Повторный скан"),
    ("commit", "cicd", "Коммит"),
    ("push", "cicd", "Пуш"),
)
ACTIVE = ("preparing", "awaiting-approval", "running")


class Fix:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.id: str = data["id"]

    @classmethod
    def load(cls, fix_id: str) -> Fix:
        data = read_json(FIXES / f"{Path(fix_id).name}.json", None)
        if not data:
            raise StageError("fix", f"нет такого исправления: {fix_id}")
        return cls(data)

    @classmethod
    def create(cls, **fields: Any) -> Fix:
        fix = cls(
            {
                "version": 1,
                "id": f"fix-{stamp()}",
                "createdAt": iso(),
                "finishedAt": None,
                "status": "preparing",
                "diff": "",
                "gates": [],
                "steps": [
                    {
                        "id": name,
                        "group": group,
                        "title": title,
                        "status": "pending",
                        "startedAt": None,
                        "finishedAt": None,
                        "note": "",
                        "log": None,
                    }
                    for name, group, title in STEPS
                ],
                "commit": None,
                **fields,
            }
        )
        fix.save()
        return fix

    def save(self) -> None:
        write_json(FIXES / f"{self.id}.json", self.data)

    def step(self, name: str) -> dict[str, Any]:
        return next(s for s in self.data["steps"] if s["id"] == name)

    def log_path(self, name: str) -> Path:
        path = LOGS / f"{self.id}-{name}.log"
        self.step(name)["log"] = path.name
        return path

    def skip(self, name: str, note: str) -> None:
        self.step(name).update(status="skipped", note=note, finishedAt=iso())
        self.save()

    @contextlib.contextmanager
    def doing(self, name: str) -> Iterator[dict[str, Any]]:
        row = self.step(name)
        row.update(status="running", startedAt=iso(), finishedAt=None, note="")
        self.save()
        try:
            yield row
            row["status"] = "ok"
        except BaseException as e:
            row["status"] = "failed"
            row["note"] = explain(e) if isinstance(e, Exception) else "прервано"
            raise
        finally:
            row["finishedAt"] = iso()
            self.save()

    def finish(self, status: str) -> None:
        self.data["status"] = status
        if status not in ACTIVE:
            self.data["finishedAt"] = iso()
            self.data["pid"] = None
        self.save()


def fixes() -> list[dict[str, Any]]:
    return [f for p in sorted(FIXES.glob("fix-*.json")) if (f := read_json(p, None))]

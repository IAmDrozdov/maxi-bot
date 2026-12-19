"""What to do about each finding: silence, the weekly summary, a message, a fix, or stop the bot."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .common import STATE, age, iso, now, parse, read_json, write_json
from .versions import same_major
from .vulns import EPSS_DANGER, SEVERITIES, Finding

LOCAL = ZoneInfo("Europe/Warsaw")
HOST_PATIENCE = timedelta(days=3)  # unattended-upgrades runs daily on the host
SEVERITY_RU = {
    "critical": "критическая",
    "high": "высокая",
    "medium": "средняя",
    "low": "низкая",
    "unknown": "не оценена",
}
WHOLE_PROJECT = "весь проект"
DISTROS = ("Debian", "Ubuntu", "Alpine", "deb", "apk")


# --- Memory between runs ---------------------------------------------------------------------


def load_state() -> dict[str, Any]:
    state = read_json(STATE / "state.json", {})
    for name in ("findings", "news", "failures"):
        state.setdefault(name, {})
    return state


def save_state(state: dict[str, Any]) -> None:
    week = now() - timedelta(days=14)
    state["news"] = {k: t for k, t in state["news"].items() if (parse(t) or week) > week}
    write_json(STATE / "state.json", state)


def slot(state: dict[str, Any]) -> str:
    """`midnight` takes every dangerous finding: the first good run of a local day is that one."""
    last = parse(state.get("lastMidnight"))
    start = datetime.now(LOCAL).replace(hour=0, minute=0, second=0, microsecond=0)
    return "noon" if last and last >= start else "midnight"


# --- Decisions -------------------------------------------------------------------------------


def is_os(f: Finding) -> bool:
    return f.ecosystem.split(":")[0] in DISTROS


def recipe(f: Finding) -> str | None:
    """Which of the five fixes applies: image, go-module, python, tailscale; None means by hand."""
    if not f.fixed or f.by_hand or f.where == ["сервер"]:
        return None
    if is_os(f) or f.ecosystem == "binary":
        return "image"
    if f.ecosystem == "Go" and f.component == "stdlib":
        # The builder image follows one Go line; a fix only in the next line is a Dockerfile change.
        return "image" if f.fixed.split(".")[:2] == f.installed.split(".")[:2] else None
    if f.ecosystem == "Go":
        return "tailscale" if f.component == "tailscale.com" else "go-module"
    return "python" if f.ecosystem == "PyPI" else None


def dangerous(f: Finding) -> bool:
    return (
        f.severity in ("high", "critical")
        or f.exploited
        or (f.epss or 0) >= EPSS_DANGER
        or (f.severity == "unknown" and f.internet_facing)
    )


def urgent(f: Finding) -> bool:
    return f.exploited or (f.epss or 0) >= EPSS_DANGER or f.internet_facing


def decide(f: Finding, *, when: str, fixable: bool, mode: str, first_seen: str) -> None:
    """Set `decision` and `reason`; the order of the questions is the one the Owner approved."""
    if f.compromised:
        # A verdict on the whole project counts, but at least one witness must name this version.
        exact = [x for x in f.compromised if not x.endswith(WHOLE_PROJECT)]
        if f.check == "server" and len(f.compromised) >= 2 and exact:
            f.decision = "stop"
            f.reason = "Заражённый релиз в проде, подтвердили: " + ", ".join(f.compromised)
        else:
            f.decision = "message"
            f.reason = "Релиз назвали заражённым: " + ", ".join(f.compromised)
        return
    if f.ecosystem in ("file", "live"):
        told = (
            f.ecosystem == "live" or f.component == "secret" or f.severity in ("high", "critical")
        )
        f.decision = "message" if told else "weekly"
        f.reason = "Появилось после прошлой проверки."
        return
    how = recipe(f) if fixable else None
    if not dangerous(f):
        if f.where == ["сервер"]:
            f.decision, f.reason = "silent", "Не опасна, сервер обновляет систему сам."
        elif not f.fixed:
            f.decision, f.reason = "silent", "Не опасна, исправления ещё нет."
        elif how == "image":
            f.decision, f.reason = "silent", "Не опасна, уедет с ближайшим деплоем."
        else:
            f.decision, f.reason = "weekly", "Не опасна, попадёт в недельный итог."
        return
    if f.where == ["сервер"] and f.fixed:
        waited = age(first_seen) > HOST_PATIENCE
        f.decision = "message" if waited else "silent"
        f.reason = (
            "Сервер не обновился сам за трое суток."
            if waited
            else "Сервер поставит исправление сам в течение суток."
        )
        return
    if not f.fixed:
        f.decision, f.reason = "message", "Исправленной версии ещё нет."
        return
    if how is None:
        f.decision = "message"
        f.reason = (
            "Исправление есть, но сам я такое не чиню." if fixable else "Здесь я только сообщаю."
        )
        return
    if how == "python" and not same_major("PyPI", f.installed, f.fixed):
        f.decision, f.reason = "message", f"Исправление только в новой мажорной версии {f.fixed}."
        return
    if mode == "off":
        f.decision, f.reason = "message", "Исправление есть, починка выключена в настройках."
        return
    if when == "noon" and not urgent(f):
        f.decision, f.reason = "silent", "Опасна, но не срочная: возьму ночным прогоном."
        return
    f.decision = "fix"
    f.reason = (
        "Опасна, исправление есть." if not f.exploited else "Дыру уже используют, исправление есть."
    )


def remember(
    findings: list[Finding], state: dict[str, Any], *, checked: set[str], first: bool
) -> None:
    """Match findings with the previous runs: new, known from the start, or gone."""
    book, at = state["findings"], iso()
    for f in findings:
        old = book.get(f.key)
        f.is_new = old is None or old.get("state") == "fixed"
        f.first_seen = at if f.is_new else old["firstSeenAt"]
        f.state = "open" if old is None or f.is_new else old.get("state", "open")
        if first and f.ecosystem == "file":
            f.state = "known"
        book[f.key] = {**(old or {}), "firstSeenAt": f.first_seen, "state": f.state, "seenAt": at}
        book[f.key] |= {"target": f.target, "check": f.check, "component": f.component}
        if f.is_new:
            book[f.key].pop("told", None)
    present = {f.key for f in findings}
    for key, old in book.items():
        # Only a check that ran to its end can say that a finding is gone.
        # Git history is read once, so a secret found in it never counts as gone.
        ran = f"{old['target']}|{old['check']}" in checked and old["component"] != "secret"
        if key not in present and ran:
            old["state"] = "fixed"
    limit = now() - timedelta(days=120)
    for key in [
        k
        for k, v in book.items()
        if v["state"] == "fixed" and (parse(v["seenAt"]) or limit) <= limit
    ]:
        del book[key]


def untold(f: Finding, state: dict[str, Any]) -> bool:
    """One message per finding; another when a fix appears or attacks begin."""
    told = state["findings"][f.key].get("told")
    if told is None:
        return True
    return (bool(f.fixed) and not told.get("fixed")) or (f.exploited and not told.get("exploited"))


def mark_told(findings: list[Finding], state: dict[str, Any]) -> None:
    for f in findings:
        state["findings"][f.key]["told"] = {"at": iso(), "fixed": f.fixed, "exploited": f.exploited}


def grouped(findings: list[Finding]) -> list[list[Finding]]:
    """Findings of one installed package together, the worst package first."""
    groups: dict[tuple[str, str, str], list[Finding]] = {}
    for f in findings:
        groups.setdefault((f.target, f.component, f.installed), []).append(f)
    return sorted(groups.values(), key=lambda g: (-max(map(rank, g)), g[0].component))


def rank(f: Finding) -> int:
    return (
        SEVERITIES.index(f.severity)
        + 10 * f.exploited
        + 5 * f.internet_facing
        + 50 * bool(f.compromised)
    )

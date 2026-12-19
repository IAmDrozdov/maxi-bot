"""Fixes a dangerous finding by raising one version and redeploying, behind ten gates (ADR-028).

Every step is plain code: no model and no text from the news takes part in it."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from owner_bot import read_env

from . import feeds, inventory, policy, texts, vulns
from .common import (
    CACHE,
    DRY,
    HOME,
    LOGS,
    REPO,
    StageError,
    age,
    config,
    git,
    iso,
    last_line,
    lock,
    log,
    main_repo,
    parse,
    redact,
    run,
    ssh,
    write_json,
)
from .inventory import Component
from .record import ACTIVE, Fix, explain, fixes
from .vulns import Finding

DOCKER = "infrastructure/docker"
EXCLUDES = "infrastructure/rsync-excludes"
MARK = "/var/lib/docker/volumes/docker_appdata/_data/security_audit.json"
SERVICES = {"bot": ["bot", "miniapp"], "funnel": ["funnel"], "warp": ["warp"]}
DEPLOY_TIMEOUT_S = 50 * 60
WATCH_S = 600  # quiet minutes after a deploy before the fix counts as good
JOB_WAIT_S = 30 * 60
AGE_SIGNED, AGE_UNSIGNED = timedelta(hours=24), timedelta(hours=72)
GATES = {
    1: "Исправление названо базой уязвимостей",
    2: "Меняется одна версия",
    3: "Первая цифра версии та же",
    4: "Релиз отлежался, издатель тот же",
    5: "Релиз не отозван и не заражён",
    6: "Проверки и повторный скан чистые",
    7: "На сервере ровно то, что в main",
    8: "Нет идущей задачи и другого деплоя",
    9: "Mac на зарядке",
    10: "Не больше одного деплоя в сутки",
}


class Blocked(StageError):
    """A gate says no; the Owner is told which one."""

    def __init__(self, gate: int, message: str) -> None:
        super().__init__("gate", message)
        self.gate = gate


# --- Planning ----------------------------------------------------------------------------------


def plan(
    findings: list[Finding],
    run_id: str,
    mode: str,
    server_diff: list[str] | None,
    checked: set[str],
) -> list[str]:
    """One fix per component for the findings decided as `fix`; returns the ids of the new ones."""
    groups: dict[str, list[Finding]] = {}
    for f in findings:
        if f.decision == "fix":
            how = policy.recipe(f)
            groups.setdefault(how if how == "image" else f"{how}|{f.component}", []).append(f)
    history = fixes()
    current = {f["key"]: f for f in history if f["status"] in ACTIVE}
    # A refusal and a rollback hold for that version, until attacks on the hole begin.
    closed = {
        (f["key"], f["to"], f["exploited"]): f["status"]
        for f in history
        if f["status"] in ("rejected", "rolled-back")
    }
    started: list[str] = []
    for key, group in sorted(groups.items(), key=lambda x: -max(map(policy.rank, x[1]))):
        target = _target_version(group)
        active = current.get(key)
        if active and active["status"] == "awaiting-approval" and active["to"] != target:
            Fix(active).finish("expired")
            active = None
        if active:
            fix_id = active["id"]
        elif before := closed.get((key, target, any(f.exploited for f in group))):
            for f in group:
                f.decision = "weekly"
                f.reason = (
                    "Ты отказался от этого исправления."
                    if before == "rejected"
                    else "Это исправление уже не встало, жду следующей версии."
                )
            continue
        else:
            fix_id = Fix.create(**_fields(key, group, target, run_id, mode, server_diff)).id
            started.append(fix_id)
            time.sleep(1.1)  # ids are timestamps
        for f in group:
            f.fix_id = fix_id
    _expire(findings, checked)
    return started


def _expire(findings: list[Finding], checked: set[str]) -> None:
    """A fix that still waits while its findings are gone has nothing left to fix; only a check that
    ran to its end can say that they are gone."""
    open_ = {f.key for f in findings}
    for data in fixes():
        looked = {f"{data['target']}|server", f"{data['target']}|packages"} <= checked
        gone = looked and not open_ & set(data["findingKeys"])
        if data["status"] == "awaiting-approval" and gone:
            Fix(data).finish("expired")
        if data["status"] in ("preparing", "running") and not _alive(
            data.get("pid"), data["approval"]["at"] or data["createdAt"]
        ):
            fix = Fix(data)
            for step in data["steps"]:
                if step["status"] == "running":
                    step.update(status="failed", note="процесс прервали", finishedAt=iso())
            fix.finish("failed")


def _alive(pid: int | None, created: str) -> bool:
    if not pid:
        return age(created) < timedelta(minutes=5)  # its process is only starting
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return age(created) < timedelta(days=8)


def _target_version(group: list[Finding]) -> str:
    """The smallest version that closes every finding of the group."""
    ecosystem = group[0].ecosystem
    if policy.recipe(group[0]) == "image":
        return ", ".join(sorted({f"{f.component} {f.fixed}" for f in group}))
    best = group[0].fixed or ""
    for f in group[1:]:
        if f.fixed and vulns.older(Component(ecosystem, f.component, best, ""), f.fixed):
            best = f.fixed
    return best


def _fields(
    key: str,
    group: list[Finding],
    target: str,
    run_id: str,
    mode: str,
    server_diff: list[str] | None,
) -> dict[str, Any]:
    f = max(group, key=policy.rank)
    how = key.split("|")[0]
    if how == "image":
        names = sorted({x.component for x in group})
        title = (
            f"Системные пакеты: {', '.join(names[:4])}"
            if names != ["stdlib"]
            else f"Go {f.installed} → {f.fixed}"
        )
        changes = [
            {"component": x.component, "from": x.installed, "to": x.fixed, "file": "образ"}
            for x in {y.component: y for y in group}.values()
        ]
    else:
        title = f"{f.component} {f.installed} → {target}"
        changes = [{"component": f.component, "from": f.installed, "to": target, "file": ""}]
    return {
        "key": key,
        "recipe": how,
        "component": f.component,
        "ecosystem": f.ecosystem,
        "installed": f.installed,
        "to": target,
        "binaries": sorted({b for x in group for b in x.binaries}),
        "ids": sorted({i for x in group for i in x.ids}),
        "exploited": any(x.exploited for x in group),
        "urgent": any(policy.urgent(x) for x in group),
        "target": f.target,
        "runId": run_id,
        "mode": mode,
        "title": title,
        "why": texts.holes(group),
        "findingKeys": sorted(x.key for x in group),
        "changes": changes,
        "serverDiff": len(server_diff) if server_diff is not None else None,
        "approval": {"required": mode != "auto", "decision": None, "at": None},
    }


# --- The separate clean copy ---------------------------------------------------------------------


def workspace(fix: Fix) -> tuple[Path, str]:
    """A fresh clone of `main`: nobody's unfinished work can ride along (gate 7)."""
    main = main_repo()
    work = CACHE / "work" / fix.id
    shutil.rmtree(work, ignore_errors=True)
    work.parent.mkdir(parents=True, exist_ok=True)
    for old in work.parent.iterdir():
        if old.is_dir() and time.time() - old.stat().st_mtime > 7 * 86400:
            shutil.rmtree(old, ignore_errors=True)
    done = run(
        ["git", "clone", "-q", "--branch", "main", "--single-branch", str(main), str(work)],
        timeout=300,
    )
    if done.returncode != 0:
        raise StageError("prepare", f"чистая копия не сделана: {last_line(done.stderr)}")
    for name in ("user.name", "user.email"):
        git("config", name, git("config", name, repo=main), repo=work)
    terraform = "infrastructure/terraform"
    (work / terraform / ".terraform").mkdir()
    (work / ".local").mkdir()
    (main / ".local/ssh-gate").mkdir(parents=True, exist_ok=True)
    # The gate's holder list is shared, so that one deploy does not close the port under another.
    for name in (
        ".local/ssh-gate",
        f"{terraform}/terraform.tfstate",
        f"{terraform}/.terraform/providers",
    ):
        (work / name).symlink_to(main / name)
    return work, git("rev-parse", "HEAD", repo=work)


def tree(root: Path) -> dict[str, str]:
    """Digests of exactly the files deploy.sh would ship from `root`."""
    with tempfile.TemporaryDirectory(prefix="security-watch-tree-") as folder:
        staged = Path(folder)
        cmd = ["rsync", "-a", f"--exclude-from={REPO / EXCLUDES}", f"{root}/", f"{staged}/"]
        done = run(cmd, timeout=120)
        if done.returncode != 0:
            raise StageError("server", f"список файлов main не собран: {last_line(done.stderr)}")
        return {
            str(p.relative_to(staged)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in staged.rglob("*")
            if p.is_file() and not p.is_symlink()
        }


def differs_from(root: Path, server: dict[str, str]) -> list[str]:
    """What deploy.sh would change; files it excludes are leftovers that it never touches."""
    patterns = (REPO / EXCLUDES).read_text().split()
    ours = tree(root)
    theirs = {n: d for n, d in server.items() if n in ours or not _excluded(n, patterns)}
    return sorted(n for n in ours.keys() | theirs.keys() if ours.get(n) != theirs.get(n))


def _excluded(name: str, patterns: list[str]) -> bool:
    parts = name.split("/")
    return any(
        name == p or name.startswith(f"{p}/") if "/" in p else any(fnmatch(x, p) for x in parts)
        for p in patterns
    )


# --- Recipes --------------------------------------------------------------------------------------


def apply(fix: Fix, work: Path) -> None:
    """Make the one change; afterwards the diff itself is checked (gate 2)."""
    how, name, new = fix.data["recipe"], fix.data["component"], fix.data["to"]
    if how == "python":
        log_path = fix.log_path("prepare")
        cmd = ["uv", "lock", "--upgrade-package", f"{name}=={new}"]
        if run(cmd, timeout=300, cwd=work, log_to=log_path).returncode != 0:
            raise Blocked(2, f"uv не смог поднять {name} до {new}, не трогая другие пакеты")
        before = _lock_versions(git("show", "HEAD:uv.lock", repo=work))
        after = _lock_versions((work / "uv.lock").read_text())
        moved = {n for n in before.keys() | after.keys() if before.get(n) != after.get(n)}
        if moved != {name}:
            others = ", ".join(sorted(moved - {name})[:4])
            raise Blocked(
                2,
                f"вместе с {name} меняются {others}" if others else f"{name} не сдвинулся с места",
            )
    elif how == "tailscale":
        _edit(
            work, "tailscale", r"(?m)^(ARG TAILSCALE_VERSION=)\S+", rf"\g<1>{new.removeprefix('v')}"
        )
    elif how == "go-module":
        version = new if new.startswith("v") else f"v{new}"
        for folder in sorted(
            {"tailscale" if b.startswith("tailscale") else "warp" for b in fix.data["binaries"]}
        ):
            text = (work / DOCKER / folder / "Dockerfile").read_text()
            pinned = rf"(\s){re.escape(name)}@v\S+"
            if re.search(pinned, text):
                _edit(work, folder, pinned, rf"\g<1>{name}@{version}")
            else:
                _edit(work, folder, r"(?s)(go get .*?)( &&)", rf"\g<1> {name}@{version}\g<2>")
    changed = [x for x in git("diff", "--name-only", repo=work).splitlines() if x]
    allowed = {"python": {"uv.lock"}, "image": set()}.get(
        how, {f"{DOCKER}/tailscale/Dockerfile", f"{DOCKER}/warp/Dockerfile"}
    )
    if set(changed) - allowed or (how != "image" and not changed):
        raise Blocked(2, f"изменились не те файлы: {', '.join(changed) or 'ни одного'}")
    fix.data["diff"] = git("diff", repo=work)[:40_000]
    for change in fix.data["changes"]:
        change["file"] = ", ".join(changed) or "образ пересобирается без правок"


def _lock_versions(text: str) -> dict[str, str]:
    return {c.name: c.version for c in inventory.uv_lock(text, "")}


def _edit(work: Path, folder: str, pattern: str, new: str) -> None:
    path = work / DOCKER / folder / "Dockerfile"
    old_text = path.read_text()
    text, count = re.subn(pattern, new, old_text, count=1)
    if count != 1:
        raise Blocked(2, f"не нашёл место правки в {folder}/Dockerfile")
    lines = [x for x in difflib.ndiff(old_text.splitlines(), text.splitlines()) if x[:2] == "+ "]
    if len(lines) != 1:
        raise Blocked(2, f"в {folder}/Dockerfile меняется строк: {len(lines)}")
    path.write_text(text)


def verify(fix: Fix, work: Path) -> str:
    """The new version no longer matches any of the findings; returns what exactly was checked."""
    how, name, new = fix.data["recipe"], fix.data["component"], fix.data["to"]
    ids = set(fix.data["ids"])
    if how == "image":
        images_have_fix(fix)
        return "исправление уже лежит у дистрибутива, дыру проверит повторный скан"
    if how == "python":
        components = inventory.lock_files(work)
        known = {c.name for c in components}
        hits = vulns.osv(components) + [
            h for h in vulns.grype(work, "", need_distro=False) if h.component.name in known
        ]
    else:
        hits = vulns.osv([Component("Go", name, new if new.startswith("v") else f"v{new}", "new")])
    left = {x for h in hits if h.component.name == name for x in h.ids}
    if still := sorted(left & ids):
        raise StageError("verify", f"{still[0]} остаётся и в {new}")
    bad = [h for h in hits if h.component.name == name and h.severity in ("high", "critical")]
    if bad:
        raise StageError("verify", f"в {new} есть другая опасная дыра: {sorted(bad[0].ids)[0]}")
    return f"в {name} {new} этих дыр нет"


UPGRADABLE = r"""
for image in maxi_bot maxi_bot_funnel maxi_bot_warp; do
  docker run --rm --user 0 --memory 300m --entrypoint sh "$image:latest" -c '
    if command -v apk >/dev/null; then apk update -q && apk upgrade --simulate
    else apt-get update -qq && apt-get -s upgrade; fi' 2>/dev/null
done
"""


def images_have_fix(fix: Fix) -> None:
    """Ask the distributions what a rebuild would install today; nothing on the server changes."""
    wanted = {c["component"]: c["to"] for c in fix.data["changes"]}
    for name, tag in (("stdlib", "golang/tags/{}-alpine"), ("python", "python/tags/{}-slim")):
        if version := wanted.pop(name, None):
            url = f"https://hub.docker.com/v2/repositories/library/{tag.format(version)}"
            feeds.fetch(url, f"docker-{name}-{version}.json")
    if not wanted:
        return
    done = ssh(UPGRADABLE, timeout=400)
    text = done.stdout.decode(errors="replace")
    coming = dict(re.findall(r"^Inst (\S+) (?:\[\S+\] )?\((\S+)", text, re.M))
    coming |= dict(re.findall(r"Upgrading (\S+) \(\S+ -> (\S+)\)", text))
    installed = inventory.pull_server(set(), "server-fix").components
    for name, version in wanted.items():
        packages = [c for c in installed if c.name == name and c.part in SERVICES]
        ready = [
            c for c in packages if c.package in coming and _reaches(c, coming[c.package], version)
        ]
        if not ready:
            raise StageError("verify", f"{name} {version} ещё не дошёл до зеркал дистрибутива")


def _reaches(c: Component, coming: str, wanted: str) -> bool:
    return not vulns.older(Component(c.ecosystem, c.name, coming, ""), wanted)


def release_gates(fix: Fix) -> dict[int, str]:
    """Gates 3, 4 and 5: what the registry says about the release itself."""
    how, name, old, new = (fix.data[k] for k in ("recipe", "component", "installed", "to"))
    if how == "image":
        return {
            3: "версии ведёт дистрибутив",
            4: "подписано дистрибутивом",
            5: "официальные образы и пакеты",
        }
    ecosystem = "PyPI" if how == "python" else "Go"
    if not policy.same_major(ecosystem, old, new):
        raise Blocked(3, f"{new} это новая мажорная версия")
    if how == "python":
        project = feeds.pypi_project(name)
        files = [f for f in project["files"] if _file_version(f["filename"], name) == new]
        if not files or (project.get("project-status") or {}).get("status", "active") != "active":
            raise Blocked(5, f"PyPI не отдаёт {name} {new}")
        if any(f.get("yanked") for f in files):
            raise Blocked(5, f"релиз {new} отозван")
        published = min(t for f in files if (t := parse(f["upload-time"])))
        publisher, before = (
            _publisher(files),
            _publisher([f for f in project["files"] if _file_version(f["filename"], name) == old]),
        )
        if before and publisher != before:
            raise Blocked(
                4, f"релиз подписал другой издатель: {publisher or 'никто'}, раньше был {before}"
            )
    else:
        version = new if new.startswith("v") else f"v{new}"
        escaped = re.sub(r"[A-Z]", lambda m: "!" + m[0].lower(), name)
        info = feeds.fetch(
            f"https://proxy.golang.org/{escaped}/@v/{version}.info", "go-release.json"
        )
        published = parse(json.loads(info.read_text())["Time"]) or datetime.max
        publisher = None
    if [h for h in vulns.osv([Component(ecosystem, name, new, "new")]) if h.malware]:
        raise Blocked(5, f"релиз {new} назван заражённым")
    need = AGE_SIGNED if publisher else AGE_UNSIGNED
    old_enough = age(iso(published))
    hours = int(old_enough.total_seconds() // 3600)
    if old_enough < need and not fix.data["exploited"]:
        raise Blocked(4, f"релизу {hours} ч, жду {int(need.total_seconds() // 3600)}")
    signed = f"издатель {publisher}" if publisher else "без подписи"
    waited = (
        "ждать нельзя, дыру уже используют" if old_enough < need else f"релизу {hours // 24} дн."
    )
    return {3: f"{old} → {new}", 4: f"{waited}, {signed}", 5: "чисто"}


def _file_version(filename: str, name: str) -> str | None:
    """The version inside a wheel's or a source archive's file name."""
    stem = re.sub(r"\.(tar\.gz|zip|tar\.bz2)$", "", filename)
    if stem != filename:
        return stem.rpartition("-")[2]
    parts = filename.split("-")
    return parts[1] if filename.endswith(".whl") and inventory.pypi_name(parts[0]) == name else None


def _publisher(files: list[dict[str, Any]]) -> str | None:
    """Who signed the release: PyPI's attestation names the repository that built it."""
    for f in files:
        url = f.get("provenance")
        if not url:
            continue
        name = f"provenance-{hashlib.sha256(url.encode()).hexdigest()[:12]}.json"
        accept = "application/vnd.pypi.integrity.v1+json"
        data = json.loads(feeds.fetch(url, name, accept=accept).read_text())
        for bundle in data.get("attestation_bundles", []):
            p = bundle.get("publisher") or {}
            if p.get("kind"):
                return f"{p['kind']} {p.get('repository') or p.get('email') or ''}".strip()
    return None


# --- Preparing ---------------------------------------------------------------------------------------


def set_gate(fix: Fix, number: int, status: str, note: str = "") -> None:
    rows = {g["id"]: g for g in fix.data["gates"]}
    rows[number] = {"id": number, "title": GATES[number], "status": status, "note": note}
    for other, title in GATES.items():
        rows.setdefault(other, {"id": other, "title": title, "status": "pending", "note": ""})
    fix.data["gates"] = [rows[n] for n in sorted(rows)]
    fix.save()


def build(fix: Fix) -> tuple[Path, str]:
    """From a clean copy to green checks; the same path before the yes and, if main moved, after."""
    set_gate(fix, 1, "ok", ", ".join(fix.data["ids"][:3]))
    with fix.doing("prepare") as step:
        for number, note in release_gates(fix).items():
            set_gate(fix, number, "ok", note)
        work, base = workspace(fix)
        apply(fix, work)
        set_gate(fix, 2, "ok", fix.data["changes"][0]["file"])
        step["note"] = fix.data["title"]
    with fix.doing("verify") as step:
        step["note"] = verify(fix, work)
    with fix.doing("checks") as step:
        step["note"] = repo_checks(fix, work)
    set_gate(fix, 6, "ok", "линтеры, типы, слои, секреты, скан")
    fix.data["base"] = base
    fix.save()
    return work, base


# The raised package runs here for the first time: no network and no SSH keys for it.
CAGE = f"""(version 1)(allow default)(deny network*)
(deny file-read* (subpath "{HOME}/.ssh") (subpath "{HOME}/Library/Keychains"))"""


def repo_checks(fix: Fix, work: Path) -> str:
    path = fix.log_path("checks")
    steps = [
        ["uv", "sync", "-q", "--frozen", "--all-packages"],
        ["uv", "run", "--frozen", "pre-commit", "run", "--all-files"],
        ["uv", "run", "--frozen", "ty", "check"],
        [
            "sandbox-exec",
            "-p",
            CAGE,
            str(work / ".venv/bin/python"),
            "-c",
            "import telegram_bot.__main__, telegram_bot.miniapp.__main__",
        ],
    ]
    names = ("установка пакетов", "линтеры, слои и секреты", "типы", "запуск модулей")
    for name, cmd in zip(names, steps, strict=True):
        if run(cmd, timeout=900, cwd=work, log_to=path, env=_quiet_env(fix)).returncode != 0:
            raise StageError("checks", f"не прошло: {name}")
    return "линтеры, типы, слои, секреты и запуск модулей"


def _quiet_env(fix: Fix) -> dict[str, str]:
    """Enough for an import of the bot: no real key is needed or given, and the raised package
    installs from a wheel only, because building one from source runs its code."""
    keys = {"OPENAI_API_KEY": "none", "TELEGRAM_BOT_TOKEN": "1:none", "OWNER_TELEGRAM_ID": "1"}
    if fix.data["recipe"] == "python":
        keys["UV_NO_BUILD_PACKAGE"] = fix.data["component"]
    return keys


def prepare(fix_id: str) -> bool:
    """Returns True when the fix may go on to the deploy without the Owner."""
    fix = Fix.load(fix_id)
    fix.data["pid"] = os.getpid()
    try:
        if fix.data["serverDiff"]:
            raise Blocked(7, f"на сервере не то, что в main: отличий {fix.data['serverDiff']}")
        build(fix)
        if config().get("fixMode") != "auto":  # it may have changed since the run
            fix.data["approval"]["required"] = True
        if not fix.data["approval"]["required"]:
            reason = key_is_too_broad()
            fix.data["approval"]["required"] = bool(reason)
            fix.step("approval")["note"] = reason
    except (Exception, SystemExit) as e:
        _give_up(fix, e)
        return False
    if fix.data["approval"]["required"]:
        fix.step("approval").update(status="waiting", startedAt=iso())
        fix.finish("awaiting-approval")
        texts.send(ready_message(fix))
        return False
    fix.skip("approval", "полный автомат")
    return True


def _give_up(fix: Fix, e: BaseException) -> None:
    """Nothing was deployed: say why once per reason, the next night tries again."""
    reason = explain(e)
    gate = e.gate if isinstance(e, Blocked) else 0
    for step in fix.data["steps"]:
        if step["status"] == "running":
            step.update(status="failed", note=reason, finishedAt=iso())
    if not any(step["status"] == "failed" for step in fix.data["steps"]):
        fix.step("deploy").update(status="failed", note=reason, finishedAt=iso())
    if gate:
        set_gate(fix, gate, "blocked", reason)
    fix.data["stoppedBy"] = gate
    fix.finish("blocked" if gate else "failed")
    same = [
        f
        for f in fixes()
        if f["id"] != fix.id
        and all(f.get(k) == fix.data[k] for k in ("key", "to", "status", "stoppedBy"))
        and age(f["createdAt"]) < timedelta(days=14)
    ]
    if not same:
        texts.send(blocked_message(fix, reason, gate))


def key_is_too_broad() -> str:
    """The full automat needs a DigitalOcean key that can only open the firewall."""
    token = read_env("DO_API_KEY").get("DO_API_KEY", "")
    config_line = f'header = "Authorization: Bearer {token}"\n'.encode()
    cmd = ["curl", "-sS", "-m", "20", "-o", "/dev/null", "-w", "%{http_code}", "-K", "-"]
    done = run(
        [*cmd, "https://api.digitalocean.com/v2/account/keys"], timeout=40, stdin=config_line
    )
    if done.stdout.decode().strip() == "403":
        return ""
    return "ключ DigitalOcean с полными правами, поэтому без твоего «да» не выкладываю"


# --- Deploying -----------------------------------------------------------------------------------------


def deploy(fix_id: str) -> None:
    """From the yes to the push, under the deploy lock to the very end, a rollback included."""
    fix = Fix.load(fix_id)
    fix.data["pid"] = os.getpid()
    fix.finish("running")
    deadline = time.monotonic() + JOB_WAIT_S
    while True:
        with lock("deploy") as mine:
            if mine:
                try:
                    _deploy(fix)
                finally:
                    _mark(None)
                return
        if time.monotonic() > deadline:
            _give_up(fix, Blocked(8, "полчаса идёт другой деплой"))
            return
        time.sleep(30)


def _deploy(fix: Fix) -> None:
    """A failure after the new containers start rolls them back."""
    up = False
    try:
        work = _ready(fix)
        last_gates(fix, work)
        if fix.data["exploited"]:
            texts.send(started_message(fix))
        _mark(fix)
        with fix.doing("deploy") as step:
            try:
                step["note"] = ship(fix, work)
            finally:
                sent = fix.step("deploy")["log"]
                up = "==> syncing" in (LOGS / sent).read_text(errors="replace")
        with fix.doing("health") as step:
            step["note"] = watch(fix)
        with fix.doing("rescan") as step:
            step["note"] = rescan(fix, work)
        up = False
        commit(fix, work)
        push(fix, work)
        fix.finish("done")
        texts.send(done_message(fix))
    except (Exception, SystemExit) as e:
        reason = explain(e)
        rescanned = isinstance(e, StageError) and e.stage == "rescan"
        if up and rescanned and fix.data["recipe"] == "image":
            # Fresh images are no worse than the old ones: the fix has not reached the mirrors yet.
            _give_up(fix, e)
        elif up:
            reason = roll_back(fix, reason)
            texts.send(failed_message(fix, reason))
        elif fix.step("rescan")["status"] == "ok":
            fix.finish("done")  # production is fixed, only the commit needs a hand
            texts.send(done_message(fix, reason))
        else:
            _give_up(fix, e)


def _ready(fix: Fix) -> Path:
    """The prepared copy, with everything that may have changed since the checks read again."""
    if frozen := policy.load_state().get("frozen"):
        raise StageError("deploy", f"деплой закрыт, в проде был заражён {frozen['component']}")
    if fix.data["approval"]["decision"] != "approved" and config().get("fixMode") != "auto":
        raise StageError("approval", "полный автомат уже выключен, а твоего «да» не было")
    main, work = main_repo(), CACHE / "work" / fix.id
    if work.exists() and git("rev-parse", "refs/heads/main", repo=main) == fix.data.get("base"):
        for number, note in release_gates(fix).items():
            set_gate(fix, number, "ok", note)
        verify(fix, work)
    else:
        work, _ = build(fix)
    env = work / ".env"  # only now: the checks above ran the new package without it
    if not env.exists():
        env.symlink_to(main / ".env")
    return work


def last_gates(fix: Fix, work: Path) -> None:
    """Gates 7 to 10, read again right before the deploy."""
    asked = fix.data["approval"]["decision"] == "approved"
    power = run(["pmset", "-g", "batt"], timeout=20).stdout.decode()
    if "AC Power" not in power:
        raise Blocked(9, "Mac не на зарядке")
    set_gate(fix, 9, "ok")
    today = datetime.now(policy.LOCAL).date()
    for other in fixes():
        at = texts.local(other.get("finishedAt"))
        if (
            other["id"] != fix.id
            and other["status"] in ("done", "rolled-back")
            and at
            and at.date() == today
        ):
            if not (asked or fix.data["urgent"]):
                raise Blocked(10, "сегодня деплой уже был")
            set_gate(fix, 10, "ok", "ты сам сказал «да»" if asked else "срочное исправление")
            break
    else:
        set_gate(fix, 10, "ok")
    own = inventory.workspace_names(work)
    deadline = time.monotonic() + JOB_WAIT_S
    while True:
        server = inventory.pull_server(own, "server-fix")
        if server.facts.get("jobs_running") == "0":
            break
        if time.monotonic() > deadline:
            raise Blocked(8, "в боте полчаса идёт задача")
        time.sleep(120)
    set_gate(fix, 8, "ok")
    clean = CACHE / "work" / f"{fix.id}-main"
    shutil.rmtree(clean, ignore_errors=True)
    git("worktree", "prune", repo=work)
    git("worktree", "add", "-q", "--detach", str(clean), fix.data["base"], repo=work)
    try:
        if diff := differs_from(clean, server.files):
            raise Blocked(7, f"на сервере не то, что в main, например {diff[0]}")
    finally:
        git("worktree", "remove", "--force", str(clean), repo=work)
    set_gate(fix, 7, "ok")


def _ssh_env() -> dict[str, str]:
    key = os.environ.get("SSH_KEY") or str(config().get("sshKey") or "")
    return {"SSH_KEY": os.path.expanduser(key), "AUDIT_DEPLOY": "1"}


def ship(fix: Fix, work: Path) -> str:
    path = fix.log_path("deploy")
    done = run(
        [str(work / "infrastructure/deploy.sh")],
        timeout=DEPLOY_TIMEOUT_S,
        cwd=work,
        env=_ssh_env(),
        log_to=path,
    )
    text = path.read_text(errors="replace")
    if done.returncode != 0:
        raise StageError("deploy", f"deploy.sh: {_log_reason(text)}")
    for warning in re.findall(r"(?m)^WARNING: (.+)$", text):
        if "YouTube" not in warning or "warp" in json.dumps(fix.data["changes"]):
            raise StageError("health", warning)
    return "образы собраны, контейнеры перезапущены"


def _log_reason(text: str) -> str:
    lines = re.findall(r"(?m)^(?:ERROR|FAILED|error)\b.*$", text) or text.strip().splitlines()
    return redact(lines[-1])[:200] if lines else "без объяснения"


HEALTH = r"""
set -u
C="docker compose -f /opt/maxi_bot/src/infrastructure/docker/docker-compose.yml"
curl -fsS -m 10 http://127.0.0.1:8083/healthz >/dev/null || { echo "Mini App не отвечает"; exit 1; }
for id in $(docker ps -aq --filter label=com.docker.compose.project=docker); do
  IFS='|' read -r name state restarts started < <(docker inspect -f '{{.Name}}|{{.State.Status}}|{{.RestartCount}}|{{.State.StartedAt}}' "$id")
  [ "$state" = running ] || { echo "${name#/}: $state"; exit 1; }
  [ "$restarts" = 0 ] || [ $(($(date +%s) - $(date -d "$started" +%s))) -gt 900 ] || { echo "${name#/} перезапускается"; exit 1; }
done
errors=$($C logs --since 10m bot miniapp 2>&1 | grep -cE 'Traceback|CRITICAL|notes disabled')
[ "$errors" = 0 ] || { echo "ошибок в журнале: $errors"; exit 1; }
"""


def watch(fix: Fix) -> str:
    """Ten quiet minutes: containers up without restarts, no tracebacks, the public page answers."""
    time.sleep(WATCH_S)
    done = ssh(HEALTH, timeout=180)
    if done.returncode != 0:
        raise StageError(
            "health", last_line(done.stdout) if done.stdout.strip() else last_line(done.stderr)
        )
    if url := read_env("BOT_MINIAPP_URL").get("BOT_MINIAPP_URL"):
        page = run(
            ["curl", "-fsS", "-m", "30", "--retry", "3", f"{url.rstrip('/')}/healthz"], timeout=150
        )
        if page.returncode != 0:
            raise StageError("health", "Mini App не открывается из интернета")
    return "10 минут без ошибок и перезапусков, Mini App открывается"


def rescan(fix: Fix, work: Path) -> str:
    """The live server again: the findings must be gone from what really runs."""
    own = inventory.workspace_names(work)
    server = inventory.pull_server(own, "server-fix")
    parts = {p: server.root / p for p in server.parts if p != "host"}
    hits = [h for found in vulns.scan_parts(parts, live=True).values() for h in found]
    hits += vulns.osv([c for c in server.components if c.part != "host"])
    names = {c["component"] for c in fix.data["changes"]}
    ids = set(fix.data["ids"])
    hits = [h for h in hits if h.component.ecosystem != "PyPI" or h.component.name not in own]
    left = vulns.merge(hits, fix.data["target"], live=True, kev=set(), epss={})
    still = [f for f in left if f.component in names and ids & set(f.ids) and f.fixed]
    if still:
        raise StageError(
            "rescan",
            f"{still[0].ids[0]} всё ещё на сервере: {still[0].component} {still[0].installed}",
        )
    return "этих дыр на сервере больше нет"


def roll_back(fix: Fix, reason: str) -> str:
    """Put back the images that were running and the files of main they were built from."""
    log.error("rolling back %s: %s", fix.id, reason)
    path = LOGS / f"{fix.id}-rollback.log"
    work = CACHE / "work" / fix.id
    done = 1
    try:
        git("checkout", "-q", "--force", fix.data["base"], repo=work)
        command = [str(work / "infrastructure/deploy.sh"), "--rollback"]
        done = run(command, timeout=900, cwd=work, env=_ssh_env(), log_to=path).returncode
    except Exception as e:
        log.error("rollback failed: %s", explain(e))
    for name in ("commit", "push"):
        fix.skip(name, "в main ничего не попало")
    fix.finish("rolled-back" if done == 0 else "failed")
    settings = config()
    if settings.get("fixMode") == "auto":
        settings["fixMode"] = "ask"
        write_json(policy.STATE / "config.json", settings)
    return reason if done == 0 else f"{reason}. Откат тоже не прошёл, нужен ты"


# --- Commit and push -------------------------------------------------------------------------------------


def commit(fix: Fix, work: Path) -> None:
    """Only a fix that already works in production reaches main, and only as a fast-forward."""
    if not git("status", "--porcelain", "--untracked-files=no", repo=work):
        fix.skip("commit", "файлы не менялись")
        return
    with fix.doing("commit") as step:
        names = ", ".join(x for x in fix.data["ids"] if x.startswith(("CVE-", "GO-", "GHSA-")))
        subject = f"{fix.data['component']} {fix.data['installed']} → {fix.data['to']}: a security fix the audit deployed (ADR-028)"
        git("commit", "-q", "-am", f"{subject}\n\nCloses {names}.", repo=work)
        made, main = git("rev-parse", "HEAD", repo=work), main_repo()
        fix.data["commit"] = {"hash": made[:7], "pushed": False, "note": ""}
        tip = git("rev-parse", "refs/heads/main", repo=main)
        try:
            if tip != fix.data["base"]:
                _replay(fix, work, made, tip)
            git("fetch", "-q", str(work), "HEAD", repo=main)
            new = git("rev-parse", "HEAD", repo=work)
            if git("branch", "--show-current", repo=main) == "main":
                git("merge", "-q", "--ff-only", new, repo=main)
            else:
                git("update-ref", "refs/heads/main", new, tip, repo=main)
        except StageError as e:
            branch = f"security/{fix.id}"
            git("checkout", "-q", "--force", "--detach", made, repo=work)
            git("fetch", "-q", str(work), f"+HEAD:refs/heads/{branch}", repo=main)
            fix.data["commit"]["note"] = f"Не в main, а в ветке {branch}"
            raise StageError(
                "commit",
                f"в main правят те же файлы, коммит {made[:7]} ждёт в ветке {branch}. "
                "Влей её до следующего деплоя, иначе дыра вернётся",
            ) from e
        fix.data["commit"]["hash"] = step["note"] = new[:7]


def _replay(fix: Fix, work: Path, made: str, tip: str) -> None:
    """Somebody committed to main during the deploy: put the one changed line on top of that."""
    git("fetch", "-q", str(main_repo()), "refs/heads/main", repo=work)
    git("checkout", "-q", "--detach", tip, repo=work)
    git("cherry-pick", made, repo=work)
    check = ["uv", "lock", "--check"]
    if fix.data["recipe"] == "python" and run(check, timeout=300, cwd=work).returncode != 0:
        raise StageError("commit", "uv.lock после переноса не сходится")


def push(fix: Fix, work: Path) -> None:
    """Push only when this commit is all that GitHub lacks: others' work is not mine to publish."""
    made = fix.data["commit"]
    if not made:
        fix.skip("push", "нечего пушить")
        return
    url = str(config().get("pushUrl") or "")
    if not url:
        made["note"] = "Адрес для пуша не задан"
        fix.skip("push", made["note"])
        return
    with fix.doing("push") as step:
        remote = git("ls-remote", url, "refs/heads/main", repo=work, timeout=60).split("\t")[0]
        mine_only = remote == git("rev-parse", "HEAD~1", repo=work)
        if not mine_only:
            made["note"] = f"В main есть и другие незапушенные коммиты{_unpushed(work, remote)}"
    if not mine_only:
        fix.skip("push", "не пушу: " + made["note"][0].lower() + made["note"][1:])
        return
    with fix.doing("push") as step:
        if run(["tools/check_secrets.sh"], timeout=300, cwd=work).returncode != 0:
            raise StageError("push", "проверка секретов не прошла, коммит в main остался без пуша")
        git("push", "-q", url, "HEAD:refs/heads/main", repo=work, timeout=180)
        made["pushed"] = True
        step["note"] = "запушен"


def _unpushed(work: Path, remote: str) -> str:
    try:
        return f": {int(git('rev-list', '--count', f'{remote}..HEAD~1', repo=work))}"
    except (StageError, ValueError):
        return ""


# --- A compromised package -----------------------------------------------------------------------------------


def stop_production(findings: list[Finding], state: dict[str, Any], record: dict[str, Any]) -> None:
    """Stop the containers that run the package; the volumes with the data are not touched."""
    labels = {vulns.label(part): part for part in SERVICES}
    parts = {labels[w] for f in findings for w in f.where if w in labels}
    services = sorted(s for p in parts for s in SERVICES[p])
    f = findings[0]
    names = " ".join(f"docker-{s}-1" for s in services)
    try:
        stopped = not DRY and ssh(f"docker stop -t 20 {names}", timeout=180).returncode == 0
    except TimeoutError:
        stopped = False
    state["frozen"] = {"at": iso(), "component": f.component, "version": f.installed}
    policy.save_state(state)  # now: whatever breaks later, deploys must stay closed
    texts.send(stop_message(f, services, stopped), record)


# --- Watchdog's view -------------------------------------------------------------------------------------------


def write_mark(last_good: str | None, fix: Fix | None) -> None:
    """One small file in the bot's data volume: the Mac may sleep, the server does not."""
    if DRY:
        return
    mark = {
        "lastGood": last_good,
        "lastGoodText": texts.day_and_time(last_good),
        "fix": {"title": fix.data["title"], "startedAt": fix.step("deploy")["startedAt"] or iso()}
        if fix
        else None,
    }
    script = f"umask 022; cat > {MARK}.tmp && mv {MARK}.tmp {MARK}"
    done = ssh(script, timeout=120, stdin=json.dumps(mark, ensure_ascii=False).encode())
    if done.returncode != 0:
        raise StageError("mark", "сервер не принял отметку")


def _mark(fix: Fix | None) -> None:
    """A deploy is going on; losing the mark costs only a late alarm."""
    last = (policy.load_state().get("lastGood") or {}).get("at")
    try:
        write_mark(last, fix)
    except (StageError, TimeoutError) as e:
        log.error("mark: %s", e)


# --- Messages ------------------------------------------------------------------------------------------------------


def ready_message(fix: Fix) -> str:
    d = fix.data
    lines = [
        f"🛡 Исправление готово: {d['title']}",
        d["why"],
        f"Проверки зелёные. Изменилось: {d['changes'][0]['file']}.",
    ]
    lines += ["", f"Выкатить? Ответь здесь: {texts.link() or 'вкладка Automations в bb'}"]
    return "\n".join(lines)


def started_message(fix: Fix) -> str:
    return f"🚨 Дыру в {fix.data['component']} уже используют\nЧиню сейчас. Сборка займёт до 20 минут, бот работает."


def done_message(fix: Fix, trouble: str = "") -> str:
    d = fix.data
    made = d.get("commit")
    lines = [
        f"🛡 Обновил: {d['title']}",
        d["why"],
        "Бот отвечает, Mini App открывается, повторный скан чист.",
    ]
    if trouble:
        lines.append(f"Нужен ты, git: {trouble}.")
    elif made:
        where = "в main и на GitHub" if made["pushed"] else "в main, не запушен"
        note = f" {made['note']}." if made["note"] else ""
        lines.append(f"Коммит {made['hash']} {where}.{note}")
    return "\n".join([*lines, *texts.more()])


def failed_message(fix: Fix, reason: str) -> str:
    back = fix.data["status"] == "rolled-back"
    lines = [
        f"{'⚠️' if back else '🚨'} Исправление не встало: {fix.data['title']}",
        texts.sentence(reason),
    ]
    lines.append("Вернул прежнюю версию, бот работает." if back else "Проверь бота сейчас.")
    return "\n".join([*lines, *texts.more()])


def blocked_message(fix: Fix, reason: str, gate: int) -> str:
    head = f"🛡 {'Сам не чиню' if gate else 'Починить не вышло'}: {fix.data['title']}"
    cause = f"Мешает условие «{GATES[gate]}»: {reason}." if gate else f"Причина: {reason}."
    lines = [head, fix.data["why"], cause, "Ночью попробую снова."]
    return "\n".join([*lines, *texts.more()])


def stop_message(f: Finding, services: list[str], stopped: bool) -> str:
    names = {
        "bot": "бот",
        "miniapp": "Mini App",
        "funnel": "вход из интернета",
        "warp": "выход на YouTube",
    }
    what = ", ".join(names[s] for s in services)
    state = (
        f"Остановлены: {what}. Данные целы."
        if stopped
        else f"ОСТАНОВИТЬ НЕ ПОЛУЧИЛОСЬ: {what}. Выключи сервер сам."
    )
    lines = [
        f"🚨 В проде заражённый пакет: {f.component} {f.installed}",
        state,
        f"Подтвердили: {', '.join(f.compromised)}.",
    ]
    lines += [
        "",
        "Считай ключи украденными. Смени по порядку:",
        "1. токен бота в BotFather",
        "2. ключ OpenAI",
    ]
    lines += [
        "3. ключ Tailscale",
        "",
        "Деплой закрыт. Потом напиши в bb «верни бота»: соберу на чистой версии.",
    ]
    return "\n".join(lines)


def trial_question(state: dict[str, Any]) -> str:
    """After a week of fixes by hand: ask once whether to go without asking."""
    since = parse(state.get("since"))
    if (
        config().get("fixMode") != "ask"
        or state.get("trialAsked")
        or not since
        or age(iso(since)) < timedelta(days=7)
    ):
        return ""
    state["trialAsked"] = iso()
    done = [f for f in fixes() if f["status"] in ("done", "rolled-back")]
    back = sum(f["status"] == "rolled-back" for f in done)
    tail = (
        "Сначала нужен узкий ключ DigitalOcean: у нынешнего полные права."
        if key_is_too_broad()
        else ""
    )
    text = f"Неделя с твоим «да» прошла: исправлений {len(done)}, откатов {back}. Включить полный автомат можно в настройках bb, плагин «Безопасность»."
    return f"{text} {tail}".strip()


# --- Processes ---------------------------------------------------------------------------------------------------------


def detach(command: str, *ids: str) -> None:
    """Outlives bb's 15-minute limit for a script; caffeinate keeps the Mac awake meanwhile."""
    if DRY:
        log.info("would start: %s %s", command, " ".join(ids))
        return
    LOGS.mkdir(parents=True, exist_ok=True)
    with (LOGS / "detached.log").open("ab") as out:
        subprocess.Popen(
            [
                "caffeinate",
                "-i",
                sys.executable,
                str(REPO / "infrastructure/audit.py"),
                command,
                *ids,
            ],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            cwd=REPO,
            env=os.environ.copy(),
            start_new_session=True,
        )

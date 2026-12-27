"""One audit run: collect, match, decide, tell, start fixes (ADR-028)."""

from __future__ import annotations

import contextlib
import re
import sys
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion

from . import feeds, fixer, inventory, news, policy, static, texts, vulns
from .common import StageError, age, clip, config, iso, main_repo, now, parse, stop_reason
from .inventory import Component, Server
from .record import Fix, Run, close_dead_runs, explain, fixes, runs
from .vulns import Finding, Hit

BROKEN_FEEDS_ALLOWED = 3
MIN_PLANTED = 13  # everything that vulns, static and news plant
OVERDUE = timedelta(hours=26)  # the bot's watchdog has spoken by then
DATABASES: dict[str, Callable[[], Any]] = {
    "grype": feeds.grype_db,
    "kev": feeds.kev,
    "epss": feeds.epss,
    "github-malware": feeds.github_malware,
    "usn": feeds.ubuntu_notices,
}


def enabled_targets() -> list[dict[str, Any]]:
    main, found = main_repo(), []
    for t in config()["targets"]:
        if not t.get("enabled", True):
            continue
        path = Path(t["path"])
        mine = path.resolve() == main.resolve()
        allowed = ("server", "packages", "code", "infra") if mine else ("packages", "code", "infra")
        checks = [c for c in allowed if c in t.get("checks", [])]
        found.append({**t, "path": str(path), "checks": checks, "main": mine})
    if not found:
        raise StageError("config", "в настройках нет ни одного включённого проекта")
    return found


# --- Collecting ------------------------------------------------------------------------------


class Audit:
    def __init__(self, run_: Run, state: dict[str, Any], targets: list[dict[str, Any]]) -> None:
        self.run = run_
        self.state = state
        self.targets = targets
        self.pool = ThreadPoolExecutor(12)
        self.kev: set[str] = set()
        self.epss: dict[str, float] = {}
        self.malware: list[dict[str, Any]] = []
        self.usn: list[dict[str, Any]] = []
        self.items: list[dict[str, Any]] = []
        self.copies: dict[str, Path] = {}
        self.heads: dict[str, str | None] = {}
        self.registry: list[Component] = []
        self.own: set[str] = set()  # this repository's packages, which PyPI must not answer for
        self.locked: set[str] = set()  # what its uv.lock takes from PyPI
        self.planted = 0
        self.server: Server | None = None
        self.findings: list[Finding] = []
        self.checked: set[str] = set()
        self.server_diff: list[str] | None = None

    def databases(self) -> None:
        """Every database must be here and fresh: a match against an old one proves nothing."""
        jobs = {name: self.pool.submit(job) for name, job in DATABASES.items()}
        families = {"PyPI", "Go", "Alpine", "Debian"}
        families |= {c.ecosystem for c in self.registry if c.ecosystem == "npm"}
        jobs |= {f"osv-{f}": self.pool.submit(feeds.osv, f) for f in sorted(families)}
        osv: list[feeds.Source] = []
        for name, job in jobs.items():
            try:
                answer = job.result()
            except Exception as e:
                self.run.source(feeds.Source(name, name, "", "failed", note=explain(e)))
                self.run.fail(e, "feeds")
                continue
            source, data = answer if isinstance(answer, tuple) else (answer, None)
            self.run.source(source)
            if name.startswith("osv-"):
                osv.append(source)
            attribute = {
                "kev": "kev",
                "epss": "epss",
                "github-malware": "malware",
                "usn": "usn",
            }.get(name)
            if attribute:
                setattr(self, attribute, data)
        if self.run.failed and self.run.failed.stage == "feeds":
            return
        try:
            feeds.check_osv_moves(osv)
        except StageError as e:
            self.run.fail(e, "feeds")
            return
        try:
            self.planted += vulns.check_canary() + static.check_canary()
        except Exception as e:
            self.run.fail(e, "canary")

    def copy_repositories(self) -> None:
        for t in self.targets:
            try:
                ref = "refs/heads/main" if t["main"] else "HEAD"
                copy, head = static.repo_copy(t["id"], Path(t["path"]), ref)
                self.copies[t["id"]], self.heads[t["id"]] = copy, head
                if t["main"]:
                    self.own = inventory.workspace_names(copy)
                    self.locked = {c.name for c in inventory.lock_files(copy)}
                if t["main"] or "packages" in t["checks"]:
                    self.registry += inventory.lock_files(copy)
            except Exception as e:
                self.run.fail(e, "packages")

    def collect_news(self) -> None:
        repos = {*feeds.RELEASES, *self._release_repos()}
        jobs: dict[str, Future[Any]] = {}
        for name in feeds.NEWS:
            jobs[f"news-{name}"] = self.pool.submit(feeds.news_feed, name)
        for repo in sorted(repos):
            jobs[f"release-{repo}"] = self.pool.submit(feeds.release_feed, repo)
        for name in feeds.STATUS_PAGES:
            jobs[f"status-{name}"] = self.pool.submit(feeds.status_page, name)
        broken = 0
        for name, job in jobs.items():
            try:
                source, items = job.result()
                self.items += items
            except Exception as e:
                broken += name.startswith("news-")
                title = feeds.NEWS[name[5:]][0] if name.startswith("news-") else name
                source = feeds.Source(name, title, "", "failed", note=explain(e))
            self.run.source(source)
        if broken > BROKEN_FEEDS_ALLOWED:
            self.run.fail(
                StageError("news", f"не открылись {broken} лент новостей из {len(feeds.NEWS)}"),
                "news",
            )

    def _release_repos(self) -> set[str]:
        """GitHub homes of the libraries this repository asks for by name, from their own metadata."""
        main = next((t for t in self.targets if t["main"]), None)
        if not (main and self.server and main["id"] in self.copies):
            return set()
        direct: set[str] = set()
        for path in self.copies[main["id"]].rglob("pyproject.toml"):
            direct |= {
                inventory.pypi_name(x)
                for x in re.findall(r'^\s+"([A-Za-z0-9._-]+)', path.read_text(), re.M)
            }
        found = set()
        for meta in self.server.root.rglob("*.dist-info/METADATA"):
            head = meta.read_text(errors="replace").split("\n\n")[0]
            name = re.search(r"^Name: (.+)$", head, re.M)
            home = re.search(
                r"https://github\.com/(?!sponsors/)([\w.-]+/[\w.-]+?)(?:\.git)?(?:[/#]|$)",
                head,
                re.M,
            )
            if name and home and inventory.pypi_name(name[1]) in direct:
                found.add(home[1])
        return found

    # --- Checks ------------------------------------------------------------------------------

    def check_server(self, target: dict[str, Any], pulled: Future[Server]) -> None:
        with self.run.check(target["id"], "server") as row:
            server = pulled.result()
            counts = inventory.check_not_shrunk(server, self.state.get("counts", {}))
            release = inventory.os_release(server.root / "host").get("VERSION_CODENAME")
            if release != feeds.UBUNTU:
                raise StageError(
                    "server", f"на сервере Ubuntu {release}, а бюллетени {feeds.UBUNTU}"
                )
            self.server = server
            parts = vulns.scan_parts({p: server.root / p for p in server.parts}, live=True)
            hits = [h for found in parts.values() for h in found if not self._is_own(h.component)]
            hits += vulns.osv(server.components) + ubuntu_hits(self.usn, server.components)
            found = self._add(hits, target, server.components, live=True)
            found += live_changes(server, self.state, target["id"], self.copies.get(target["id"]))
            self.findings += [f for f in found if f.ecosystem == "live"]
            python = sum(c.ecosystem == "PyPI" for c in server.components)
            row["scope"] = (
                f"{texts.plural(len(server.containers), 'контейнер', 'контейнера', 'контейнеров')}, "
                f"{texts.plural(sum(counts.values()), 'пакет', 'пакета', 'пакетов')}"
            )
            row["findings"] = len(found)
            row["details"] = [
                f"{vulns.label(part)}: {texts.plural(n, 'пакет', 'пакета', 'пакетов')}"
                for part, n in sorted(counts.items())
            ]
            row["details"] += [
                f"из них библиотек Python: {python}",
                *self._live_details(server, target),
            ]
            self.state["counts"] = counts
            self.checked.add(f"{target['id']}|server")

    def _live_details(self, server: Server, target: dict[str, Any]) -> list[str]:
        lines = [f"ключей SSH: {server.facts.get('ssh_keys', '?')}"]
        if updated := server.facts.get("host_updates"):
            when = datetime.fromtimestamp(int(updated)).astimezone()
            lines.append(f"сервер обновлял систему {texts.day_and_time(when)}")
        if idle := server.facts.get("idle_kernels"):
            lines.append(f"ядра, которые не запущены, не считаю: {idle}")
        if server.facts.get("reboot_required"):
            lines.append("сервер ждёт перезагрузки после обновления")
        self.server_diff = fixer.differs_from(self.copies[target["id"]], server.files)
        lines.append(
            "код на сервере совпадает с main"
            if not self.server_diff
            else f"код на сервере отличается от main: {texts.plural(len(self.server_diff), 'файл', 'файла', 'файлов')}"
        )
        return lines

    def check_packages(self, target: dict[str, Any]) -> None:
        with self.run.check(target["id"], "packages") as row:
            copy = self.copies[target["id"]]
            components = inventory.lock_files(copy)
            if not components:
                row["scope"] = "файлов с версиями нет"
            else:
                hits = vulns.grype(copy, "", need_distro=False) + vulns.osv(components)
                known = {(c.ecosystem, c.name) for c in components}
                hits = [h for h in hits if (h.component.ecosystem, h.component.name) in known]
                found = self._add(hits, target, components, live=False)
                locks = sorted({c.part for c in components})
                row["scope"] = (
                    f"{texts.plural(len(components), 'пакет', 'пакета', 'пакетов')} в {', '.join(locks[:3])}"
                )
                row["findings"] = len(found)
                row["details"] = locks[:20]
            self.checked.add(f"{target['id']}|packages")

    def _add(
        self, hits: list[Hit], target: dict[str, Any], components: list[Component], *, live: bool
    ) -> list[Finding]:
        evidence = self._malicious(components, hits)
        clean = [h for h in hits if not h.malware]
        found = vulns.merge(clean, target["id"], live=live, kev=self.kev, epss=self.epss)
        # A distribution's own unfixed entries are noise by the thousand: they count, nothing more.
        found = [f for f in found if f.fixed or f.exploited or not policy.is_os(f)]
        for f in found:
            f.by_hand = f.ecosystem == "PyPI" and f.component not in self.locked
        for (ecosystem, name, version), (who, where) in evidence.items():
            found.append(
                Finding(
                    key=f"{target['id']}|{name}|malware|{version}",
                    target=target["id"],
                    check="server" if live else "packages",
                    component=name,
                    ecosystem=ecosystem,
                    installed=version,
                    where=sorted({vulns.label(x) for x in where}),
                    severity="critical",
                    title="Релиз назвали заражённым",
                    compromised=who,
                )
            )
        merged = {f.key: f for f in self.findings}
        for f in found:
            if old := merged.get(f.key):
                old.where = sorted({*old.where, *f.where})
                old.sources = sorted({*old.sources, *f.sources})
                continue
            merged[f.key] = f
        self.findings = list(merged.values())
        return found

    def _is_own(self, c: Component) -> bool:
        return c.ecosystem == "PyPI" and c.name in self.own

    def _malicious(
        self, components: list[Component], hits: list[Hit]
    ) -> dict[tuple[str, str, str], tuple[list[str], set[str]]]:
        """Who says that an installed release is malicious. OSV copies GitHub's entries, so the two
        count as one witness unless OSV's entry is its own."""
        found: dict[tuple[str, str, str], tuple[dict[str, bool], set[str]]] = {}

        def add(c: Component, who: str, exact: bool) -> None:
            names, where = found.setdefault((c.ecosystem, c.name, c.version), ({}, set()))
            names[who] = names.get(who, False) or exact
            where.add(c.part)

        packages = [c for c in components if c.ecosystem in ("PyPI", "npm", "Go")]
        for c in packages:
            if ranges := github_says_malicious(self.malware, c):
                add(c, "GitHub", any(not re.fullmatch(r">=?\s*0", x.strip()) for x in ranges))
        for h in hits:
            if h.malware:
                copied = any(x.startswith("GHSA-") for x in h.ids)
                add(h.component, "GitHub" if copied else "OSV", not h.whole_project)
        python = [c for c in packages if c.ecosystem == "PyPI"]
        projects = feeds.pypi_projects({c.name for c in python})
        for c in python:
            project = projects[c.name]
            if project is None and c.name not in self.locked:
                continue  # never was on PyPI
            if (exact := pypi_withdrew(project, c)) is not None:
                add(c, "PyPI", exact)
        return {
            k: (
                [x if exact else f"{x}, {policy.WHOLE_PROJECT}" for x, exact in names.items()],
                where,
            )
            for k, (names, where) in found.items()
        }

    def check_code(self, target: dict[str, Any]) -> None:
        with self.run.check(target["id"], "code") as row:
            path, head = Path(target["path"]), self.heads[target["id"]]
            since = self.state.setdefault("scannedTo", {}).get(target["id"])
            if since and not static.is_ancestor(path, since, head):
                since = None  # history was rewritten: read it all again
            branch = "main" if target["main"] else "HEAD"
            found = static.secrets(target["id"], path, since, branch)
            risky, files = static.risky_python(target["id"], self.copies[target["id"]])
            self.findings += found + risky
            row["scope"] = "история git" + (
                f", {texts.plural(files, 'файл', 'файла', 'файлов')} Python" if files else ""
            )
            row["findings"] = len(found) + len(risky)
            row["details"] = [
                "секреты в новых коммитах" if since else "секреты во всей истории git"
            ]
            if files:
                row["details"].append(f"опасные вызовы в Python: {len(static.RUFF_RULES)} правил")
            if head:
                self.state["scannedTo"][target["id"]] = head
            # Old secrets are not read again, so only the risky calls can be seen to go away.
            self.checked.add(f"{target['id']}|code")

    def check_infra(self, target: dict[str, Any]) -> None:
        with self.run.check(target["id"], "infra") as row:
            found, files = static.infra(target["id"], self.copies[target["id"]])
            self.findings += found
            row["scope"] = (
                texts.plural(files, "файл", "файла", "файлов") if files else "таких файлов нет"
            )
            row["findings"] = len(found)
            row["details"] = ["Dockerfile, compose, Terraform, GitHub Actions"]
            self.checked.add(f"{target['id']}|infra")

    def judge_news(self) -> None:
        components = [*self.registry, *(self.server.components if self.server else [])]
        ours, recent = news.about_us(self.items, components, self.state["news"])
        kept = news.judge(ours, components)
        self.planted += len(news.PLANTED)
        self.run.data["news"] = {
            "seen": recent,
            "aboutUs": len(ours),
            "kept": len(kept),
            "items": kept,
        }
        for item in ours:
            self.state["news"][news.item_id(item)] = iso()

    def proof(self) -> tuple[list[dict[str, str]], str]:
        """What shows the Owner that a green run really looked; and the same in one line."""
        done = {
            c["id"]: c
            for t in self.run.data["targets"]
            for c in t["checks"]
            if t["id"] in self.copies
        }
        rows, line = [], []

        def add(title: str, ok: bool, note: str) -> None:
            rows.append({"title": title, "status": "ok" if ok else "failed", "note": note})

        if any("server" in t["checks"] for t in self.targets):
            if s := self.server:
                clock = texts.local(datetime.fromtimestamp(int(s.facts["clock"])).astimezone())
                count = texts.plural(len(s.components), "пакет", "пакета", "пакетов")
                add(
                    "Сервер ответил именно этому прогону",
                    True,
                    f"в {clock:%H:%M:%S} вернул его код {s.facts['nonce']}",
                )
                add(
                    "С сервера прочитано заново",
                    True,
                    f"{count}, бот работает с {texts.day_and_time(s.facts.get('bot_started'))}",
                )
                line.append(f"{count} с сервера")
            else:
                add("Сервер ответил именно этому прогону", False, "нет ответа")
        if "code" in done:
            add(
                "Файлы проекта прочитаны",
                done["code"]["status"] == "ok",
                done["code"]["scope"] or "нет",
            )
        read = [s for s in self.run.data["sources"] if s["status"] == "ok"]
        dated = [s for s in read if s["id"] in DATABASES or s["id"].startswith("osv-")]
        total = len(self.run.data["sources"])
        oldest = min((s for s in dated if s["asOf"]), key=lambda s: s["asOf"], default=None)
        note = f"{len(read)} из {total}" + (
            f", самая старая база: {oldest['title']}, {texts.day_and_time(oldest['asOf'])}"
            if oldest
            else ""
        )
        add("Базы и ленты скачаны", total > 0 and len(read) >= total - BROKEN_FEEDS_ALLOWED, note)
        line.append(f"{len(read)} из {total} баз и лент")
        of = max(self.planted, MIN_PLANTED)
        what = "старые пакеты, секрет, опасный вызов, открытый порт, ложные новости"
        add(
            "Проверка умеет находить",
            self.planted >= MIN_PLANTED,
            f"нашла {self.planted} из {of} подложенных: {what}"
            if self.planted
            else "подложенное не искали",
        )
        if self.planted:
            line.append(f"подложенных дыр найдено {self.planted} из {of}")
        return rows, ", ".join(line)

    def everything(self) -> None:
        self.copy_repositories()
        main = next((t for t in self.targets if "server" in t["checks"]), None)
        pulled = self.pool.submit(inventory.pull_server, self.own) if main else None
        self.databases()
        self.run.save()
        if main and pulled:
            self.check_server(main, pulled)
        for target in self.targets:
            steps = {
                "packages": self.check_packages,
                "code": self.check_code,
                "infra": self.check_infra,
            }
            for name, step in steps.items():
                if name in target["checks"]:
                    step(target)
        try:
            self.collect_news()
            self.judge_news()
        except Exception as e:
            self.run.fail(e, "news")


# --- Facts that need no database ---------------------------------------------------------------


def github_says_malicious(rows: list[dict[str, Any]], c: Component) -> list[str]:
    """The ranges of GitHub's malware advisories that hold this version."""
    ranges: list[str] = []
    ecosystem = {"PyPI": "pip", "npm": "npm", "Go": "go"}[c.ecosystem]
    for row in rows:
        for v in row.get("vulnerabilities") or []:
            package = v.get("package") or {}
            if package.get("ecosystem") != ecosystem:
                continue
            name = package.get("name") or ""
            if (
                inventory.pypi_name(name) if ecosystem == "pip" else name
            ) == c.name and vulns.in_range(c, v.get("vulnerable_version_range") or ""):
                ranges.append(v["vulnerable_version_range"])
    return ranges


def pypi_withdrew(project: dict[str, Any] | None, c: Component) -> bool | None:
    """True: this very version is gone; False: the whole project is closed; None: nothing wrong."""
    if project is None or (project.get("project-status") or {}).get("status") == "quarantined":
        return False
    mine = vulns.key("PyPI", c.version)
    for text in project.get("versions", []):
        with contextlib.suppress(InvalidVersion):
            other = vulns.key("PyPI", text)
            if not mine < other and not other < mine:
                return None
    return None if "+" in c.version else True  # a local build never was on PyPI


def ubuntu_hits(notices: list[dict[str, Any]], components: list[Component]) -> list[Hit]:
    """Ubuntu's own notices are ahead of every database for the host."""
    hosts = {}
    for c in components:
        if c.ecosystem.startswith("Ubuntu:"):
            hosts.setdefault(c.name, c)
            hosts.setdefault(c.package, c)
    hits = []
    for notice in notices:
        for p in (notice.get("release_packages") or {}).get(feeds.UBUNTU, []):
            if str(p.get("pocket") or "").startswith("esm"):
                continue  # a paid fix, the server cannot install it
            c = hosts.get(p.get("name"))
            if c and vulns.older(c, p["version"]):
                ids = {
                    notice["id"],
                    *(x for x in notice.get("cves_ids", []) if x.startswith("CVE-")),
                }
                url = f"https://ubuntu.com/security/notices/{notice['id']}"
                hits.append(Hit(c, ids, "unknown", [p["version"]], notice["title"], url, "Ubuntu"))
    return hits


def live_changes(
    server: Server, state: dict[str, Any], target: str, copy: Path | None
) -> list[Finding]:
    """Containers, open ports and SSH keys against the last good run."""
    compose = copy / "infrastructure/docker/docker-compose.yml" if copy else None
    services = set()
    if compose and compose.is_file():
        body = re.split(r"^(?=\S)", compose.read_text().split("\nservices:\n", 1)[-1], flags=re.M)[
            0
        ]
        services = set(re.findall(r"^  ([\w-]+):$", body, re.M))
    before = state.get("facts") or {}
    ports = set(server.facts.get("listening", "").splitlines())
    names = set(server.containers)
    changes = [
        (f"container-{n}", f"Чужой контейнер на сервере: {n}") for n in sorted(names - services)
    ]
    if before:
        changes += [
            (f"port-{p}", f"Сервер слушает новый адрес: {p}")
            for p in sorted(ports - set(before["ports"]))
        ]
        if server.facts.get("ssh_keys_hash") != before["sshKeys"]:
            changes.append(("ssh-keys", "Список ключей SSH на сервере изменился"))
        if not state.get("frozen"):
            gone = sorted(set(before["containers"]) - names)
            changes += [(f"gone-{n}", f"Контейнер не работает: {n}") for n in gone]
    state["factsNext"] = {
        "ports": sorted(ports),
        "sshKeys": server.facts.get("ssh_keys_hash"),
        "containers": sorted(names & services) if services else sorted(names),
    }
    return [
        Finding(
            f"{target}|live|{name}",
            target,
            "server",
            name,
            "live",
            "",
            ["сервер"],
            severity="high",
            title=title,
        )
        for name, title in changes
    ]


# --- The run -------------------------------------------------------------------------------------


def audit(trigger: str) -> int:
    """Returns the exit code for bb: 0 only when everything was checked."""
    state = policy.load_state()
    trigger = attempt(trigger, state)
    close_dead_runs()
    texts.flush_outbox()
    when = policy.slot(state)
    targets, broken = [], None
    try:
        targets = enabled_targets()
    except StageError as e:
        broken = e
    record = Run(trigger, when, targets)
    work = Audit(record, state, targets)
    started, verdict, line = [], "notice", ""
    try:
        if broken:
            raise broken
        work.everything()
    except Exception as e:
        record.fail(e, "run")
    except BaseException:  # bb's timeout or Ctrl-C: still a failed run, counted and told
        record.fail(StageError("run", stop_reason("прогон прервали")), "run")
        after_failed_run(record, state)
        policy.save_state(state)
        record.finish(verdict, line)
        print(
            f"{texts.sentence(clip(str(record.failed), 150))} Прогон {record.id}", file=sys.stderr
        )
        raise
    try:
        started, verdict, line = conclude(work, state, when)
    except Exception as e:
        record.fail(e, "run")
    record.data["proof"], record.data["proofLine"] = work.proof()
    if not record.failed and any(x["status"] != "ok" for x in record.data["proof"]):
        record.fail(StageError("run", "прогон не доказал, что всё прочитал"), "run")
    if record.failed:
        after_failed_run(record, state)
    policy.save_state(state)
    record.finish(verdict, line)
    record.data["stdout"] = texts.stdout(
        record.data, [x for x in fixes() if x["id"] in record.data["fixIds"]]
    )
    record.save()
    if started:
        fixer.detach("prepare", *started)
    if record.failed:  # bb shows the first 200 characters of stderr under a failed run
        print(
            f"{texts.sentence(clip(str(record.failed), 150))} Прогон {record.id}", file=sys.stderr
        )
    print(record.data["stdout"])
    return 1 if record.failed else 0


def attempt(trigger: str, state: dict[str, Any]) -> str:
    """bb repeats a failed run within minutes; a later run starts a new count of three."""
    failures = state["failures"]
    if trigger != "schedule":
        return trigger
    if age(failures.get("lastAt")) < timedelta(minutes=10):
        return "retry" if failures.get("streak") else trigger
    failures["streak"] = 0
    return trigger


def conclude(work: Audit, state: dict[str, Any], when: str) -> tuple[list[str], str, str]:
    """Decide on what was found, also in a failed run: a hole found is a hole found."""
    record, findings = work.run, work.findings
    mode = str(config().get("fixMode") or "ask")
    first = "lastGood" not in state
    policy.remember(findings, state, checked=work.checked, first=first)
    mains = {t["id"] for t in work.targets if t["main"]}
    for f in findings:
        policy.decide(f, when=when, fixable=f.target in mains, mode=mode, first_seen=f.first_seen)
        if f.state == "known":
            f.decision, f.reason = "silent", "Было до первой проверки."
    good = record.failed is None
    stopped = [f for f in findings if f.decision == "stop"]
    if stopped and not state.get("frozen"):
        fixer.stop_production(stopped, state, record.data)
    started = (
        []
        if stopped or state.get("frozen")
        else fixer.plan(findings, record.id, mode, work.server_diff, work.checked)
    )
    record.data["fixIds"] = sorted({f.fix_id for f in findings if f.fix_id})
    to_tell = [f for f in findings if f.decision == "message" and policy.untold(f, state)]
    if to_tell:
        texts.send(texts.findings_message(to_tell), record.data)
        policy.mark_told(to_tell, state)
    loud = [x for x in record.data["news"]["items"] if news.worth_message(x)]
    if loud:
        texts.send(texts.news_message(loud), record.data)
    danger = any(
        f.decision in ("stop", "fix") or (f.decision == "message" and f.state == "open")
        for f in findings
    )
    record.data["findings"] = [f.record() for f in findings]
    fresh = sum(f.is_new and f.decision != "silent" for f in findings) if not first else 0
    line = texts.headline(findings, record.data["news"]["kept"], fresh)
    if good:
        try:
            leave_mark()
        except (StageError, TimeoutError) as e:
            record.fail(
                StageError("mark", f"отметка для сторожа не записана: {explain(e)}"), "mark"
            )
            good = False
    if good:
        after_good_run(work, state, when, line)
    verdict = (
        "danger"
        if danger
        else "notice"
        if any(f.decision != "silent" for f in findings)
        else "clean"
    )
    return started, verdict, line


def after_good_run(work: Audit, state: dict[str, Any], when: str, line: str) -> None:
    record = work.run
    overdue = age((state.get("lastGood") or {}).get("at")) > OVERDUE and "lastGood" in state
    if state["failures"].get("told") or overdue:
        texts.send(f"✅ Аудит снова идёт\nПроверено всё. {line}", record.data)
    state["failures"] = {}
    state["lastGood"] = {"id": record.id, "at": record.data["startedAt"]}
    state.setdefault("since", iso())
    if when == "midnight":
        state["lastMidnight"] = record.data["startedAt"]
    if "factsNext" in state:
        state["facts"] = state.pop("factsNext")
    weekly(record.data, state)


def after_failed_run(record: Run, state: dict[str, Any]) -> None:
    """bb tries three times, about 40 and 70 seconds apart; the third failure is worth a message.
    One message covers the whole outage: the next word is that the audit works again."""
    if record.data["trigger"] not in ("schedule", "retry"):
        return
    failures = state["failures"]
    failures["streak"] = failures.get("streak", 0) + 1
    failures["lastAt"] = iso()
    if failures["streak"] == 3 and not failures.get("told"):
        texts.send(texts.failure_message(record.data, 3), record.data)
        failures["told"] = True


def leave_mark() -> None:
    """The bot's watchdog reads this file; it lies in the volume because the Mac may sleep."""
    running = [f for f in fixes() if f["status"] == "running"]
    fixer.write_mark(iso(), Fix(running[0]) if running else None)


def weekly(record: dict[str, Any], state: dict[str, Any]) -> None:
    """Sunday noon, or the first good run after it."""
    local_now = datetime.now(policy.LOCAL)
    sunday = local_now - timedelta(days=(local_now.weekday() + 1) % 7)
    due = sunday.replace(hour=12, minute=0, second=0, microsecond=0)
    sent = parse(state.get("weeklySentAt"))
    since = parse(state.get("since")) or now()
    if local_now < due or (sent and sent >= due) or now() - since < timedelta(days=2):
        return
    start = max(due - timedelta(days=7), since.astimezone(policy.LOCAL))
    planned = max(1, round((due - start) / timedelta(hours=12)))
    week = [r for r in runs(8) if (parse(r["startedAt"]) or start) >= start]
    good = {_slot_of(r["startedAt"]) for r in week if r["status"] == "ok"}
    all_fixes = fixes()
    done = [
        f["title"]
        for f in all_fixes
        if f["status"] == "done" and (parse(f["finishedAt"]) or start) >= start
    ]
    waiting = sum(f["status"] == "awaiting-approval" for f in all_fixes)
    small = sum(f["decision"] == "weekly" and f["state"] == "open" for f in record["findings"])
    text = texts.weekly_message(
        start, min(len(good), planned), planned, done, waiting, small, fixer.trial_question(state)
    )
    texts.send(text, record)
    state["weeklySentAt"] = iso()


def _slot_of(text: str) -> str:
    t = texts.local(text)
    return f"{t:%Y-%m-%d} {t.hour // 12}" if t else ""

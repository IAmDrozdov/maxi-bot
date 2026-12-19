"""Matches what is installed against the databases and merges their answers into findings."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import zipfile
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion

from .common import CACHE, DRY, StageError, last_line, run
from .feeds import FEEDS
from .inventory import Component, dpkg, pypi_name
from .versions import key

GRYPE_TIMEOUT_S = 300
SEVERITIES = ("unknown", "low", "medium", "high", "critical")
EPSS_DANGER = 0.1
# Python packages that read a request from the internet before the Mini App checks its signature.
HTTP_PATH = {
    "fastapi",
    "starlette",
    "uvicorn",
    "h11",
    "httptools",
    "anyio",
    "pydantic",
    "pydantic-core",
}


@dataclass
class Hit:
    """One database says that one installed package is affected."""

    component: Component
    ids: set[str]
    severity: str = "unknown"
    fixed: list[str] = field(default_factory=list)
    title: str = ""
    url: str = ""
    source: str = "grype"
    malware: bool = False
    whole_project: bool = False  # a malware record that names no version


@dataclass
class Finding:
    key: str
    target: str
    check: str
    component: str
    ecosystem: str
    installed: str
    where: list[str]
    ids: list[str] = field(default_factory=list)
    fixed: str | None = None
    severity: str = "unknown"
    exploited: bool = False
    epss: float | None = None
    internet_facing: bool = False
    title: str = ""
    url: str = ""
    sources: list[str] = field(default_factory=list)
    binaries: list[str] = field(default_factory=list)
    compromised: list[str] = field(default_factory=list)  # who says the release itself is malicious
    by_hand: bool = False  # a Python package of the image, not of uv.lock: no recipe raises it
    decision: str = "silent"
    reason: str = ""
    state: str = "open"
    is_new: bool = False
    first_seen: str = ""
    fix_id: str | None = None

    def record(self) -> dict[str, Any]:
        names = {
            "internet_facing": "internetFacing",
            "is_new": "isNew",
            "first_seen": "firstSeenAt",
        }
        names["fix_id"] = "fixId"
        return {names.get(k, k): v for k, v in self.__dict__.items()}


# --- grype ---------------------------------------------------------------------------------


def grype(folder: Path, part: str, *, need_distro: bool) -> list[Hit]:
    """Scan one folder; run inside it, so that a repository's own .grype.yaml applies to it."""
    if not shutil.which("grype"):
        raise StageError("server", "grype не установлен (brew install grype)")
    cmd = ["grype", "dir:.", "-o", "json", "-q"]
    env = {"GRYPE_CHECK_FOR_APP_UPDATE": "false", "GRYPE_DB_AUTO_UPDATE": "false"}
    done = run(cmd, timeout=GRYPE_TIMEOUT_S, cwd=folder, env=env)
    try:
        report = json.loads(done.stdout)
    except ValueError:
        raise StageError("server", f"grype {part}: {last_line(done.stderr)}") from None
    if done.returncode not in (0, 2):  # 2: found something at the repository's own threshold
        raise StageError("server", f"grype {part}: {last_line(done.stderr)}")
    if need_distro and not report.get("distro", {}).get("name"):
        raise StageError("server", f"grype не понял, какая система в {part}")
    return [_grype_hit(m, part) for m in report.get("matches", [])]


GRYPE_ECOSYSTEM = {"python": "PyPI", "go-module": "Go", "npm": "npm", "deb": "deb", "apk": "apk"}


def _grype_hit(match: dict[str, Any], part: str) -> Hit:
    vuln, pkg = match["vulnerability"], match["artifact"]
    ecosystem = GRYPE_ECOSYSTEM.get(pkg["type"], pkg["type"])
    place = (pkg.get("locations") or [{"path": ""}])[0]["path"].lstrip("/")
    name = pypi_name(pkg["name"]) if ecosystem == "PyPI" else pkg["name"]
    related = match.get("relatedVulnerabilities") or []
    fix = vuln.get("fix") or {}
    return Hit(
        Component(
            ecosystem,
            name,
            pkg["version"],
            part or place,
            package=pkg["name"],
            binary=Path(place).name if ecosystem == "Go" and part else "",
        ),
        ids={vuln["id"], *(r["id"] for r in related)},
        severity=_severity(vuln.get("severity")),
        fixed=list(fix.get("versions") or []) if fix.get("state") == "fixed" else [],
        title=_one_line(
            vuln.get("description") or (related[0].get("description") if related else "")
        ),
        url=vuln.get("dataSource") or "",
    )


def _severity(text: str | None) -> str:
    text = {"moderate": "medium", "negligible": "low"}.get(
        (text or "").lower(), (text or "").lower()
    )
    return text if text in SEVERITIES else "unknown"


def _one_line(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:240]


# --- OSV -----------------------------------------------------------------------------------


def _cvss3(vector: str) -> str:
    """The severity word of a CVSS 3 base vector; OSV stores the vector, not the score."""
    if not vector.startswith("CVSS:3"):
        return "unknown"
    v = dict(x.split(":") for x in vector.split("/")[1:] if x.count(":") == 1)
    changed = v.get("S") == "C"
    try:
        impact = 1.0
        for metric in "CIA":
            impact *= 1 - {"H": 0.56, "L": 0.22, "N": 0.0}[v[metric]]
        impact = 1 - impact
        access = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}[v["AV"]]
        access *= {"L": 0.77, "H": 0.44}[v["AC"]] * {"N": 0.85, "R": 0.62}[v["UI"]]
        rights = {"N": 0.85, "L": 0.68 if changed else 0.62, "H": 0.5 if changed else 0.27}
        access *= rights[v["PR"]]
    except KeyError:
        return "unknown"
    if changed:
        impact = 7.52 * (impact - 0.029) - 3.25 * (impact - 0.02) ** 15
    else:
        impact *= 6.42
    if impact <= 0:
        return "low"
    score = min(10.0, (impact + 8.22 * access) * (1.08 if changed else 1.0))
    return "critical" if score >= 9 else "high" if score >= 7 else "medium" if score >= 4 else "low"


def _osv_names(record: dict[str, Any]) -> set[str]:
    return {
        pypi_name(a["package"]["name"])
        if a["package"]["ecosystem"] == "PyPI"
        else a["package"]["name"]
        for a in record.get("affected", [])
        if a.get("package")
    }


def _affected(entry: dict[str, Any], ecosystem: str, version: str) -> tuple[bool, list[str]]:
    """Is the version inside the entry's ranges, and which fixes does the entry name above it."""
    mine = key(ecosystem, version)
    hit, fixes = version in entry.get("versions", []), []
    for r in entry.get("ranges", []):
        if r["type"] == "GIT":
            continue
        inside = False
        for kind, text, at in _in_order(r["events"], ecosystem):
            if kind == "introduced":
                inside = inside or at is None or not mine < at
            elif kind == "fixed" and mine < at:
                fixes += [text] if inside else []
            elif kind == "fixed" or at < mine:
                inside = False
        hit = hit or inside
    return hit, fixes


def _in_order(events: list[dict[str, str]], ecosystem: str) -> list[tuple[str, str, Any]]:
    """Oldest first, as OSV evaluates them: some records list their release lines newest first."""
    start, rest = [], []
    for event in events:
        for kind in ("introduced", "fixed", "last_affected"):  # at one version, in this order
            if kind not in event:
                continue
            if event[kind] == "0" and kind == "introduced":
                start.append((kind, "0", None))
                continue
            with contextlib.suppress(InvalidVersion):
                rest.append((kind, event[kind], key(ecosystem, event[kind])))
    order = ("introduced", "fixed", "last_affected")
    rest.sort(key=lambda x: order.index(x[0]))
    rest.sort(key=lambda x: x[2])
    return start + rest


def osv(components: Iterable[Component]) -> list[Hit]:
    """Match against the bulk databases downloaded by `feeds.osv`. What they cannot answer for, an
    unknown system or an unreadable version, is an error: silence would read as clean."""
    wanted: dict[str, dict[str, set[Component]]] = defaultdict(lambda: defaultdict(set))
    ours: set[str] = set()
    for c in components:
        family = c.ecosystem.split(":")[0]
        if family == "Ubuntu":
            continue  # grype and Ubuntu's own notices answer for the host
        try:
            key(c.ecosystem, c.version)
        except InvalidVersion:
            raise StageError("match", f"не понял версию: {c.name} {c.version}") from None
        wanted[family][c.name].add(c)
        ours.add(c.ecosystem)
    known: set[str] = set(wanted) & set(OSV_FAMILIES) - {"Alpine", "Debian"}
    hits: list[Hit] = []
    for family in sorted(set(wanted) & set(OSV_FAMILIES)):
        names = wanted[family]
        with zipfile.ZipFile(FEEDS / f"osv-{family}.zip") as archive:
            for entry in archive.namelist():
                # Debian also publishes advisories that list many CVEs; its per-CVE records are exact.
                if entry.startswith(("DSA-", "DLA-", "DTSA-")):
                    continue
                raw = archive.read(entry)
                record = json.loads(raw)
                known |= {a["package"]["ecosystem"] for a in record["affected"] if "package" in a}
                if not record.get("withdrawn") and not names.keys().isdisjoint(_osv_names(record)):
                    hits += _osv_hits(record, names)
    if unknown := sorted(ours - known):
        raise StageError("match", f"в базах OSV нет раздела {unknown[0]}")
    return hits


OSV_FAMILIES = ("PyPI", "Go", "npm", "Alpine", "Debian")


def _osv_hits(record: dict[str, Any], names: dict[str, set[Component]]) -> Iterable[Hit]:
    found: dict[Component, set[str]] = {}
    exact: set[Component] = set()
    for entry in record["affected"]:
        package = entry.get("package") or {}
        ecosystem = package.get("ecosystem", "")
        name = package.get("name", "")
        for c in names.get(pypi_name(name) if ecosystem == "PyPI" else name, ()):
            if c.ecosystem != ecosystem:
                continue
            hit, fixes = _affected(entry, ecosystem, c.version)
            if hit:
                found.setdefault(c, set()).update(fixes)
                bounds = [e for r in entry.get("ranges", []) for e in r["events"]]
                if c.version in entry.get("versions", []) or bounds not in (
                    [],
                    [{"introduced": "0"}],
                ):
                    exact.add(c)
    severity = _severity((record.get("database_specific") or {}).get("severity"))
    if severity == "unknown":
        severity = max(
            (_cvss3(s["score"]) for s in record.get("severity", [])),
            default="unknown",
            key=SEVERITIES.index,
        )
    ids = {record["id"], *record.get("aliases", []), *record.get("upstream", [])}
    for c, fixes in found.items():
        yield Hit(
            c,
            ids,
            severity,
            sorted(fixes, key=lambda x: key(c.ecosystem, x)),
            _one_line(record.get("summary") or record.get("details")),
            f"https://osv.dev/vulnerability/{record['id']}",
            "OSV",
            malware=record["id"].startswith("MAL-"),
            whole_project=c not in exact,
        )


def older(c: Component, version: str) -> bool:
    try:
        return key(c.ecosystem, c.version) < key(c.ecosystem, version)
    except InvalidVersion:
        return False


def in_range(c: Component, text: str) -> bool:
    """GitHub's `>= 1.0, < 1.2` or `= 1.1` notation."""
    parts = [re.fullmatch(r"\s*(>=|<=|>|<|=)\s*(\S+)\s*", x) for x in text.split(",")]
    if not parts or not all(parts):
        return False
    mine = key(c.ecosystem, c.version)
    for m in parts:
        other = key(c.ecosystem, m[2])  # ty: ignore[not-subscriptable]
        less, more = mine < other, other < mine
        op = m[1]  # ty: ignore[not-subscriptable]
        ok = {"=": not less and not more, "<": less, ">": more, "<=": not more, ">=": not less}[op]
        if not ok:
            return False
    return True


# --- Proof that the scanners see --------------------------------------------------------------


PLANTED_DEBIAN = (
    "Package: openssl\nStatus: install ok installed\nArchitecture: amd64\nVersion: 3.0.0-1\n"
)
PLANTED_APK = "P:openssl\nV:3.1.0-r0\nA:x86_64\no:openssl\n\n"


def check_canary() -> int:
    """Plant old packages of every kind that runs in production: all must be found, or a clean answer
    proves nothing. Returns how many were planted."""
    root = CACHE / ("canary" + ("-dry" if DRY else ""))
    shutil.rmtree(root, ignore_errors=True)
    files = {
        "debian/etc/os-release": 'ID=debian\nVERSION_ID="13"\nNAME="Debian GNU/Linux"\n',
        "debian/var/lib/dpkg/status": PLANTED_DEBIAN,
        "debian/usr/lib/python3/site-packages/pillow-9.0.0.dist-info/METADATA": (
            "Metadata-Version: 2.1\nName: pillow\nVersion: 9.0.0\n"
        ),
        "ubuntu/etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\nNAME="Ubuntu"\n',
        "ubuntu/var/lib/dpkg/status": PLANTED_DEBIAN,
        "alpine/etc/os-release": 'ID=alpine\nVERSION_ID=3.18.0\nNAME="Alpine Linux"\n',
        "alpine/lib/apk/db/installed": PLANTED_APK,
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    parts = scan_parts({p: root / p for p in ("debian", "ubuntu", "alpine")}, live=True)
    seen = {f"grype {part} {h.component.name}" for part, hits in parts.items() for h in hits}
    planted = [
        Component("PyPI", "pillow", "9.0.0", "canary"),
        Component("Go", "stdlib", "1.20.0", "canary"),
        Component("Alpine:v3.18", "openssl", "3.1.0-r0", "canary"),
        *dpkg(PLANTED_DEBIAN, "Debian:13", "canary"),
    ]
    seen |= {f"OSV {h.component.ecosystem.split(':')[0]} {h.component.name}" for h in osv(planted)}
    wanted = {f"OSV {c.ecosystem.split(':')[0]} {c.name}" for c in planted}
    wanted |= {f"grype {p} openssl" for p in parts} | {"grype debian pillow"}
    if missing := sorted(wanted - seen):
        raise StageError("canary", f"не нашлась подложенная дыра: {missing[0]}")
    return len(wanted)


# --- Merging -------------------------------------------------------------------------------


def label(part: str) -> str:
    return {
        "host": "сервер",
        "bot": "бот",
        "funnel": "вход из интернета",
        "warp": "выход на YouTube",
    }.get(part, part)


def _family(ecosystem: str) -> str:
    return {"deb": "os", "apk": "os", "Debian": "os", "Ubuntu": "os", "Alpine": "os"}.get(
        ecosystem.split(":")[0], ecosystem
    )


def _primary(ids: set[str]) -> str:
    rank = {"CVE": 0, "GHSA": 1, "GO": 2, "PYSEC": 2, "MAL": 3}
    return min(ids, key=lambda x: (rank.get(x.split("-")[0], 4), x))


def _best_fix(ecosystem: str, installed: str, fixes: set[str]) -> str | None:
    """The smallest fixed version above the installed one, in its own release line when there is one."""
    above = []
    for text in fixes:
        try:
            if key(ecosystem, installed) < key(ecosystem, text):
                above.append(text)
        except InvalidVersion:
            continue
    if ecosystem == "binary":  # CPython: a fix in another minor version is no fix for this image
        line = installed.rsplit(".", 1)[0] + "."
        above = [x for x in above if x.startswith(line)]
    return min(above, key=lambda x: key(ecosystem, x)) if above else None


def merge(
    hits: Iterable[Hit], target: str, *, live: bool, kev: set[str], epss: dict[str, float]
) -> list[Finding]:
    """One finding per package version and vulnerability, however many databases and parts name it."""
    source_of = {}
    for h in hits:
        if h.component.package and _family(h.component.ecosystem) == "os":
            source_of[h.component.part, h.component.package] = h.component.name
    groups: dict[tuple[str, str, str, str], list[Hit]] = defaultdict(list)
    for h in hits:
        c = h.component
        family = _family(c.ecosystem)
        name = source_of.get((c.part, c.package), c.name) if family == "os" else c.name
        # An OS package belongs to its container: the same name elsewhere is another build.
        groups[family, name, c.version, c.part if family == "os" else ""].append(h)
    findings = []
    for (family, name, version, part), members in groups.items():
        for cluster in _clusters(members):
            findings.append(_finding(cluster, target, family, name, version, part, live, kev, epss))
    findings.sort(key=lambda f: (-SEVERITIES.index(f.severity), f.component, f.ids))
    return findings


def _clusters(hits: list[Hit]) -> list[list[Hit]]:
    """Hits that share an id, directly or through a third one, are the same vulnerability."""
    clusters: list[tuple[set[str], list[Hit]]] = []
    for h in hits:
        ids, members = set(h.ids), [h]
        rest = []
        for other_ids, other in clusters:
            if ids & other_ids:
                ids |= other_ids
                members = other + members
            else:
                rest.append((other_ids, other))
        clusters = [*rest, (ids, members)]
    return [members for _, members in clusters]


def _finding(
    hits: list[Hit],
    target: str,
    family: str,
    name: str,
    version: str,
    part: str,
    live: bool,
    kev: set[str],
    epss: dict[str, float],
) -> Finding:
    ids = set().union(*(h.ids for h in hits))
    parts = {h.component.part for h in hits}
    exact = next((h.component.ecosystem for h in hits if ":" in h.component.ecosystem), None)
    ecosystem = exact or hits[0].component.ecosystem
    order = {"deb": "Debian", "apk": "Alpine"}.get(ecosystem, ecosystem)
    scores = [epss[x] for x in ids if x in epss]
    first = next((h for h in hits if h.title), hits[0])
    sources = [f"OSV {x}" for h in hits if h.malware for x in h.ids if x.startswith("MAL-")]
    return Finding(
        key="|".join(x for x in (target, part, name, _primary(ids)) if x),
        target=target,
        check="server" if live and parts - {"uv.lock"} else "packages",
        component=name,
        ecosystem=ecosystem,
        installed=version.removeprefix("v"),
        where=sorted({label(p) for p in parts}),
        ids=sorted(ids, key=lambda x: (x != _primary(ids), x)),
        fixed=_best_fix(order, version, {v for h in hits for v in h.fixed}),
        severity=max((h.severity for h in hits), key=SEVERITIES.index),
        exploited=bool(ids & kev),
        epss=max(scores, default=None),
        internet_facing=live and ("funnel" in parts or (family == "PyPI" and name in HTTP_PATH)),
        title=first.title,
        url=next((h.url for h in hits if h.url.startswith("https://")), ""),
        sources=sorted({h.source for h in hits}),
        binaries=sorted({h.component.binary for h in hits if h.component.binary}),
        compromised=sorted(set(sources))[:1],
    )


def scan_parts(parts: dict[str, Path], *, live: bool) -> dict[str, list[Hit]]:
    """grype over several folders at once; each has its own distribution."""
    with ThreadPoolExecutor(4) as pool:
        jobs = {
            name: pool.submit(grype, path, name if live else "", need_distro=live)
            for name, path in parts.items()
        }
        return {name: job.result() for name, job in jobs.items()}

"""What is installed: the live server (audit_inventory.sh) and the lock files of a repository."""

from __future__ import annotations

import json
import re
import secrets
import shutil
import tarfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .common import CACHE, DRY, REPO, StageError, last_line, ssh, write_json

INVENTORY_TIMEOUT_S = 420
GO_MAGIC = b"\xff Go buildinf:"
MOD_START = bytes.fromhex("3077af0c9274080241e1c107e6d618e6")
MOD_END = bytes.fromhex("f932433186182072008242104116d8f2")


@dataclass(frozen=True)
class Component:
    """One installed package: `name` as the databases spell it, `package` as the machine does."""

    ecosystem: str
    name: str
    version: str
    part: str  # `bot`, `funnel`, `host`… or the lock file it came from
    package: str = ""
    binary: str = ""


@dataclass
class Server:
    """`unread` are strangers' containers whose content tells nothing; ours must be readable."""

    root: Path
    containers: dict[str, str]  # service -> the part that holds its image's packages
    components: list[Component]
    facts: dict[str, str]
    files: dict[str, str] = field(default_factory=dict)
    unread: set[str] = field(default_factory=set)

    @property
    def parts(self) -> list[str]:
        return sorted({"host", *self.containers.values()} - self.unread)


def pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# --- Parsers -------------------------------------------------------------------------------


def os_release(part: Path) -> dict[str, str]:
    for place in ("usr/lib/os-release", "etc/os-release"):
        path = part / place
        if path.is_file():
            pairs = (x.partition("=") for x in path.read_text().splitlines())
            return {k: v.strip('"') for k, sep, v in pairs if sep}
    raise StageError("server", f"{part.name}: не видно, какая там система")


def distro(part: Path) -> str:
    info = os_release(part)
    version = info.get("VERSION_ID", "")
    if info.get("ID") == "alpine":
        return "Alpine:v" + ".".join(version.split(".")[:2])
    if info.get("ID") == "debian":
        return f"Debian:{version}"
    return f"Ubuntu:{version}" if info.get("ID") == "ubuntu" else f"{info.get('ID')}:{version}"


def dpkg(text: str, ecosystem: str, part: str) -> list[Component]:
    found = []
    for block in text.split("\n\n"):
        keys = dict(re.findall(r"^(Package|Version|Source|Status): (.+)$", block, re.M))
        if "Package" not in keys or "installed" not in keys.get("Status", "installed"):
            continue
        source = re.fullmatch(r"(\S+)(?: \((.+)\))?", keys.get("Source", keys["Package"]))
        name, version = (source[1], source[2]) if source else (keys["Package"], None)
        found.append(
            Component(ecosystem, name, version or keys["Version"], part, package=keys["Package"])
        )
    return found


def apk(text: str, ecosystem: str, part: str) -> list[Component]:
    found = []
    for block in text.split("\n\n"):
        keys = dict(re.findall(r"^([PVo]):(.+)$", block, re.M))
        if "P" in keys and "V" in keys:
            name = keys.get("o", keys["P"])
            found.append(Component(ecosystem, name, keys["V"], part, package=keys["P"]))
    return found


def _go_string(data: bytes, at: int) -> tuple[str, int]:
    size = shift = 0
    while True:
        byte = data[at]
        at += 1
        size |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return data[at : at + size].decode("utf-8", "replace"), at + size


def go_binary(path: Path, part: str) -> list[Component]:
    """Go's own version and every module of a binary, from the build info Go writes into it."""
    data = path.read_bytes()
    at = data.find(GO_MAGIC)
    if at < 0 or not data[at + 15] & 2:
        raise StageError("server", f"{part}/{path.name}: нет сведений о сборке Go")
    go, _ = _go_string(data, at + 32)
    start, end = data.find(MOD_START), data.find(MOD_END)
    text = data[start + 16 : end].decode("utf-8", "replace") if 0 <= start < end else ""
    found = [Component("Go", "stdlib", go.removeprefix("go").split()[0], part, binary=path.name)]
    for line in text.splitlines():
        words = line.split("\t")
        if words[0] in ("mod", "dep") and len(words) >= 3 and words[2].startswith("v"):
            found.append(Component("Go", words[1], words[2], part, binary=path.name))
        elif words[0] == "=>" and len(words) >= 3 and found:
            found[-1] = Component("Go", words[1], words[2], part, binary=path.name)
    return found


def python_metadata(root: Path, part: str, own: set[str]) -> list[Component]:
    """Every installed distribution but our own: those are not the PyPI packages of the same name."""
    found = []
    for path in sorted(root.rglob("*.dist-info/METADATA")):
        head = path.read_text(errors="replace").split("\n\n")[0]
        name, version = (
            re.search(r"^Name: (.+)$", head, re.M),
            re.search(r"^Version: (.+)$", head, re.M),
        )
        if not (name and version):
            raise StageError("server", f"{part}: не прочитал {path.parent.name}")
        if pypi_name(name[1].strip()) not in own:
            found.append(
                Component(
                    "PyPI", pypi_name(name[1].strip()), version[1].strip(), part, package=name[1]
                )
            )
    return found


def uv_lock(text: str, part: str) -> list[Component]:
    """Packages of a uv.lock that come from a registry; the workspace's own are not on PyPI."""
    return [
        Component("PyPI", pypi_name(p["name"]), p["version"], part, package=p["name"])
        for p in tomllib.loads(text).get("package", [])
        if "registry" in p.get("source", {}) and "version" in p
    ]


def workspace_names(root: Path) -> set[str]:
    """The packages that a uv.lock builds from this repository."""
    packages = tomllib.loads((root / "uv.lock").read_text()).get("package", [])
    return {pypi_name(p["name"]) for p in packages if "registry" not in p.get("source", {})}


def package_lock(text: str, part: str) -> list[Component]:
    found = {}
    for place, p in json.loads(text).get("packages", {}).items():
        name = p.get("name") or place.rpartition("node_modules/")[2]
        if place and name and p.get("version") and not p.get("link"):
            found[name, p["version"]] = Component("npm", name, p["version"], part, package=name)
    return list(found.values())


def requirements(text: str, part: str) -> list[Component]:
    pins = re.findall(r"^\s*([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;\\#]+)", text, re.M)
    return [Component("PyPI", pypi_name(n), v, part, package=n) for n, v in pins]


def go_mod(text: str, part: str) -> list[Component]:
    module = r"([\w./~-]+\.[\w./~-]+) (v[0-9]\S*)"
    plain = [x for x in text.splitlines() if "=>" not in x and not x.startswith("module ")]
    required = dict(re.findall(rf"^(?:require )?\s*{module}", "\n".join(plain), re.M))
    for old, new in re.findall(r"^(?:replace )?\s*(\S+)(?: v\S+)? => (.+)$", text, re.M):
        if required.pop(old, None) and (m := re.match(module, new)):
            required[m[1]] = m[2]
    found = [Component("Go", n, v, part, package=n) for n, v in required.items()]
    if m := re.search(r"^toolchain go([0-9][\w.]*)", text, re.M):
        found.append(Component("Go", "stdlib", m[1], part))
    return found


LOCKS = {
    "uv.lock": uv_lock,
    "package-lock.json": package_lock,
    "requirements.txt": requirements,
    "go.mod": go_mod,
}


def lock_files(root: Path) -> list[Component]:
    found = []
    for path in sorted(p for name in LOCKS for p in root.rglob(name) if p.is_file()):
        part = str(path.relative_to(root))
        try:
            found += LOCKS[path.name](path.read_text(), part)
        except (ValueError, KeyError, TypeError) as e:
            raise StageError("packages", f"{part} не читается: {type(e).__name__}") from e
    return found


# --- The live server -----------------------------------------------------------------------


SSH_ERRORS = {
    b"Permission denied": "сервер не принял ключ SSH",
    b"timed out": "сервер не ответил по SSH",
    b"Connection refused": "сервер не принимает SSH",
}


def pull_server(own: set[str], folder: str = "server") -> Server:
    """One read-only SSH call; every running container must be readable, or the audit fails."""
    script = (REPO / "infrastructure" / "audit_inventory.sh").read_text()
    nonce = secrets.token_hex(4)
    try:
        done = ssh(script, nonce, timeout=INVENTORY_TIMEOUT_S)
    except TimeoutError as e:
        raise StageError("server", f"сервер не отдал список версий: {e}") from e
    if done.returncode != 0:
        errors = b"\n".join(x for x in done.stderr.splitlines() if b"ssh-gate: port 22" not in x)
        known = next((text for words, text in SSH_ERRORS.items() if words in errors), None)
        raise StageError("server", known or f"список версий не получен: {last_line(errors)}")
    root = CACHE / (folder + ("-dry" if DRY else ""))  # an audit and a fix may read at once
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    archive = CACHE / f"{root.name}.tar.gz"
    archive.write_bytes(done.stdout)
    with tarfile.open(archive) as tar:
        tar.extractall(root, filter="data")
    server = read_server(root, own)
    if server.facts.get("nonce") != nonce:
        raise StageError("server", "ответ сервера не от этого прогона")
    return server


def read_server(root: Path, own: set[str]) -> Server:
    facts = {p.name: p.read_text().strip() for p in (root / "facts").iterdir()}
    lines = [x.split("\t") for x in facts.pop("containers", "").splitlines()]
    containers = {service: part for service, part in lines}
    if not containers:
        raise StageError("server", "на сервере нет ни одного работающего контейнера")
    digests = (x.partition("  ") for x in facts.pop("files", "").splitlines())
    files = {name.removeprefix("./"): digest for digest, _, name in digests}
    status = root / "host/var/lib/dpkg/status"
    facts["idle_kernels"] = drop_idle_kernels(status, facts.get("kernel", ""))
    server = Server(root, containers, [], facts, files)
    for part in sorted({"host", *containers.values()}):
        try:
            server.components += _read_part(root / part, own)
        except (StageError, OSError, ValueError, IndexError):
            if part in OURS:
                raise
            server.unread.add(part)  # its presence alone is already a finding
    return server


KERNEL_PACKAGE = re.compile(r"^Package: linux-[a-z-]+-(\d+\.\d+\.\d+-\d+)(?:-[a-z]+)?$", re.M)


def drop_idle_kernels(status: Path, running: str) -> str:
    """Leave only the running kernel in the package list: apt keeps the previous one as a spare, and
    a kernel that does not run has no open holes. Returns the versions left out."""
    kept, idle = [], set()
    for block in status.read_text(errors="replace").split("\n\n"):
        m = KERNEL_PACKAGE.search(block)
        if m and not running.startswith(f"{m[1]}-"):
            idle.add(m[1])
        else:
            kept.append(block)
    if idle and not any(KERNEL_PACKAGE.search(block) for block in kept):
        raise StageError("server", f"среди пакетов сервера нет запущенного ядра {running}")
    status.write_text("\n\n".join(kept))
    return ", ".join(sorted(idle))


OURS = {"host", "bot", "funnel", "warp"}


def _read_part(folder: Path, own: set[str]) -> list[Component]:
    part, system = folder.name, distro(folder)
    found: list[Component] = []
    for path in (folder / "var/lib/dpkg/status", *folder.glob("var/lib/dpkg/status.d/*")):
        if path.is_file() and not path.name.endswith(".md5sums"):
            found += dpkg(path.read_text(errors="replace"), system, part)
    for path in (folder / "lib/apk/db/installed", folder / "usr/lib/apk/db/installed"):
        if path.is_file():
            found += apk(path.read_text(errors="replace"), system, part)
    if not found:
        raise StageError("server", f"{part}: список системных пакетов пуст")
    if part == "host":
        return found
    programs = python_metadata(folder, part, own)
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.parent.name == "bin" and not path.is_symlink():
            programs += go_binary(path, part)
    if part in OURS and not programs:
        raise StageError("server", f"{part}: не нашёл в нём ни Python, ни Go")
    return found + programs


def check_not_shrunk(server: Server, before: dict[str, int]) -> dict[str, int]:
    """Counts per part; a list that lost a third since the last good run was read badly."""
    counts: dict[str, int] = {}
    for c in server.components:
        counts[c.part] = counts.get(c.part, 0) + 1
    for part, count in counts.items():
        if count < before.get(part, 0) * 2 / 3:
            raise StageError("server", f"{part}: было {before[part]} пакетов, прочитано {count}")
    write_json(CACHE / "counts.json", counts)
    return counts

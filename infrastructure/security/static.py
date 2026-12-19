"""Checks of a repository's own files: secrets in git, risky Python calls, infrastructure files.

The first run remembers what is there as known; later runs report only what appeared."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path

from .common import CACHE, StageError, git, last_line, run
from .vulns import Finding

SKIP = (".git", ".venv", "node_modules", ".terraform", "__pycache__", "dist", "build", ".scratch")

# Ruff's security rules that point at a real hole often enough to be worth a line.
RUFF_RULES = {
    "S102": ("high", "exec выполняет текст как код"),
    "S202": ("medium", "архив распаковывается без проверки путей"),
    "S301": ("medium", "pickle из чужих данных выполняет код"),
    "S306": ("medium", "mktemp: имя файла можно перехватить"),
    "S307": ("high", "eval выполняет текст как код"),
    "S323": ("high", "проверка сертификата выключена"),
    "S501": ("high", "проверка сертификата выключена"),
    "S502": ("medium", "старый протокол шифрования"),
    "S506": ("medium", "yaml.load без безопасного загрузчика"),
    "S507": ("high", "SSH принимает любой ключ сервера"),
    "S602": ("high", "команда собирается для оболочки"),
    "S604": ("medium", "команда собирается для оболочки"),
    "S605": ("high", "команда собирается для оболочки"),
    "S608": ("medium", "SQL собирается из строк"),
    "S701": ("medium", "шаблон без экранирования"),
}


def is_ancestor(path: Path, old: str, new: str | None) -> bool:
    cmd = ["git", "-C", str(path), "merge-base", "--is-ancestor", old, new or "HEAD"]
    return run(cmd, timeout=30).returncode == 0


def repo_copy(target_id: str, path: Path, ref: str = "HEAD") -> tuple[Path, str | None]:
    """What the repository holds at `ref`, without ignored and unfinished files, and the commit."""
    copy = CACHE / "repos" / target_id
    shutil.rmtree(copy, ignore_errors=True)
    copy.mkdir(parents=True)
    if (path / ".git").exists():
        head = git("rev-parse", ref, repo=path)
        archive = CACHE / "repos" / f"{target_id}.tar"
        git("archive", "--format=tar", "-o", str(archive), head, repo=path, timeout=300)
        with tarfile.open(archive) as tar:
            tar.extractall(copy, filter="data")
        archive.unlink()
        return copy, head
    cmd = [
        "rsync",
        "-a",
        "--max-size=5m",
        *(f"--exclude={x}" for x in SKIP),
        f"{path}/",
        f"{copy}/",
    ]
    done = run(cmd, timeout=300)
    if done.returncode != 0:
        raise StageError("packages", f"папка не скопирована: {last_line(done.stderr)}")
    return copy, None


def _finding(
    target: str, check: str, rule: str, file: str, line: int, severity: str, title: str, text: str
) -> Finding:
    # The line's text, not its number, so that an edit above does not make an old finding new.
    mark = hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()[:10]
    return Finding(
        key=f"{target}|{rule}|{file}|{mark}",
        target=target,
        check=check,
        component=rule,
        ecosystem="file",
        installed="",
        where=[f"{file}:{line}" if line else file],
        severity=severity,
        title=title,
    )


# --- Code ----------------------------------------------------------------------------------


def secrets(target: str, path: Path, since: str | None, branch: str = "HEAD") -> list[Finding]:
    """Trufflehog over the git history, offline; the secret itself never enters a record."""
    if not (path / ".git").exists():
        cmd = ["trufflehog", "filesystem", str(path)]
    else:
        cmd = ["trufflehog", "git", f"file://{path}", "--branch", branch]
        cmd += ["--since-commit", since] if since else []
    done = run([*cmd, "--no-verification", "--no-update", "--json"], timeout=400)
    if done.returncode not in (0, 183):
        raise StageError("code", f"trufflehog: {last_line(done.stderr)}")
    found = []
    for line in done.stdout.splitlines():
        row = json.loads(line) if line.startswith(b"{") else {}
        if "DetectorName" not in row:
            continue
        data = row["SourceMetadata"]["Data"]
        place = data.get("Git") or data.get("Filesystem") or {}
        raw = str(row.get("Raw") or "")
        title = f"Похоже на секрет ({row['DetectorName']}) в истории git"
        file = str(place.get("file", "?")).removeprefix(f"{path}/")
        number = int(place.get("line") or 0)
        found.append(_finding(target, "code", "secret", file, number, "high", title, raw))
    return found


def risky_python(target: str, copy: Path) -> tuple[list[Finding], int]:
    """Ruff's security rules; the second value is how many Python files were read."""
    files = sum(1 for _ in copy.rglob("*.py"))
    if not files:
        return [], 0
    ruff = Path(sys.executable).with_name("ruff")
    cmd = [
        str(ruff) if ruff.exists() else "ruff",
        "check",
        "--isolated",
        "--no-cache",
        "--exit-zero",
    ]
    cmd += ["--select", ",".join(RUFF_RULES), "--output-format", "json", "."]
    done = run(cmd, timeout=300, cwd=copy)
    if done.returncode != 0:
        raise StageError("code", f"ruff: {last_line(done.stderr)}")
    found = []
    for row in json.loads(done.stdout):
        if row["code"] not in RUFF_RULES:
            continue  # a file ruff cannot parse
        severity, title = RUFF_RULES[row["code"]]
        path, line = Path(row["filename"]), row["location"]["row"]
        text = "".join(path.read_text(errors="replace").split("\n")[line - 1 : line])
        file = str(path.resolve().relative_to(copy.resolve()))
        found.append(_finding(target, "code", row["code"], file, line, severity, title, text))
    return found, files


# --- Infrastructure files --------------------------------------------------------------------

Rule = tuple[str, str, str, re.Pattern[str]]
DOCKERFILE: list[Rule] = [
    ("docker-latest", "medium", "образ без версии", re.compile(r"^FROM\s+(?:--\S+\s+)*[\w./-]+(?::latest)?(?:\s+AS\s+\S+)?\s*$", re.I)),
    ("docker-pipe", "high", "скрипт из интернета сразу выполняется", re.compile(r"(?:curl|wget)[^|;&]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b")),
    ("docker-add-url", "medium", "файл из интернета без проверки суммы", re.compile(r"^ADD\s+(?!.*--checksum)https?://", re.I)),
    ("docker-secret", "high", "секрет в образе", re.compile(r"^(?:ENV|ARG)\s+\S*(?:TOKEN|SECRET|PASSWORD|API_KEY)\S*=\S+", re.I)),
]  # fmt: skip
COMPOSE: list[Rule] = [
    ("compose-privileged", "high", "контейнер с полными правами", re.compile(r"^\s*privileged:\s*[\"']?true")),
    ("compose-socket", "high", "контейнер управляет Docker", re.compile(r"/var/run/docker\.sock")),
    ("compose-host", "high", "контейнер в сети сервера", re.compile(r"^\s*(?:network_mode|pid|ipc):\s*[\"']?host")),
    ("compose-cap", "medium", "контейнеру добавлены права", re.compile(r"^\s*cap_add:|^\s*-\s*[\"']?SYS_ADMIN")),
    ("compose-port", "high", "порт открыт наружу", re.compile(r"^\s*-\s*[\"']?(?!127\.0\.0\.1:|\[::1\]:)(?:[\d.]+:)?\d+(?:-\d+)?:\d+(?:-\d+)?(?:/\w+)?[\"']?\s*(?:#.*)?$")),
    ("compose-latest", "medium", "образ без версии", re.compile(r"^\s*image:\s*[\"']?[\w.-]+/[\w./-]+(?::latest)?[\"']?\s*$")),
]  # fmt: skip
TERRAFORM: list[Rule] = [
    ("tf-world", "high", "вход открыт всему интернету", re.compile(r"^\s*(?:source_addresses|cidr_blocks|source_ranges)\s*=.*(?:0\.0\.0\.0/0|::/0)")),
    ("tf-secret", "high", "секрет в файле Terraform", re.compile(r"^\s*(?:token|password|secret\w*|api_key)\s*=\s*\"[^\"$]{12,}\"")),
]  # fmt: skip
WORKFLOW: list[Rule] = [
    ("ci-unpinned", "medium", "чужой шаг CI без точной версии", re.compile(r"^\s*-?\s*uses:\s*(?!\./|actions/|github/|docker://)[^@\s]+@(?![0-9a-f]{40}\b)\S+")),
    ("ci-target", "high", "чужой код получает ключи CI", re.compile(r"^\s*-?\s*pull_request_target\s*:?")),
    ("ci-inject", "high", "чужой текст попадает в команду CI", re.compile(r"\$\{\{\s*github\.(?:event\.(?:issue|comment|pull_request|review)\.(?:title|body)|head_ref)")),
]  # fmt: skip


def _rules(file: Path) -> list[Rule]:
    name = file.name.lower()
    if name.startswith("dockerfile") or name.endswith(".dockerfile"):
        return DOCKERFILE
    if re.fullmatch(r"(?:docker-)?compose[\w.-]*\.ya?ml", name):
        return COMPOSE
    if name.endswith(".tf"):
        return TERRAFORM
    if name.endswith((".yml", ".yaml")) and ".github/workflows" in str(file.parent):
        return WORKFLOW
    return []


def infra(target: str, copy: Path) -> tuple[list[Finding], int]:
    """Line rules over Dockerfiles, compose, Terraform and GitHub workflows."""
    found, files = [], 0
    for path in sorted(p for p in copy.rglob("*") if p.is_file() and _rules(p)):
        files += 1
        name = str(path.relative_to(copy))
        stages: set[str] = set()
        for number, line in _logical_lines(path.read_text(errors="replace")):
            for rule, severity, title, pattern in _rules(path):
                if not pattern.search(line):
                    continue
                if rule == "docker-latest" and _is_stage(line, stages):
                    continue
                found.append(_finding(target, "infra", rule, name, number, severity, title, line))
            if m := re.search(r"^FROM\s.*\sAS\s+(\S+)", line, re.I):
                stages.add(m[1].lower())
    return found, files


def check_canary() -> int:
    """A planted secret, a risky call and an open port must be found; returns how many were planted."""
    with tempfile.TemporaryDirectory(prefix="security-watch-canary-") as folder:
        root = Path(folder)
        # Built here, so that this repository never holds anything that looks like a secret.
        tail = base64.b64encode(hashlib.sha512(b"planted").digest()).decode()
        (root / "a.py").write_text(
            f"TOKEN = 'ghp_{re.sub('[^A-Za-z0-9]', 'x', tail)[:36]}'\neval(TOKEN)\n"
        )
        (root / "compose.yml").write_text("services:\n  a:\n    ports:\n      - 80:80\n")
        who = ["-c", "user.name=audit", "-c", "user.email=audit@localhost"]
        git("init", "-q", "-b", "main", repo=root)
        git("add", "-A", repo=root)
        git(*who, "commit", "-q", "--no-gpg-sign", "-m", "planted", repo=root)
        seen = {f.component for f in secrets("canary", root, None)}
        seen |= {f.component for f in [*risky_python("canary", root)[0], *infra("canary", root)[0]]}
    wanted = {"secret": "секрет", "S307": "опасный вызов", "compose-port": "открытый порт"}
    if missing := [title for rule, title in wanted.items() if rule not in seen]:
        raise StageError("canary", f"не нашёлся подложенный {missing[0]}")
    return len(wanted)


def _is_stage(line: str, stages: set[str]) -> bool:
    m = re.search(r"^FROM\s+(?:--\S+\s+)*(\S+)", line, re.I)
    return bool(m) and m[1].lower() in {*stages, "scratch"}


def _logical_lines(text: str) -> Iterator[tuple[int, str]]:
    """Lines with `\\` continuations joined and whole-line comments dropped."""
    held, start = "", 0
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        start = start or number
        held += line.rstrip("\\") if line.endswith("\\") else line
        if not line.endswith("\\"):
            yield start, held
            held, start = "", 0
    if held:
        yield start, held

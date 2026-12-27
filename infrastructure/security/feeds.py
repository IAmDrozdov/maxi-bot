"""Public databases and news feeds. Whole files are downloaded and matched here, so nothing about
what runs in production leaves this Mac; only PyPI sees package names, as on any install."""

from __future__ import annotations

import csv
import gzip
import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .common import CACHE, UTC, StageError, clip, iso, last_line, now, parse, run

FEEDS = CACHE / "feeds"
STALE, DAYS, YEAR = timedelta(hours=48), timedelta(days=5), timedelta(days=365)
QUIET = timedelta(days=21)  # quiet weeks happen, around New Year above all
OSV = "https://osv-vulnerabilities.storage.googleapis.com/{}/all.zip"
OSV_QUIET = ("Alpine", "Go")  # small databases: a holiday passes without one new entry
KEV = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
EPSS = "https://epss.empiricalsecurity.com/epss_scores-current.csv.gz"
GITHUB_MALWARE = "https://api.github.com/advisories?type=malware&per_page=100&sort=updated"
UBUNTU = "noble"  # the host's release; the audit fails when the host runs another one
USN = f"https://ubuntu.com/security/notices.json?limit=20&release={UBUNTU}"
PYPI = "https://pypi.org/simple/{}/"


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    url: str
    status: str = "ok"
    as_of: str | None = None
    note: str = ""

    def record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "asOf": self.as_of,
            "note": self.note,
        }


NEWS = {
    "bleepingcomputer": ("BleepingComputer", "https://www.bleepingcomputer.com/feed/"),
    "thehackernews": ("The Hacker News", "https://feeds.feedburner.com/TheHackersNews"),
    "oss-security": ("oss-security", "https://seclists.org/rss/oss-sec.rss"),
    "socket": ("Socket", "https://socket.dev/api/blog/feed.atom"),
    "aikido": ("Aikido", "https://www.aikido.dev/blog/rss.xml"),
    "stepsecurity": ("StepSecurity", "https://www.stepsecurity.io/blog/rss.xml"),
    "wiz": ("Wiz", "https://www.wiz.io/feed/rss.xml"),
    "sans": ("SANS ISC", "https://isc.sans.edu/rssfeed_full.xml"),
    "github": ("GitHub Security", "https://github.blog/security/feed/"),
    "pypi": ("PyPI", "https://blog.pypi.org/feed_rss_created.xml"),
    "cisa": ("CISA", "https://www.cisa.gov/cybersecurity-advisories/all.xml"),
    "tailscale": ("Tailscale", "https://tailscale.com/security-bulletins/index.xml"),
}
RELEASES = ("tailscale/tailscale", "yt-dlp/yt-dlp", "windtf/wireproxy", "ViRb3/wgcf")
STATUS_PAGES = {
    "digitalocean": ("DigitalOcean", "https://status.digitalocean.com/api/v2/incidents.json"),
    "openai": ("OpenAI", "https://status.openai.com/api/v2/incidents.json"),
}


# --- Download ------------------------------------------------------------------------------


def fetch(url: str, name: str, *, accept: str = "", timeout: int = 60, max_mb: int = 400) -> Path:
    """Download over HTTPS unless the server says the copy here is current."""
    FEEDS.mkdir(parents=True, exist_ok=True)
    path, etag, tmp = FEEDS / name, FEEDS / f"{name}.etag", FEEDS / f"{name}.part"
    tmp.unlink(missing_ok=True)
    cmd = ["curl", "-sSL", "--compressed", "--proto", "=https", "--proto-redir", "=https"]
    cmd += ["--max-time", str(timeout), "--connect-timeout", "15", "--retry", "2"]
    cmd += ["--max-filesize", str(max_mb * 1024 * 1024), "-A", "security-audit/1.0"]
    cmd += [
        "-o",
        str(tmp),
        "--etag-save",
        f"{etag}.new",
        "-w",
        "%{http_code} %header{last-modified}",
    ]
    if path.exists() and etag.exists():
        cmd += ["--etag-compare", str(etag)]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    done = run([*cmd, url], timeout=timeout * 3 + 60)
    code, _, modified = done.stdout.decode().strip().partition(" ")
    if code == "304" and path.exists():
        return path
    if done.returncode != 0 or code != "200" or not tmp.exists():
        reason = last_line(done.stderr) if done.returncode else f"HTTP {code}"
        raise StageError("feeds", f"{url.split('/')[2]}: {reason}")
    tmp.replace(path)
    new = Path(f"{etag}.new")
    if new.exists() and new.stat().st_size:
        new.replace(etag)
    else:
        etag.unlink(missing_ok=True)
    (FEEDS / f"{name}.modified").write_text(modified)
    return path


def modified_at(name: str) -> str | None:
    """The server's own Last-Modified of a downloaded file."""
    try:
        return iso(parsedate_to_datetime((FEEDS / f"{name}.modified").read_text()))
    except (OSError, ValueError, TypeError):
        return None


def fresh(source: Source, limit: timedelta = STALE) -> Source:
    t = parse(source.as_of)
    if t is None or now() - t > limit:
        when = t.strftime("%d.%m %H:%M") if t else "неизвестно когда"
        raise StageError("feeds", f"{source.title}: база устарела, собрана {when} UTC")
    return source


# --- Databases -----------------------------------------------------------------------------


def osv(ecosystem: str) -> Source:
    """OSV rewrites a file only when an entry changes, so its age alone does not mean a stopped OSV."""
    name = f"osv-{ecosystem}.zip"
    fetch(OSV.format(ecosystem), name, timeout=240)
    source = Source(f"osv-{ecosystem.lower()}", f"OSV {ecosystem}", name, as_of=modified_at(name))
    return fresh(source, QUIET if ecosystem in OSV_QUIET else DAYS)


def check_osv_moves(sources: list[Source]) -> None:
    """Some OSV database changes every few hours; when none did for two days, OSV itself stopped."""
    newest = max((s.as_of or "" for s in sources), default="")
    fresh(Source("osv", "OSV целиком", "", as_of=newest))


def grype_db() -> Source:
    run(["grype", "db", "update", "-q"], timeout=600)  # a failed update shows as an old database
    done = run(["grype", "db", "status", "-o", "json"], timeout=120)
    if done.returncode != 0:
        raise StageError("feeds", f"grype: {last_line(done.stderr)}")
    return fresh(Source("grype", "База grype", "", as_of=json.loads(done.stdout).get("built")))


def kev() -> tuple[Source, set[str]]:
    data = json.loads(fetch(KEV, "kev.json").read_text())
    ids = {x["cveID"] for x in data["vulnerabilities"]}
    if len(ids) < 1000:
        raise StageError("feeds", f"CISA KEV: всего {len(ids)} записей")
    released = parse(data.get("dateReleased"))
    source = Source("kev", "CISA KEV", KEV, as_of=iso(released) if released else None)
    return fresh(source, QUIET), ids


def epss() -> tuple[Source, dict[str, float]]:
    text = gzip.decompress(fetch(EPSS, "epss.csv.gz").read_bytes()).decode()
    head, _, body = text.partition("\n")
    scores = {row["cve"]: float(row["epss"]) for row in csv.DictReader(body.splitlines())}
    if len(scores) < 100_000:
        raise StageError("feeds", f"EPSS: всего {len(scores)} записей")
    m = re.search(r"score_date:([0-9T:.+Z-]+)", head)
    at = parse(m[1].replace("+0000", "+00:00")) if m else None
    return fresh(Source("epss", "EPSS", EPSS, as_of=iso(at) if at else None), DAYS), scores


def github_malware() -> tuple[Source, list[dict[str, Any]]]:
    """The newest advisories of each ecosystem; OSV's copies answer for the older ones."""
    rows = []
    for ecosystem in ("pip", "go", "npm"):
        page = fetch(f"{GITHUB_MALWARE}&ecosystem={ecosystem}", f"github-malware-{ecosystem}.json")
        rows += (found := json.loads(page.read_text()))
        if not found:
            raise StageError("feeds", f"GitHub: список вредоносных пакетов {ecosystem} пуст")
    newest = max(str(x.get("updated_at") or "") for x in rows)
    title = "Вредоносные пакеты GitHub"
    source = fresh(Source("github-malware", title, GITHUB_MALWARE, as_of=newest or None), DAYS)
    return source, [x for x in rows if not x.get("withdrawn_at")]


def ubuntu_notices() -> tuple[Source, list[dict[str, Any]]]:
    """The last 60 notices, about a week; one page holds 20 at most."""
    rows: list[dict[str, Any]] = []
    for offset in (0, 20, 40):
        rows += json.loads(fetch(f"{USN}&offset={offset}", f"usn-{offset}.json").read_text())[
            "notices"
        ]
    newest = max((parse(x["published"]) or now() - YEAR for x in rows), default=None)
    source = Source("usn", "Бюллетени Ubuntu", USN, as_of=iso(newest) if newest else None)
    return fresh(source, timedelta(days=14)), rows


def pypi_project(name: str) -> dict[str, Any]:
    """PyPI's own record of a project: its status, files, upload times and publishers."""
    accept = "application/vnd.pypi.simple.v1+json"
    path = fetch(PYPI.format(quote(name)), f"pypi-{name}.json", accept=accept, timeout=45)
    return json.loads(path.read_text())


def pypi_projects(names: set[str]) -> dict[str, dict[str, Any] | None]:
    """None for a name that PyPI does not have."""

    def one(name: str) -> dict[str, Any] | None:
        try:
            return pypi_project(name)
        except StageError as e:
            if str(e).endswith("HTTP 404"):
                return None
            raise

    with ThreadPoolExecutor(8) as pool:
        return dict(zip(sorted(names), pool.map(one, sorted(names)), strict=True))


# --- News ----------------------------------------------------------------------------------


def _clean(text: str) -> str:
    text = re.sub(r"<!\[CDATA\[|\]\]>", "", text)
    for _ in range(2):  # some feeds escape their markup once more
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def _when(text: str) -> datetime | None:
    text = text.strip()
    try:
        t = datetime.fromisoformat(text) if text[:2] == "20" else parsedate_to_datetime(text)
    except (ValueError, TypeError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _tag(block: str, names: str) -> str:
    m = re.search(rf"<(?:{names})(?:\s[^>]*)?>(.*?)</(?:{names})>", block, re.S)
    return _clean(m[1]) if m else ""


def read_feed(text: str, source: str) -> list[dict[str, Any]]:
    """RSS or Atom without an XML parser: the text is hostile and only five fields matter."""
    items = []
    for block in re.findall(r"<(?:item|entry)[\s>].*?</(?:item|entry)>", text, re.S):
        at = _when(_tag(block, "pubDate|published|updated|dc:date"))
        link = _tag(block, "link") or _clean(
            (re.search(r"<link[^>]*href=[\"']([^\"']+)", block) or ["", ""])[1]
        )
        if not at or not link.startswith("https://"):
            continue
        items.append(
            {
                "url": link[:500],
                "source": source,
                "publishedAt": iso(at),
                "title": clip(_tag(block, "title"), 300),
                "text": _tag(block, "description|summary|content|content:encoded")[:1200],
            }
        )
    return items


def news_feed(name: str) -> tuple[Source, list[dict[str, Any]]]:
    title, url = NEWS[name]
    items = read_feed(fetch(url, f"news-{name}.xml", max_mb=10).read_text(errors="replace"), title)
    if not items:
        raise StageError("news", f"{title}: лента пуста или изменила вид")
    newest = max(x["publishedAt"] for x in items)
    return Source(f"news-{name}", title, url, as_of=newest), items


SECURITY_WORDS = re.compile(
    r"security|vulnerab|\bCVE-|\bGHSA-|malicious|compromis|breach|unauthori[sz]ed|credential|leak",
    re.I,
)


def release_feed(repo: str) -> tuple[Source, list[dict[str, Any]]]:
    """Releases whose notes speak of security; an ordinary release is not news."""
    url = f"https://github.com/{repo}/releases.atom"
    name = "release-" + repo.replace("/", "-").lower() + ".xml"
    rows = read_feed(fetch(url, name, max_mb=10).read_text(errors="replace"), f"Релизы {repo}")
    kept = []
    for row in rows:
        if SECURITY_WORDS.search(row["title"] + " " + row["text"]):
            kept.append({**row, "title": f"{repo} {row['title']}"})
    newest = max((x["publishedAt"] for x in rows), default=None)
    return Source(f"release-{repo}", f"Релизы {repo}", url, as_of=newest), kept


def status_page(name: str) -> tuple[Source, list[dict[str, Any]]]:
    """Security incidents of the services that hold our keys; plain outages are left out."""
    title, url = STATUS_PAGES[name]
    rows = json.loads(fetch(url, f"status-{name}.json").read_text())["incidents"]
    items = []
    for x in rows:
        text = " ".join(str(u.get("body") or "") for u in x.get("incident_updates", []))[:1200]
        if SECURITY_WORDS.search(f"{x['name']} {text}"):
            items.append(
                {
                    "url": str(x.get("shortlink") or url),
                    "source": f"Статус {title}",
                    "publishedAt": iso(parse(x["created_at"])),
                    "title": clip(f"{title}: {x['name']}", 300),
                    "text": text,
                }
            )
    return Source(f"status-{name}", f"Статус {title}", url, as_of=iso()), items

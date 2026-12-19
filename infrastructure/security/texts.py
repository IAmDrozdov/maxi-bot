"""Every text the Owner reads: messages in the bot's chat and the output in bb's Automations tab."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from html import escape
from typing import Any

from owner_bot import BotApiError, bot_api, read_env

from .common import DRY, OUTBOX, StageError, config, iso, log, parse, read_json, stamp, write_json
from .policy import LOCAL, SEVERITY_RU, grouped, rank
from .vulns import SEVERITIES, Finding

MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
MAX_GROUPS = 6


def plural(n: int, one: str, few: str, many: str) -> str:
    tail = n % 100
    if 11 <= tail <= 14:
        return f"{n} {many}"
    return f"{n} {one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many}"


def sentence(text: str) -> str:
    end = "" if text.endswith("…") else "."
    return f"{text[:1].upper()}{text[1:].rstrip('.')}{end}"


def local(t: datetime | str | None) -> datetime | None:
    t = parse(t) if isinstance(t, str) else t
    return t.astimezone(LOCAL) if t else None


def day_and_time(t: datetime | str | None) -> str:
    at = local(t)
    return f"{at.day} {MONTHS[at.month - 1]} в {at:%H:%M}" if at else "неизвестно когда"


def link() -> str:
    """The audit in bb's Automations tab: every run with its findings and fixes."""
    try:
        return str(config().get("panelUrl") or "")
    except StageError:
        return ""  # a broken config.json is itself what the message is about


# --- Sending ---------------------------------------------------------------------------------


def send(text: str, record: dict[str, Any] | None = None) -> None:
    """First line bold; an unsent text waits in the outbox for the next run."""
    sent = _deliver(text)
    if not sent:
        write_json(OUTBOX / f"{stamp()}.json", {"at": iso(), "text": text})
    if record is not None:
        record["messages"].append({"at": iso(), "text": text, "sent": sent})


def _deliver(text: str) -> bool:
    if DRY:
        log.info("would send:\n%s", text)
        return True
    env = read_env("TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID")
    head, _, rest = text.partition("\n")
    body = f"<b>{escape(head)}</b>" + (f"\n{escape(rest)}" if rest else "")
    try:
        bot_api(
            env["TELEGRAM_BOT_TOKEN"],
            "sendMessage",
            chat_id=env["OWNER_TELEGRAM_ID"],
            text=body[:4000],
            parse_mode="HTML",
            link_preview_options=json.dumps({"is_disabled": True}),
        )
    except KeyError as e:
        log.error("no message: %s is not set in .env", e)
        return False
    except BotApiError as e:
        log.error("message not sent: %s", e)
        return False
    return True


def flush_outbox() -> None:
    for path in sorted(OUTBOX.glob("*.json")):
        waiting = read_json(path, {}).get("text")
        if not waiting or _deliver(waiting):
            path.unlink(missing_ok=True)


# --- Findings --------------------------------------------------------------------------------


def holes(group: list[Finding]) -> str:
    worst = max(group, key=rank)
    if len(group) == 1:
        return f"Опасность {SEVERITY_RU[worst.severity]}: {worst.ids[0]}."
    count = plural(len(group), "дыра", "дыры", "дыр")
    return f"{count}, худшая {SEVERITY_RU[worst.severity]}: {worst.ids[0]}."


def finding_lines(group: list[Finding]) -> list[str]:
    f = max(group, key=rank)
    if f.compromised:
        return [f"{f.component} {f.installed}: {f.reason}", f"Где: {', '.join(f.where)}."]
    if f.ecosystem == "file":
        return [f"{f.title}: {f.where[0]} ({f.target})"]
    if f.ecosystem == "live":
        return [f.title]
    fixed = max((x.fixed for x in group if x.fixed), default=None, key=len)
    name = f"{f.component} {f.installed}" + (f" → {fixed}" if fixed else "")
    where = ", ".join(f.where) + (f" ({f.target})" if f.check == "packages" else "")
    used = " Её уже используют в атаках." if any(x.exploited for x in group) else ""
    return [name, f"{holes(group)}{used} Где: {where}. {f.reason}"]


def findings_message(findings: list[Finding]) -> str:
    groups = grouped(findings)
    loud = any(
        f.exploited or f.compromised or f.component == "secret" or f.ecosystem == "live"
        for f in findings
    )
    names = list(
        dict.fromkeys(g[0].component for g in groups if g[0].ecosystem not in ("file", "live"))
    )
    if any(f.ecosystem == "live" for f in findings):
        head = "На сервере изменилось то, чего я не менял"
    elif any(f.component == "secret" for f in findings):
        head = "Похоже, в git попал секрет"
    elif names and all(not f.fixed for f in findings if f.ecosystem not in ("file", "live")):
        head = f"Опасная дыра без исправления: {', '.join(names[:3])}"
    elif names:
        head = f"Нужен ты: {', '.join(names[:3])}"
    else:
        head = "Новое в файлах проекта"
    lines = [f"{'🚨' if loud else '🛡'} {head}"]
    for group in groups[:MAX_GROUPS]:
        lines += ["", *finding_lines(group)]
    if len(groups) > MAX_GROUPS:
        lines += ["", f"И ещё {len(groups) - MAX_GROUPS}."]
    return "\n".join([*lines, *more()])


def more() -> list[str]:
    return ["", f"Подробно: {url}"] if (url := link()) else []


def news_message(items: list[dict[str, Any]]) -> str:
    loud = any(x["kind"] in ("compromised_release", "exploited_in_the_wild") for x in items)
    lines: list[str] = [f"{'🚨' if loud else '🛡'} Новость про то, чем мы пользуемся"]
    for x in items[:MAX_GROUPS]:
        lines += ["", f"{x['component']}: {x['why']}", f"{x['source']}: {x['url']}"]
    lines += ["", "Базы уязвимостей этого пока не подтвердили, сам я ничего не менял."]
    return "\n".join([*lines, *more()])


# --- The run itself --------------------------------------------------------------------------


def failure_message(record: dict[str, Any], count: int) -> str:
    at = local(record["startedAt"])
    good = [
        c["title"].lower() for t in record["targets"] for c in t["checks"] if c["status"] == "ok"
    ]
    lines = [
        f"⚠️ Аудит {at:%H:%M} упал {'три раза' if count == 3 else plural(count, 'раз', 'раза', 'раз')}",
        sentence(record["error"]["message"]),
        f"Проверить успел: {', '.join(good)}." if good else "Проверить не успел ничего.",
        f"Деплой закрыт, пока проверка не пройдёт. Следующая попытка в {next_run():%H:%M}.",
    ]
    return "\n".join([*lines, *more()])


def next_run() -> datetime:
    t = datetime.now(LOCAL)
    noon = t.replace(hour=12, minute=0, second=0, microsecond=0)
    return noon if t < noon else noon.replace(hour=0) + timedelta(days=1)


def headline(findings: list[Finding], news: int, changed: int) -> str:
    """One line for the list of runs."""
    worst = [f for f in findings if f.decision in ("stop", "fix", "message")]
    if any(f.decision == "stop" for f in worst):
        return f"Заражённый пакет в проде: {worst[0].component}. Бот остановлен."
    fixes = sorted({f.component for f in worst if f.decision == "fix"})
    parts = []
    if fixes:
        parts.append(f"Готовлю исправление: {', '.join(fixes[:3])}.")
    if names := sorted({f.component for f in worst if f.decision == "message"}):
        parts.append(f"Опасно, нужна версия или ты: {', '.join(names[:3])}.")
    if not parts:
        parts.append("Опасного нет.")
    if changed:
        parts.append(f"Новых находок: {changed}.")
    if news:
        parts.append(f"Новостей про нас: {news}.")
    return " ".join(parts)


def stdout(record: dict[str, Any], fixes: list[dict[str, Any]]) -> str:
    """What bb's own Automations tab shows under a run: checked, found, fixed, CI/CD."""
    lines = []
    if record["status"] == "failed":
        lines += [f"ПРОВЕРКА УПАЛА: {record['error']['message']}", ""]
    else:
        lines += [record["headline"], ""]
    if record["status"] != "failed":
        lines.append("Прогон настоящий")
    lines += [
        f"  {'✓' if x['status'] == 'ok' else '✗'} {x['title']}: {x['note']}"
        for x in record["proof"]
    ]
    lines += ["", "Проверено"]
    marks = {"ok": "✓", "failed": "✗", "skipped": "–"}
    for target in record["targets"]:
        for check in target["checks"]:
            mark = marks.get(check["status"], "?")
            lines.append(
                f"  {mark} {target['name']}, {check['title'].lower()}: {check['scope'] or 'не проверено'}"
            )
    bad = [s["title"] for s in record["sources"] if s["status"] == "failed"]
    total = len(record["sources"])
    lines.append(
        f"  {'✗' if bad else '✓'} базы и ленты: {total - len(bad)} из {total}"
        + (f", нет: {', '.join(bad)}" if bad else "")
    )
    news = record["news"]
    lines.append(
        f"  новостей за трое суток {news['seen']}, с нашими именами новых {news['aboutUs']}, по делу {news['kept']}"
    )
    shown = [f for f in record["findings"] if f["decision"] != "silent" and f["state"] == "open"]
    lines += ["", f"Найдено: {len(shown)}" if shown else "Найдено: ничего, что требует внимания"]
    for f in sorted(shown, key=lambda f: -SEVERITIES.index(f["severity"]))[:12]:
        version = (
            f" {f['installed']}" + (f" → {f['fixed']}" if f["fixed"] else "")
            if f["installed"]
            else ""
        )
        place = f["where"][0] if f["ecosystem"] == "file" else (f["ids"] or [""])[0]
        lines.append(
            f"  {SEVERITY_RU[f['severity']]}: {f['component']}{version} {place}. {f['reason']}"
        )
    if len(shown) > 12:
        lines.append(f"  … и ещё {len(shown) - 12}")
    if quiet := sum(f["decision"] == "silent" for f in record["findings"]):
        lines.append(f"  тихо: {quiet}, они не опасны или уже были до первой проверки")
    lines += ["", "Починка и CI/CD"]
    lines += [x for fix in fixes for x in fix_lines(fix)] or ["  не понадобились"]
    return "\n".join([*lines, "", f"Прогон {record['id']}"])


STEP_MARK = {
    "ok": "✓",
    "failed": "✗",
    "running": "…",
    "waiting": "⏸",
    "skipped": "–",
    "pending": "·",
}
FIX_STATUS = {
    "preparing": "готовится",
    "awaiting-approval": "ждёт твоего «да»",
    "running": "выкладывается",
    "done": "готово",
    "failed": "не получилось",
    "rolled-back": "откатил",
    "rejected": "ты отказался",
    "blocked": "остановлено условием",
    "expired": "устарело",
}


def fix_lines(fix: dict[str, Any]) -> list[str]:
    steps = " ".join(
        f"{STEP_MARK.get(s['status'], '?')} {s['title'].lower()}" for s in fix["steps"]
    )
    lines = [f"  {fix['title']}: {FIX_STATUS.get(fix['status'], fix['status'])}", f"    {steps}"]
    if commit := fix.get("commit"):
        pushed = "запушен" if commit["pushed"] else "не запушен"
        lines.append(
            f"    коммит {commit['hash']}, {pushed}{'. ' + commit['note'] if commit['note'] else ''}"
        )
    return lines


def weekly_message(
    start: datetime,
    good: int,
    planned: int,
    fixed: list[str],
    waiting: int,
    small: int,
    ask_auto: str,
) -> str:
    end = start + timedelta(days=6)
    month = MONTHS[end.month - 1]
    first = f"{start.day}" if start.month == end.month else f"{start.day} {MONTHS[start.month - 1]}"
    lines = [
        f"🛡 Неделя {first}–{end.day} {month}",
        f"Прогонов {good} из {planned}. Исправлено: {len(fixed)}{', ' + ', '.join(fixed) if fixed else ''}. Ждёт тебя: {waiting}.",
    ]
    if small:
        lines.append(f"Мелких дыр открыто: {small}, они не опасны.")
    if ask_auto:
        lines += ["", ask_auto]
    return "\n".join([*lines, *more()])

"""Tells the Owner when the security audit on the Owner's Mac goes quiet or a fix hangs (ADR-028)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.markdown import html_decoration as html

from shared.config import settings
from shared.obs import get_logger

log = get_logger(__name__)

POLL_S = 30 * 60
QUIET = timedelta(hours=26)  # two missed runs; an ordinary night with a closed Mac stays silent
HANGS = timedelta(minutes=60)


def _folder() -> Path:
    return Path(settings.telegram_db_path).parent


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _age(text: object, now: datetime) -> timedelta | None:
    try:
        return now - datetime.fromisoformat(str(text))
    except (ValueError, TypeError):
        return None


def overdue(mark: dict[str, Any], now: datetime) -> tuple[str, str] | None:
    """What to say about the mark the audit left, with the key that makes it one message."""
    quiet = _age(mark.get("lastGood"), now)
    if quiet and quiet > QUIET:
        when = html.quote(str(mark.get("lastGoodText") or "неизвестно когда"))
        text = (
            f"<b>😴 Аудита нет больше 26 часов</b>\nПоследний хороший был {when}. "
            "Mac спит или проверка не проходит. Открой его и загляни в bb."
        )
        return f"quiet {mark['lastGood']}", text
    fix = mark.get("fix") or {}
    going = _age(fix.get("startedAt"), now)
    if going and going > HANGS:
        title = html.quote(str(fix.get("title", "")))
        text = f"<b>⚠️ Исправление застряло: {title}</b>\nВыкладка идёт дольше часа. Загляни в bb."
        return f"fix {fix['startedAt']}", text
    return None


async def watch_once(bot: Bot, owner: int, now: datetime | None = None) -> bool:
    """One look at the mark; True when a message went out. A restart does not repeat a message."""
    mark = await asyncio.to_thread(_read, _folder() / "security_audit.json")
    found = overdue(mark, now or datetime.now(UTC))
    if found is None:
        return False
    key, text = found
    told = _folder() / "security_audit_told.json"
    if (await asyncio.to_thread(_read, told)).get("key") == key:
        return False
    try:
        await bot.send_message(owner, text)
    except TelegramAPIError as exc:
        log.warning("audit watchdog: could not send, will retry: %s", exc)
        return False
    await asyncio.to_thread(told.write_text, json.dumps({"key": key}))
    return True


async def watch_loop(bot: Bot, owner: int) -> None:
    while True:
        try:
            await watch_once(bot, owner)
        except Exception:
            log.exception("audit watchdog: pass failed; will try again")
        await asyncio.sleep(POLL_S)

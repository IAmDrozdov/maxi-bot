"""Messages to the Owner from this Mac through the Bot API, and the `.env` keys they need."""

from __future__ import annotations

import http.client
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
# Per connect and per read: urllib tries a dead IPv6 route first, up to this long, then IPv4.
HTTP_TIMEOUT_S = 20
NETWORK_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError)


class BotApiError(Exception):
    """A Bot API call failed; the message never contains the URL (it holds the token)."""


def read_env(*keys: str) -> dict[str, str]:
    """The named keys from the repo's `.env`, last one wins, quotes stripped as ssh-gate.sh does."""
    path = REPO_ROOT / ".env"
    found: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key in keys:
                found[key] = re.sub(r"^['\"]|['\"]$", "", value.strip())
    return {k: v for k, v in found.items() if v}


class Redacting(logging.Formatter):
    def __init__(self, secret: str | None) -> None:
        super().__init__("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
        self.secret = secret

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return text.replace(self.secret, "<token>") if self.secret else text


def why(e: BaseException) -> str:
    return str(getattr(e, "reason", None) or e) or type(e).__name__


def bot_api(token: str, method: str, **params: object) -> dict[str, Any]:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            body = json.load(e)  # Telegram explains a refusal in the body
        except NETWORK_ERRORS:
            raise BotApiError(f"{method}: HTTP {e.code}") from None
    except NETWORK_ERRORS as e:
        raise BotApiError(f"{method}: {why(e)}") from None
    if not isinstance(body, dict) or not body.get("ok"):
        description = body.get("description") if isinstance(body, dict) else None
        raise BotApiError(str(description or f"{method}: not ok"))
    return body["result"]

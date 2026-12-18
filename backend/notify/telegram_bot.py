from __future__ import annotations

import logging
import secrets
from typing import Any, Awaitable, Callable

import httpx

from backend.core.config import get_settings

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """Async Telegram alert sender and interactive command handler (/status, /pnl, /pause, /kill)."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        get_status_fn: Callable[[], Awaitable[str]] | None = None,
        get_pnl_fn: Callable[[], Awaitable[str]] | None = None,
        pause_strategy_fn: Callable[[str], Awaitable[str]] | None = None,
        kill_fn: Callable[[], Awaitable[str]] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self._token = bot_token if bot_token is not None else settings.tg_bot_token.get_secret_value()
        self.chat_id = chat_id if chat_id is not None else settings.tg_chat_id
        self.get_status_fn = get_status_fn
        self.get_pnl_fn = get_pnl_fn
        self.pause_strategy_fn = pause_strategy_fn
        self.kill_fn = kill_fn
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(10.0))
        self._pending_kill_code: str | None = None
        self.sent_alerts: list[dict[str, str]] = []

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def send_alert(self, level: str, title: str, message: str) -> bool:
        """Send formatted alert to Telegram (or record locally if token/chat_id not configured)."""
        self.sent_alerts.append({"level": level, "title": title, "message": message})
        if not self._token or not self.chat_id:
            logger.info("[TG-DRYRUN][%s] %s: %s", level, title, message)
            return False

        text = f"[{level}] *{title}*\n{message}"
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        try:
            resp = await self._client.post(
                url,
                json={"chat_id": self.chat_id, "text": text, "parse_mode": "Markdown"},
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            # Never log token or URL containing token
            logger.warning("Failed to send Telegram alert (%s): %s", title, type(exc).__name__)
            return False

    async def handle_command(self, text: str) -> str:
        """Process /status, /pnl, /pause <strategy>, and /kill [code]."""
        parts = text.strip().split()
        if not parts:
            return "Empty command."

        cmd = parts[0].lower()
        if cmd == "/status":
            if self.get_status_fn:
                return await self.get_status_fn()
            return "Status handler not attached."

        if cmd == "/pnl":
            if self.get_pnl_fn:
                return await self.get_pnl_fn()
            return "PnL handler not attached."

        if cmd == "/pause":
            if len(parts) < 2:
                return "Usage: /pause <strategy_id>"
            if self.pause_strategy_fn:
                return await self.pause_strategy_fn(parts[1])
            return f"Paused {parts[1]}"

        if cmd == "/kill":
            if len(parts) == 1:
                self._pending_kill_code = secrets.token_hex(3).upper()
                return (
                    f"CONFIRMATION REQUIRED: Reply `/kill {self._pending_kill_code}` "
                    "to cancel all orders and close all positions."
                )
            code = parts[1].upper()
            if self._pending_kill_code and code == self._pending_kill_code:
                self._pending_kill_code = None
                if self.kill_fn:
                    return await self.kill_fn()
                return "Emergency kill executed."
            return "Invalid confirmation code. Run `/kill` again to generate a new code."

        return f"Unknown command: {cmd}"

"""Telegram Notifier plugin implementation."""

from __future__ import annotations

import asyncio
import html
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from algodesk.api import (
    CheckResult,
    Command,
    DoctorCheck,
    Message,
    NotSupported,
    PluginBase,
    PluginContext,
    PluginManifest,
    Severity,
    resolve_secret_ref,
)

from .client import TelegramClient, scrub_telegram_token
from .config_schema import TelegramNotifierConfig

logger = logging.getLogger("algodesk.plugins.notifiers.telegram")


def html_bold(text: str) -> str:
    """Wrap text in Telegram HTML <b>...</b> after escaping dynamic content."""
    return f"<b>{html.escape(str(text), quote=False)}</b>"


class TelegramNotifierPlugin(PluginBase):
    """Notifier plugin sending alerts and reports via Telegram Bot API."""

    def __init__(
        self,
        manifest: PluginManifest,
        config: Mapping[str, object] | None = None,
        ctx: PluginContext | Any = None,
        *,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(manifest, config or {}, ctx)
        self._cfg = TelegramNotifierConfig.model_validate(self.config)
        self._transport = http_transport
        self._client: TelegramClient | None = None
        self._client_init_attempted = False
        self._init_client()

    def _param(self, name: str, default: Any) -> Any:
        if self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                val = self.ctx.params.get(name)
                return getattr(val, "value", val) if val is not None else default
            except Exception:
                return default
        return default

    def _init_client(self) -> None:
        self._client_init_attempted = True
        try:
            reader = getattr(self.ctx, "secrets", None)
            token = resolve_secret_ref(self._cfg.bot_token, reader)
            chat_id = resolve_secret_ref(self._cfg.chat_id, reader)
            if not token or not str(token).strip() or not chat_id or not str(chat_id).strip():
                self._client = None
                return

            token_str = str(token).strip()
            chat_id_str = str(chat_id).strip()
            scrubber = getattr(self.ctx, "scrubber", None)
            if scrubber is not None and hasattr(scrubber, "register"):
                scrubber.register(token_str)
                scrubber.register(chat_id_str)

            if self._transport is None and (":" not in token_str or " " in token_str):
                logger.debug("Invalid Telegram bot token format; notifications disabled")
                self._client = None
                return

            self._client = TelegramClient(
                bot_token=token_str,
                chat_id=chat_id_str,
                parse_mode=self._cfg.parse_mode,
                queue_max_size=int(self._param("telegram.queue_max_size", 1000)),
                retry_max_attempts=int(self._param("telegram.retry_max_attempts", 3)),
                retry_backoff_base_s=float(self._param("telegram.retry_backoff_base_s", 1.0)),
                retry_jitter_s=float(self._param("telegram.retry_jitter_s", 0.5)),
                rate_limit_messages_per_second=float(
                    self._param("telegram.rate_limit_messages_per_second", 1.0)
                ),
                circuit_breaker_failures=int(self._param("telegram.circuit_breaker_failures", 5)),
                circuit_breaker_reset_seconds=float(
                    self._param("telegram.circuit_breaker_reset_seconds", 60.0)
                ),
                timeout_seconds=float(self._param("telegram.timeout_seconds", 10.0)),
                http_transport=self._transport,
                on_failure=self._record_alert_failed,
            )
        except Exception as exc:
            logger.debug("Could not initialize TelegramClient: %s", exc)
            self._client = None

    def _scrub_text(self, text: str, *, allow: Sequence[str] = ()) -> str:
        out = str(text)
        token = self._client._bot_token if self._client is not None else ""
        out = scrub_telegram_token(out, token)
        scrubber = getattr(self.ctx, "scrubber", None)
        if scrubber is not None and hasattr(scrubber, "scrub"):
            try:
                if allow and hasattr(scrubber, "allow_unmasked"):
                    with scrubber.allow_unmasked(*allow):
                        out = str(scrubber.scrub(out))
                else:
                    out = str(scrubber.scrub(out))
            except Exception:
                pass
        return out

    def _record_alert_failed(self, reason: str) -> None:
        safe_reason = self._scrub_text(reason)
        journal = getattr(self.ctx, "journal", None)
        if journal is not None and hasattr(journal, "append"):
            try:
                journal.append("alert.failed", {"reason": safe_reason})
            except Exception:
                pass

    def send(self, message: Message) -> None:
        """Enqueue message for delivery. Never raises or blocks."""
        try:
            if self._client is None and not self._client_init_attempted:
                self._init_client()
            if self._client is None:
                logger.debug("Telegram client not configured; message ignored: %s", message.title)
                return

            formatted = self._format_message(message)
            self._client.enqueue(formatted)
        except Exception as exc:
            logger.warning("Telegram send failed safely: %s", self._scrub_text(str(exc)))

    def send_sync(self, message: Message) -> tuple[bool, str | None]:
        """Synchronously deliver a message, returning (ok, scrubbed_error). Never raises."""
        try:
            if self._client is None and not self._client_init_attempted:
                self._init_client()
            if self._client is None:
                return False, "Telegram client not configured"
            formatted = self._format_message(message)
            ok, err = self._client.send_direct_with_reason(formatted)
            return ok, (self._scrub_text(err) if err else None)
        except Exception as exc:
            safe_exc = self._scrub_text(str(exc))
            logger.warning("Telegram send_sync failed safely: %s", safe_exc)
            return False, safe_exc

    def stop_polling(self) -> None:
        """Signal the inbound command poller to stop cleanly."""
        self._polling_stopped = True

    def close(self) -> None:
        """Stop inbound polling and close outbound delivery client."""
        self.stop_polling()
        if self._client is not None:
            self._client.close()

    def _record_poll_error(self, kind: str, detail: str) -> None:
        token = self._client._bot_token if self._client is not None else ""
        safe_detail = scrub_telegram_token(detail, token)
        journal = getattr(self.ctx, "journal", None)
        if journal is not None and hasattr(journal, "append"):
            try:
                journal.append(kind, {"detail": safe_detail})
            except Exception:
                pass
        logger.warning("Telegram poll %s: %s", kind, safe_detail)

    def commands(
        self,
        *,
        now_fn: Callable[[], datetime] | None = None,
        max_polls: int | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> AsyncIterator[Command]:
        """Yield inbound Telegram commands via long polling. Raises NotSupported if disabled."""
        if not self.supports("commands"):
            raise NotSupported(
                what="Notifier does not declare 'commands' capability",
                where="TelegramNotifierPlugin.commands",
                fix="Enable capability 'commands = true' in plugin.toml",
            )
        return self._poll_commands(now_fn=now_fn, max_polls=max_polls, sleep_fn=sleep_fn)

    async def _poll_commands(
        self,
        *,
        now_fn: Callable[[], datetime] | None = None,
        max_polls: int | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> AsyncIterator[Command]:
        """Internal async generator polling Telegram getUpdates with backoff."""
        if self._client is None and not self._client_init_attempted:
            self._init_client()
        if self._client is None:
            return

        self._polling_stopped = False
        poll_timeout = int(self._param("control.poll_timeout_seconds", 25))
        http_timeout = float(poll_timeout) + 10.0
        max_age = float(self._param("control.max_command_age_seconds", 120))
        backoff_base = float(self._param("telegram.retry_backoff_base_s", 1.0))
        jitter_s = float(self._param("telegram.retry_jitter_s", 0.5))
        clock_fn = now_fn or (lambda: datetime.now(UTC))
        sleep = sleep_fn or asyncio.sleep

        offset: int | None = None
        seen_ids: set[int] = set()
        failures = 0
        polls = 0
        episode_alerted = False

        while not self._polling_stopped:
            if max_polls is not None and polls >= max_polls:
                break
            polls += 1
            try:
                status_code, updates = await asyncio.to_thread(
                    self._client.poll_updates_raw,
                    offset=offset,
                    timeout=poll_timeout,
                    http_timeout=http_timeout,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                failures += 1
                delay = min(60.0, backoff_base * (2 ** min(failures, 6))) + random.uniform(
                    0.0, jitter_s
                )
                safe_exc = scrub_telegram_token(str(exc), self._client._bot_token)
                reason = f"Telegram poll error ({type(exc).__name__}): {safe_exc}"
                if not episode_alerted:
                    episode_alerted = True
                    self._record_poll_error("control.poll_error", reason)
                    self.send(
                        Message(
                            title="Telegram Poll Error",
                            text=reason,
                            severity="WARNING",
                        )
                    )
                else:
                    logger.warning("Telegram getUpdates error (backoff %.2fs): %s", delay, safe_exc)
                await sleep(delay)
                continue

            if status_code in (401, 409):
                if not episode_alerted:
                    episode_alerted = True
                    reason = (
                        "HTTP 401 unauthorized (check bot token)"
                        if status_code == 401
                        else "HTTP 409 webhook conflict (deleteWebhook required)"
                    )
                    self._record_poll_error("control.poll_error", reason)
                    self.send(
                        Message(
                            title="Telegram Poller Stopped",
                            text=reason,
                            severity="CRITICAL",
                        )
                    )
                break

            if status_code != 200:
                failures += 1
                delay = min(60.0, backoff_base * (2 ** min(failures, 6))) + random.uniform(
                    0.0, jitter_s
                )
                reason = f"Telegram getUpdates HTTP {status_code}"
                if not episode_alerted:
                    episode_alerted = True
                    self._record_poll_error("control.poll_error", reason)
                    self.send(
                        Message(
                            title="Telegram Poll Error",
                            text=reason,
                            severity="WARNING",
                        )
                    )
                else:
                    logger.warning(
                        "Telegram getUpdates HTTP %d (backoff %.2fs)", status_code, delay
                    )
                await sleep(delay)
                continue

            failures = 0
            episode_alerted = False
            now = clock_fn()
            if not updates and not self._polling_stopped and max_polls is None:
                await sleep(0.01)
                continue
            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                if not isinstance(update_id, int):
                    continue
                offset = max(offset or 0, update_id + 1)
                if update_id in seen_ids:
                    continue
                seen_ids.add(update_id)

                msg = update.get("message")
                if not isinstance(msg, dict):
                    continue
                text = msg.get("text")
                chat = msg.get("chat")
                chat_id = str(chat.get("id", "")) if isinstance(chat, dict) else ""
                date_unix = msg.get("date")
                if (
                    not isinstance(text, str)
                    or not chat_id
                    or not isinstance(date_unix, (int, float))
                ):
                    continue

                ts = datetime.fromtimestamp(date_unix, tz=UTC)
                age_s = (now - ts).total_seconds()
                if age_s > max_age:
                    self._record_poll_error(
                        "control.stale_dropped",
                        f"update_id={update_id} age_s={age_s:.1f} > max_age={max_age}",
                    )
                    continue

                yield Command(update_id=update_id, chat_id=chat_id, text=text, ts=ts)

    def _format_message(self, msg: Message) -> str:
        icon = "ℹ️"
        if msg.severity.lower() == "critical":
            icon = "🚨"
        elif msg.severity.lower() == "warning":
            icon = "⚠️"

        allow = tuple(getattr(msg, "allow_unmasked", ()) or ())
        safe_title = self._scrub_text(msg.title) if msg.title else ""
        safe_text = self._scrub_text(msg.text, allow=allow)
        if self._cfg.parse_mode.upper() == "HTML":
            title = f"{icon} {html_bold(safe_title)}\n" if safe_title else ""
            return f"{title}{html.escape(safe_text, quote=False)}"
        title = f"{icon} {safe_title}\n" if safe_title else ""
        return f"{title}{safe_text}"

    def doctor_checks(self) -> Sequence[DoctorCheck]:
        return (
            DoctorCheck(
                id="telegram.reachable",
                severity=Severity.WARNING,
                run=self._check_reachable,
            ),
        )

    def _check_reachable(self) -> CheckResult:
        """Verify reachability and credentials against Bot API getMe endpoint."""
        reader = getattr(self.ctx, "secrets", None)
        try:
            token = resolve_secret_ref(self._cfg.bot_token, reader)
            chat_id = resolve_secret_ref(self._cfg.chat_id, reader)
        except Exception:
            return CheckResult(
                ok=True,
                message=(
                    "Telegram bot token or chat ID not configured in secrets "
                    "(notifications disabled)"
                ),
            )

        token_str = str(token).strip() if token else ""
        chat_id_str = str(chat_id).strip() if chat_id else ""
        if not token_str or not chat_id_str:
            return CheckResult(
                ok=True,
                message="Telegram bot token or chat ID not configured (notifications disabled)",
            )
        if self._transport is None and (":" not in token_str or " " in token_str):
            return CheckResult(
                ok=True,
                message="Telegram bot token or chat ID not configured (notifications disabled)",
            )

        url = f"https://api.telegram.org/bot{token_str}/getMe"
        timeout = float(self._param("telegram.timeout_seconds", 10.0))
        try:
            with httpx.Client(transport=self._transport, timeout=timeout) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    bot_name = data.get("result", {}).get("username", "bot")
                    return CheckResult(
                        ok=True,
                        message=f"Telegram Bot API reachable (@{bot_name})",
                    )
                return CheckResult(
                    ok=False,
                    severity=Severity.WARNING,
                    message=f"Telegram Bot API returned HTTP {resp.status_code}",
                    fix="Verify telegram_bot_token with 'algodesk telegram setup'",
                )
        except Exception as exc:
            return CheckResult(
                ok=False,
                severity=Severity.WARNING,
                message=f"Cannot reach Telegram Bot API: {exc}",
                fix="Check network connectivity or Telegram API availability",
            )

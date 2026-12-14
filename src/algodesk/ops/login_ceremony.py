"""Telegram-driven Zerodha daily login ceremony (M7-2)."""

from __future__ import annotations

import asyncio
import importlib.util
import signal
import sys
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api import ConfigError, Message
from algodesk.journal.kinds import register_event_kind

_IST = ZoneInfo("Asia/Kolkata")
register_event_kind("login.attempt")


class LoginCeremonyState(StrEnum):
    """State machine states for Zerodha remote login ceremony."""

    IDLE = "IDLE"
    LINK_SENT = "LINK_SENT"
    DONE = "DONE"
    FAILED = "FAILED"


def _mask_client_id_default(client_id: str | None) -> str:
    raw = str(client_id or "").strip()
    if not raw:
        return "**"
    if len(raw) <= 2:
        return raw[0] + "*"
    return raw[:2] + ("*" * (len(raw) - 2))


def _extract_api_key(url: str) -> str | None:
    """Extract the api_key query parameter from a Kite login URL, if present."""
    try:
        vals = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("api_key")
        if vals and vals[0]:
            return str(vals[0])
    except Exception:
        pass
    return None


def load_zerodha_auth_flow(rt: Any, p_ctx: Any) -> tuple[Any, Any, Any]:
    """Load ZerodhaAuthFlow, parse_manual_token_input, and mask_client_id via PluginContext."""
    z_dir = Path(rt.root) / "plugins" / "venues" / "zerodha"
    if not (z_dir / "auth.py").is_file():
        raise ConfigError(
            what=f"Zerodha venue plugin files not found under '{z_dir}'",
            where="ops.login_ceremony",
            fix="Ensure plugins/venues/zerodha exists",
        )
    pkg_name = "_algodesk_zerodha_login"
    if pkg_name not in sys.modules:
        pkg_spec = importlib.util.spec_from_file_location(
            pkg_name,
            z_dir / "__init__.py",
            submodule_search_locations=[str(z_dir)],
        )
        if pkg_spec is None or pkg_spec.loader is None:
            raise ConfigError(
                what="Failed to load Zerodha venue package",
                where="ops.login_ceremony",
                fix="Verify plugins/venues/zerodha/__init__.py",
            )
        pkg_mod = importlib.util.module_from_spec(pkg_spec)
        sys.modules[pkg_name] = pkg_mod
        pkg_spec.loader.exec_module(pkg_mod)
    for sub in ("config_schema", "auth"):
        full_name = f"{pkg_name}.{sub}"
        if full_name not in sys.modules:
            sub_spec = importlib.util.spec_from_file_location(full_name, z_dir / f"{sub}.py")
            if sub_spec is None or sub_spec.loader is None:
                raise ConfigError(
                    what=f"Failed to load Zerodha {sub} module",
                    where="ops.login_ceremony",
                    fix=f"Ensure plugins/venues/zerodha/{sub}.py is valid",
                )
            sub_mod = importlib.util.module_from_spec(sub_spec)
            sys.modules[full_name] = sub_mod
            sub_spec.loader.exec_module(sub_mod)

    cfg_cls = sys.modules[f"{pkg_name}.config_schema"].ZerodhaVenueConfig
    auth_cls = sys.modules[f"{pkg_name}.auth"].ZerodhaAuthFlow
    parse_fn = sys.modules[f"{pkg_name}.auth"].parse_manual_token_input
    mask_fn = getattr(sys.modules[f"{pkg_name}.auth"], "mask_client_id", _mask_client_id_default)
    return auth_cls(cfg_cls(), p_ctx), parse_fn, mask_fn


class LoginCeremony:
    """State machine for daily Zerodha Kite login over Telegram."""

    def __init__(
        self,
        *,
        auth_flow: Any,
        parse_manual_fn: Callable[..., str],
        params: Any = None,
        notifier: Any = None,
        journal: Any = None,
        scrubber: Any = None,
        now_fn: Callable[[], datetime] | None = None,
        mask_client_id_fn: Callable[[str | None], str] | None = None,
    ) -> None:
        self._auth = auth_flow
        self._parse_manual = parse_manual_fn
        self._params = params
        self._notifier = notifier
        self._journal = journal
        self._scrubber = scrubber
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._mask_client_id = mask_client_id_fn or _mask_client_id_default

        self._state: LoginCeremonyState = LoginCeremonyState.IDLE
        self._pending_state: str | None = None
        self._expires_at: datetime | None = None
        self._last_start_at: datetime | None = None
        self._last_api_key: str | None = None

    @property
    def state(self) -> LoginCeremonyState:
        """Current ceremony state."""
        return self._state

    @property
    def pending_state(self) -> str | None:
        """Current pending OAuth state token, if any."""
        return self._pending_state

    @property
    def expires_at(self) -> datetime | None:
        """Expiry timestamp of the current login link, if any."""
        return self._expires_at

    @property
    def last_api_key(self) -> str | None:
        """API key embedded in the most recently generated login URL, if any."""
        return self._last_api_key

    def _param_int(self, key: str, default: int) -> int:
        if self._params is None:
            return default
        try:
            raw = self._params.get(key)
            val = getattr(raw, "value", raw)
            return int(val) if val is not None else default
        except Exception:
            return default

    def _scrub(self, text: str) -> str:
        if self._scrubber is not None and hasattr(self._scrubber, "scrub"):
            return str(self._scrubber.scrub(text))
        return text

    def _register_secret(self, value: str | None) -> None:
        if value and self._scrubber is not None and hasattr(self._scrubber, "register"):
            try:
                self._scrubber.register(value)
            except Exception:
                pass

    def _clear_pending(self) -> None:
        self._pending_state = None
        self._expires_at = None

    def _journal_attempt(
        self,
        outcome: str,
        *,
        client_id: str | None = None,
        valid_until: str | None = None,
        reason: str | None = None,
    ) -> None:
        if self._journal is None or not hasattr(self._journal, "append"):
            return
        payload: dict[str, Any] = {
            "outcome": outcome,
            "client_id": self._mask_client_id(client_id) if client_id else "**",
            "valid_until": valid_until,
            "ts": self._now_fn().isoformat(),
        }
        if reason:
            payload["reason"] = self._scrub(reason)
        try:
            self._journal.append("login.attempt", payload)
        except Exception:
            pass

    def start(self, *, force: bool = False) -> str:
        """Start or restart the Zerodha login ceremony (generates a fresh link and state)."""
        storage_mode = self._auth.token_storage_mode()
        if storage_mode == "none":
            self._clear_pending()
            self._state = LoginCeremonyState.FAILED
            self._journal_attempt("refused", reason="token_storage_none")
            return (
                "Cannot start login: zerodha.token_storage is 'none'. "
                'Run: algodesk param set zerodha.token_storage day --reason "<why>"'
            )

        if not force:
            valid_local, existing = self._auth.is_stored_session_valid_locally()
            if valid_local and existing is not None and existing.expires_at is not None:
                exp_ist = existing.expires_at.astimezone(_IST).strftime("%H:%M IST")
                self._state = LoginCeremonyState.DONE
                self._clear_pending()
                return (
                    f"Zerodha: already valid until {exp_ist}. "
                    "Send /login zerodha force to re-login."
                )

        now = self._now_fn()
        cooldown_s = self._param_int("runner.login_cooldown_seconds", 10)
        if self._last_start_at is not None and cooldown_s > 0:
            elapsed = (now - self._last_start_at).total_seconds()
            if elapsed < cooldown_s:
                wait_s = max(1, int(cooldown_s - elapsed + 0.999))
                return f"Please wait {wait_s}s before starting another login."

        self._clear_pending()
        req = self._auth.begin()
        self._last_api_key = _extract_api_key(req.url)
        ttl_min = self._param_int("runner.login_link_ttl_minutes", 10)
        self._pending_state = req.state
        self._expires_at = now + timedelta(minutes=ttl_min)
        self._last_start_at = now
        self._state = LoginCeremonyState.LINK_SENT
        return (
            f"Open this link to log in to Zerodha (expires in {ttl_min}m):\n"
            f"{req.url}\n"
            "Then send: /login zerodha <redirect_url_or_request_token>"
        )

    def submit(self, text: str) -> str:
        """Submit a redirect URL or bare request_token for the pending login attempt."""
        raw = text.strip()
        if not raw:
            return "No request_token in that message. Send /login zerodha to start again."

        if self._state != LoginCeremonyState.LINK_SENT or self._pending_state is None:
            return "No active login attempt. Send /login zerodha to start."

        now = self._now_fn()
        if self._expires_at is not None and now >= self._expires_at:
            self._clear_pending()
            self._state = LoginCeremonyState.FAILED
            self._journal_attempt("expired", reason="link_expired")
            return "Login link expired. Start again with /login zerodha"

        expected_state = self._pending_state
        try:
            req_token = self._parse_manual(raw, expected_state=expected_state)
        except Exception as exc:
            err_msg = str(exc).lower()
            self._clear_pending()
            self._state = LoginCeremonyState.FAILED
            if "state" in err_msg and "mismatch" in err_msg:
                self._journal_attempt("failed", reason="state_mismatch")
                return (
                    "State does not match the current login attempt. "
                    "Start again with /login zerodha"
                )
            self._journal_attempt("failed", reason="missing_request_token")
            return "No request_token found in that text. Start again with /login zerodha"

        self._register_secret(req_token)
        try:
            session = self._auth.complete(req_token, store=True)
        except Exception as exc:
            self._clear_pending()
            self._state = LoginCeremonyState.FAILED
            reason = self._scrub(str(exc))
            self._journal_attempt("failed", reason="broker_refused")
            return f"Zerodha rejected the login ({reason}). Start again with /login zerodha"

        self._register_secret(getattr(session, "token", None))
        self._clear_pending()
        self._state = LoginCeremonyState.DONE
        exp_ist = (
            session.expires_at.astimezone(_IST).strftime("%H:%M IST")
            if getattr(session, "expires_at", None) is not None
            else "06:00 IST"
        )
        masked_id = self._mask_client_id(getattr(session, "user_id", None))
        self._journal_attempt(
            "success",
            client_id=getattr(session, "user_id", None),
            valid_until=exp_ist,
        )
        return f"Zerodha login OK (user {masked_id}), valid until {exp_ist}."

    def cancel(self) -> str:
        """Cancel any pending login attempt."""
        had_pending = self._state == LoginCeremonyState.LINK_SENT or self._pending_state is not None
        self._clear_pending()
        self._state = LoginCeremonyState.IDLE
        if had_pending:
            self._journal_attempt("cancelled")
            return "Login cancelled. Send /login zerodha to start again."
        return "No login attempt in progress."

    def status(self) -> str:
        """Return safe Zerodha token status without secrets or full client IDs."""
        valid_local, existing = self._auth.is_stored_session_valid_locally()
        if valid_local and existing is not None and existing.expires_at is not None:
            exp_ist = existing.expires_at.astimezone(_IST).strftime("%H:%M IST")
            return f"Zerodha: valid until {exp_ist}."
        if self._state == LoginCeremonyState.LINK_SENT and self._expires_at is not None:
            link_exp = self._expires_at.astimezone(_IST).strftime("%H:%M IST")
            return f"Zerodha: not logged in (login link pending until {link_exp})."
        return "Zerodha: not logged in."

    def handle_command(self, args: list[str], _now: datetime | None = None) -> str:
        """Route `/login` subcommands."""
        if not args:
            return "Usage: /login zerodha [force|<url_or_token>] | /login status | /login cancel"
        sub = args[0].lower()
        if sub == "status" and len(args) == 1:
            return self.status()
        if sub == "cancel" and len(args) == 1:
            return self.cancel()
        if sub == "zerodha":
            if len(args) == 1:
                return self.start(force=False)
            if len(args) == 2 and args[1].lower() == "force":
                return self.start(force=True)
            return self.submit(" ".join(args[1:]))
        return "Usage: /login zerodha [force|<url_or_token>] | /login status | /login cancel"


def _format_remaining(seconds: float) -> str:
    """Format remaining wait seconds as e.g. '7m20s' or '30s'."""
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    if mins > 0:
        return f"{mins}m{secs:02d}s"
    return f"{secs}s"


def _confirm_telegram_offset(notifier: Any, next_offset: int) -> None:
    """Confirm processed Telegram update_id so a subsequent poller does not re-read it."""
    if hasattr(notifier, "confirm_offset") and callable(notifier.confirm_offset):
        notifier.confirm_offset(next_offset)
        return
    client = getattr(notifier, "_client", None)
    if client is not None and hasattr(client, "poll_updates_raw"):
        try:
            client.poll_updates_raw(offset=next_offset, timeout=0)
        except Exception:
            pass


async def run_standalone_zerodha_login_async(
    ceremony: LoginCeremony,
    notifier: Any,
    *,
    allowed_chat_id: str,
    timeout_minutes: float | None = None,
    force: bool = False,
    now_fn: Callable[[], datetime] | None = None,
    echo_fn: Callable[[str], None] | None = None,
    status_interval_seconds: float | None = None,
    isatty_fn: Callable[[], bool] | None = None,
) -> int:
    """Run a standalone Telegram poll loop for Zerodha login commands only."""
    clock = now_fn or (lambda: datetime.now(UTC))
    echo = echo_fn or print
    eff_timeout_min = (
        float(timeout_minutes)
        if timeout_minutes is not None
        else float(ceremony._param_int("runner.login_link_ttl_minutes", 10))
    )
    start_msg = ceremony.start(force=force)
    allow_vals = (
        (ceremony.last_api_key,)
        if ceremony.state == LoginCeremonyState.LINK_SENT
        and ceremony.last_api_key
        and ceremony.last_api_key in start_msg
        else ()
    )
    login_msg = Message(
        title="Zerodha Login",
        text=start_msg,
        severity="INFO",
        allow_unmasked=allow_vals,
    )

    if hasattr(notifier, "send_sync") and callable(notifier.send_sync):
        ok, err_reason = notifier.send_sync(login_msg)
        if not ok:
            scrubbed = ceremony._scrub(err_reason or "unknown Telegram delivery error")
            echo(f"ERROR: Failed to send Zerodha login message via Telegram: {scrubbed}")
            echo(
                "FIX: Verify telegram_bot_token, telegram_chat_id, and connectivity "
                "(run: algodesk telegram test)"
            )
            return 1
    else:
        notifier.send(login_msg)

    if ceremony.state == LoginCeremonyState.DONE:
        return 0
    if ceremony.state == LoginCeremonyState.FAILED:
        return 1

    echo(f"Login link sent; waiting up to {eff_timeout_min:g}m for Telegram /login zerodha...")

    deadline = clock() + timedelta(minutes=eff_timeout_min)
    last_update_id: int | None = None
    exit_code = 1
    cancelled_sig: int | None = None
    stop_event = asyncio.Event()

    async def _poll() -> None:
        nonlocal last_update_id, exit_code
        async for cmd in notifier.commands():
            last_update_id = cmd.update_id
            if str(cmd.chat_id) != str(allowed_chat_id):
                continue
            parts = cmd.text.strip().split()
            if not parts or parts[0].lower() != "/login":
                continue
            reply = ceremony.handle_command(parts[1:], cmd.ts)
            reply_allow = (
                (ceremony.last_api_key,)
                if ceremony.state == LoginCeremonyState.LINK_SENT
                and ceremony.last_api_key
                and ceremony.last_api_key in reply
                else ()
            )
            reply_msg = Message(text=reply, severity="INFO", allow_unmasked=reply_allow)
            if hasattr(notifier, "send_sync") and callable(notifier.send_sync):
                notifier.send_sync(reply_msg)
            else:
                notifier.send(reply_msg)
            if ceremony.state == LoginCeremonyState.DONE:
                exit_code = 0
                if hasattr(notifier, "stop_polling"):
                    notifier.stop_polling()
                break
            if clock() >= deadline:
                if hasattr(notifier, "stop_polling"):
                    notifier.stop_polling()
                break

    loop = asyncio.get_running_loop()
    installed_signals: list[int] = []

    def _on_signal(sig_num: int) -> None:
        nonlocal cancelled_sig
        if cancelled_sig is None:
            cancelled_sig = sig_num
        if hasattr(notifier, "stop_polling"):
            try:
                notifier.stop_polling()
            except Exception:
                pass
        stop_event.set()

    sigs: list[signal.Signals] = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sigs.append(signal.SIGHUP)
    for sig in sigs:
        try:
            loop.add_signal_handler(sig, _on_signal, int(sig))
            installed_signals.append(int(sig))
        except (NotImplementedError, ValueError, RuntimeError):
            pass

    status_interval_s = (
        float(status_interval_seconds)
        if status_interval_seconds is not None
        else float(ceremony._param_int("runner.login_status_seconds", 30))
    )
    status_interval_s = max(0.01, status_interval_s)
    next_status_at = clock() + timedelta(seconds=status_interval_s)

    poll_task = asyncio.create_task(_poll())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done: set[asyncio.Task[Any]] = set()
        pending: set[asyncio.Task[Any]] = {poll_task, stop_task}
        while True:
            now = clock()
            rem_total = (deadline - now).total_seconds()
            if rem_total <= 0:
                done = set()
                pending = {t for t in (poll_task, stop_task) if not t.done()}
                break
            if now >= next_status_at:
                echo(f"login: waiting, {_format_remaining(rem_total)} left")
                next_status_at = now + timedelta(seconds=status_interval_s)
            step_timeout = max(0.01, min(rem_total, (next_status_at - now).total_seconds()))
            done, pending = await asyncio.wait(
                {poll_task, stop_task},
                timeout=step_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if done:
                break
            now_after = clock()
            rem_after = (deadline - now_after).total_seconds()
            if rem_after > 0 and now_after >= next_status_at:
                echo(f"login: waiting, {_format_remaining(rem_after)} left")
                next_status_at = now_after + timedelta(seconds=status_interval_s)

        if stop_task in done and cancelled_sig is not None:
            exit_code = 130 if cancelled_sig == int(signal.SIGINT) else 0
        elif not done:
            # Timeout expired
            exit_code = 1
            if hasattr(notifier, "stop_polling"):
                notifier.stop_polling()
        else:
            # poll_task finished normally; propagate any unexpected error
            if poll_task in done and not poll_task.cancelled():
                poll_task.result()
        for t in pending:
            t.cancel()
    except asyncio.CancelledError:
        if cancelled_sig is None:
            cancelled_sig = int(signal.SIGINT)
        exit_code = 130 if cancelled_sig == int(signal.SIGINT) else 0
        if hasattr(notifier, "stop_polling"):
            notifier.stop_polling()
        for t in (poll_task, stop_task):
            if not t.done():
                t.cancel()
    finally:
        for sig_num in installed_signals:
            try:
                loop.remove_signal_handler(signal.Signals(sig_num))
            except Exception:
                pass
        if last_update_id is not None:
            _confirm_telegram_offset(notifier, last_update_id + 1)
        if cancelled_sig is not None:
            if hasattr(signal, "SIGHUP") and cancelled_sig == int(signal.SIGHUP):
                is_tty = isatty_fn() if isatty_fn is not None else sys.stdout.isatty()
                if is_tty:
                    try:
                        echo("login cancelled (terminal closed)")
                    except OSError:
                        pass
            else:
                try:
                    echo("login cancelled")
                except OSError:
                    pass

    return exit_code


def run_standalone_zerodha_login(
    ceremony: LoginCeremony,
    notifier: Any,
    *,
    allowed_chat_id: str,
    timeout_minutes: float | None = None,
    force: bool = False,
    now_fn: Callable[[], datetime] | None = None,
    echo_fn: Callable[[str], None] | None = None,
    status_interval_seconds: float | None = None,
    isatty_fn: Callable[[], bool] | None = None,
) -> int:
    """Synchronous wrapper around run_standalone_zerodha_login_async."""
    try:
        return asyncio.run(
            run_standalone_zerodha_login_async(
                ceremony,
                notifier,
                allowed_chat_id=allowed_chat_id,
                timeout_minutes=timeout_minutes,
                force=force,
                now_fn=now_fn,
                echo_fn=echo_fn,
                status_interval_seconds=status_interval_seconds,
                isatty_fn=isatty_fn,
            )
        )
    except KeyboardInterrupt:
        (echo_fn or print)("login cancelled")
        return 130

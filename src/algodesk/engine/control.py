"""Telegram remote-control command service for paper and live sessions."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from algodesk.api import Command, Message, Mode, SystemClock


@dataclass(slots=True)
class PendingConfirm:
    """Pending /resume confirmation awaiting /confirm."""

    strategy: str | None
    expires_at: datetime


class ControlService:
    """Authorises, rate-limits, executes, and journals inbound Telegram commands."""

    def __init__(
        self,
        *,
        allowed_chat_id: str,
        mode: Mode,
        journal: Any = None,
        risk_state: Any = None,
        kill_switch: Any = None,
        params: Any = None,
        notifier: Any = None,
        status_fn: Callable[[], str] | None = None,
        positions_fn: Callable[[], str] | None = None,
        report_fn: Callable[[], str] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        seq_fn: Callable[[], int] | None = None,
        confirm_seconds: int | None = None,
        max_commands_per_minute: int | None = None,
    ) -> None:
        self._allowed_chat_id = str(allowed_chat_id)
        self._mode = mode
        self._journal = journal
        self._risk_state = risk_state
        self._kill_switch = kill_switch
        self._params = params
        self._notifier = notifier
        self._status_fn = status_fn
        self._positions_fn = positions_fn
        self._report_fn = report_fn
        sys_clock = SystemClock()
        self._now_fn = now_fn or sys_clock.now
        self._seq_fn = seq_fn or (lambda: 0)
        self._confirm_seconds = confirm_seconds
        self._max_per_min = max_commands_per_minute
        self._cmd_times: deque[datetime] = deque()
        self._pending_confirm: PendingConfirm | None = None

    def _param_int(self, name: str, fallback: int) -> int:
        if self._params is None:
            return fallback
        try:
            raw = self._params.get(name)
            return int(getattr(raw, "value", raw))
        except Exception:
            return fallback

    def handle(self, cmd: Command) -> str | None:
        """Process an inbound Command. Returns reply text or None if ignored."""
        if self._mode == Mode.BACKTEST:
            return None
        if str(cmd.chat_id) != self._allowed_chat_id:
            self._append_journal(
                "control.rejected",
                {"update_id": cmd.update_id, "reason": "unauthorized_chat"},
            )
            return None

        now = self._now_fn()
        if self._is_rate_limited(now):
            reply = "Rate limit exceeded. Try again shortly."
            self._reply(reply)
            return reply

        reply = self._cap_reply(self._dispatch(cmd, now))
        self._reply(reply)
        return reply

    def _is_rate_limited(self, now: datetime) -> bool:
        limit = (
            self._max_per_min
            if self._max_per_min is not None
            else self._param_int("control.max_commands_per_minute", 10)
        )
        cutoff = now.timestamp() - 60.0
        while self._cmd_times and self._cmd_times[0].timestamp() < cutoff:
            self._cmd_times.popleft()
        if len(self._cmd_times) >= limit:
            return True
        self._cmd_times.append(now)
        return False

    def _dispatch(self, cmd: Command, now: datetime) -> str:
        parts = cmd.text.strip().split()
        if not parts:
            return self._help_line()
        verb = parts[0].lower()
        args = parts[1:]

        if verb == "/status":
            res = self._status_fn() if self._status_fn else "Status: OK"
        elif verb == "/positions":
            res = self._positions_fn() if self._positions_fn else "Positions: none"
        elif verb == "/report":
            res = self._report_fn() if self._report_fn else "Report: unavailable"
        elif verb == "/pause":
            res = self._cmd_pause(args[0] if args else None, now)
        elif verb == "/resume":
            res = self._cmd_resume(args[0] if args else None, now)
        elif verb == "/confirm":
            res = self._cmd_confirm(now)
        elif verb == "/killswitch" and len(args) == 1 and args[0].lower() == "on":
            res = self._cmd_killswitch_on()
        elif verb == "/param" and args:
            res = self._cmd_param(args, cmd.update_id)
        else:
            return self._help_line()

        self._append_journal(
            "control.command",
            {
                "seq": self._seq_fn(),
                "update_id": cmd.update_id,
                "command": verb,
                "arguments": self._mask_args(args),
                "result": res,
            },
        )
        return res

    def _cmd_pause(self, strategy: str | None, now: datetime) -> str:
        if self._risk_state is None:
            return "RiskState unavailable."
        self._risk_state.pause_scope(strategy, who="telegram", reason="manual pause", now=now)
        scope = strategy or "global"
        return f"Paused entries for {scope} (exits allowed)."

    def _cmd_resume(self, strategy: str | None, now: datetime) -> str:
        confirm_s = (
            self._confirm_seconds
            if self._confirm_seconds is not None
            else self._param_int("control.confirm_seconds", 60)
        )
        self._pending_confirm = PendingConfirm(
            strategy=strategy,
            expires_at=now + timedelta(seconds=confirm_s),
        )
        scope = strategy or "global"
        return f"Send /confirm within {confirm_s}s to resume {scope}."

    def _cmd_confirm(self, now: datetime) -> str:
        pending = self._pending_confirm
        self._pending_confirm = None
        if pending is None:
            return "Nothing pending to confirm."
        if now > pending.expires_at:
            return "Confirmation expired. Send /resume again."
        if self._risk_state is None:
            return "RiskState unavailable."
        cleared = self._risk_state.resume_scope(pending.strategy, who="telegram", now=now)
        scope = pending.strategy or "global"
        if cleared == 0:
            return f"No manual pause active for {scope} (monitor trips require CLI)."
        return f"Resumed manual pause for {scope}."

    def _cmd_killswitch_on(self) -> str:
        if self._kill_switch is None:
            return "KillSwitch unavailable."
        self._kill_switch.activate(reason="telegram")
        return "Kill-switch activated (reason: telegram)."

    def _cmd_param(self, args: list[str], update_id: int) -> str:
        if self._params is None:
            return "ParamRegistry unavailable."
        sub = args[0].lower()
        if sub == "show" and len(args) == 2:
            prefix = args[1]
            spec_names = (
                list(self._params.names())
                if hasattr(self._params, "names")
                else list(getattr(self._params, "_specs", {}).keys())
            )
            matches = [
                f"{k}={getattr(self._params.get(k), 'value', self._params.get(k))}"
                for k in sorted(spec_names)
                if k.startswith(prefix)
            ]
            if not matches:
                return f"No params matching '{prefix}'."
            return "\n".join(matches[:6])
        if sub == "set" and len(args) == 3:
            name, raw_val = args[1], args[2]
            parsed_val = self._parse_param_value(raw_val)
            try:
                direction = self._params.classify_change(name, parsed_val)
            except Exception:
                return f"Unknown or invalid param '{name}'. Use 'algodesk param set' CLI."
            if direction != "tighten":
                return (
                    f"Refused: '{name}' is not a tightening change. Use 'algodesk param set' CLI."
                )
            old_raw = self._params.get(name)
            old_val = getattr(old_raw, "value", old_raw)
            self._params.set(name, parsed_val, by="telegram", reason=f"msg:{update_id}")
            return f"Updated {name}: {old_val} -> {parsed_val}"
        return self._help_line()

    @staticmethod
    def _parse_param_value(raw_val: str) -> Any:
        if raw_val.lower() in ("true", "false"):
            return raw_val.lower() == "true"
        try:
            return int(raw_val)
        except ValueError:
            try:
                return float(raw_val)
            except ValueError:
                return raw_val

    @staticmethod
    def _help_line() -> str:
        return (
            "Commands: /status /positions /report /pause [s] /resume [s] "
            "/confirm /killswitch on /param show|set"
        )

    @staticmethod
    def _mask_args(args: list[str]) -> list[str]:
        return [a if "secret:" not in a else "secret:***" for a in args]

    def _cap_reply(self, text: str) -> str:
        lines = text.splitlines()
        cap = self._param_int("control.reply_max_lines", 6)
        return "\n".join(lines[:cap]) if len(lines) > cap else text

    def _reply(self, text: str) -> None:
        if self._notifier is not None:
            try:
                self._notifier.send(Message(text=text, severity="INFO"))
            except Exception:
                pass

    def _append_journal(self, kind: str, payload: dict[str, Any]) -> None:
        if self._journal is not None:
            try:
                self._journal.append(kind, payload)
            except Exception:
                pass

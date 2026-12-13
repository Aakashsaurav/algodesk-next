"""Owner-only TOML file secrets provider plugin implementation."""

from __future__ import annotations

import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, cast

from algodesk.api import (
    ConfigError,
    Mode,
    PluginBase,
    PluginContext,
    PluginManifest,
    SafetyViolation,
    SecretsProvider,
)

from .config_schema import FileSecretsConfig

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DEFAULT_ORDER_CAPABLE_NAMES = frozenset(
    {
        "zerodha_api_key",
        "zerodha_api_secret",
        "zerodha_access_token",
        "zerodha_access_token_expires",
    }
)


def _escape_toml_string(value: str) -> str:
    """Encode a Python string as a valid TOML basic string."""
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _format_toml_key(key: str) -> str:
    return key if _BARE_KEY_RE.match(key) else _escape_toml_string(key)


def _serialize_toml(data: Mapping[str, str]) -> str:
    lines = [f"{_format_toml_key(k)} = {_escape_toml_string(data[k])}" for k in sorted(data)]
    return ("\n".join(lines) + "\n") if lines else ""


class FileSecretsPlugin(PluginBase, SecretsProvider):
    """Fail-closed secrets provider storing secrets in an owner-only TOML file."""

    def __init__(
        self,
        manifest: PluginManifest,
        config: FileSecretsConfig | Mapping[str, Any] | None = None,
        ctx: PluginContext | None = None,
    ) -> None:
        if isinstance(config, FileSecretsConfig):
            self._cfg = config
            raw_config: Mapping[str, object] = config.model_dump()
        elif isinstance(config, Mapping):
            self._cfg = FileSecretsConfig.model_validate(config)
            raw_config = config
        else:
            self._cfg = FileSecretsConfig()
            raw_config = self._cfg.model_dump()

        if self._cfg.store not in ("main", "live"):
            raise ConfigError(
                what=f"Invalid secrets store '{self._cfg.store}'",
                where="FileSecretsPlugin.__init__",
                fix="Use store='main' or store='live'",
            )
        super().__init__(manifest, raw_config, cast(PluginContext, ctx))
        self._path = self._resolve_path(
            self._cfg.path, "runner.secrets_path", ".algodesk/secrets.toml"
        )
        self._live_path = self._resolve_live_path()

    def __repr__(self) -> str:
        return f"FileSecretsPlugin(path={str(self._path)!r})"

    @property
    def path(self) -> Path:
        """Return the resolved main secrets file path."""
        return self._path

    @property
    def live_path(self) -> Path:
        """Return the resolved live-only secrets file path."""
        return self._live_path

    def _resolve_path(self, explicit: str | None, param_key: str, default_rel: str) -> Path:
        raw_path = explicit
        if not raw_path and self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                p_val = self.ctx.params.get(param_key)
                if p_val is not None and str(p_val).strip():
                    raw_path = str(p_val).strip()
            except Exception:
                pass
        if not raw_path:
            raw_path = default_rel

        p = Path(raw_path)
        if ".." in p.parts:
            raise ConfigError(
                what=f"Secrets path '{raw_path}' contains '..' traversal",
                where="FileSecretsPlugin._resolve_path",
                fix="Use a relative path inside the project without '..'",
            )
        if not p.is_absolute():
            p = Path.cwd() / p
        return p

    def _resolve_live_path(self) -> Path:
        if self._cfg.live_path:
            return self._resolve_path(
                self._cfg.live_path, "runner.live_secrets_path", ".algodesk/secrets_live.toml"
            )
        raw_param: str | None = None
        if self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                p_val = self.ctx.params.get("runner.live_secrets_path")
                if p_val is not None and str(p_val).strip():
                    raw_param = str(p_val).strip()
            except Exception:
                pass
        if self._cfg.path and (raw_param is None or raw_param == ".algodesk/secrets_live.toml"):
            return self._path.with_name("secrets_live.toml")
        return self._resolve_path(None, "runner.live_secrets_path", ".algodesk/secrets_live.toml")

    def _check_parent_security(self, parent: Path) -> None:
        if not parent.exists() and not parent.is_symlink():
            return
        try:
            st_dir = os.lstat(parent)
        except OSError as exc:
            raise ConfigError(
                what=f"Cannot inspect secrets directory '{parent}': {exc}",
                where=str(parent),
                fix=f"Ensure '{parent}' is accessible and owned by the current user",
            ) from exc

        if stat.S_ISLNK(st_dir.st_mode):
            raise ConfigError(
                what=f"Secrets directory '{parent}' must not be a symlink",
                where=str(parent),
                fix=f"Replace symlink '{parent}' with a real directory (chmod 700 {parent})",
            )
        if not stat.S_ISDIR(st_dir.st_mode):
            raise ConfigError(
                what=f"Secrets parent path '{parent}' is not a directory",
                where=str(parent),
                fix=f"Remove '{parent}' and create a directory with chmod 700 {parent}",
            )
        if hasattr(os, "getuid") and st_dir.st_uid != os.getuid():
            raise ConfigError(
                what=(
                    f"Secrets directory '{parent}' is owned by uid {st_dir.st_uid}, "
                    f"expected {os.getuid()}"
                ),
                where=str(parent),
                fix=f"Fix ownership on '{parent}' (chown {os.getuid()} {parent})",
            )
        if (st_dir.st_mode & 0o077) != 0:
            mode_oct = oct(st_dir.st_mode & 0o777)
            raise ConfigError(
                what=(
                    f"Secrets directory '{parent}' has unsafe permissions {mode_oct} "
                    "(readable/writable by group or others)"
                ),
                where=str(parent),
                fix=f"Run: chmod 700 {parent}",
            )

    def _check_file_security(self, path: Path) -> bool:
        """Validate file security; return True if file exists, False if missing."""
        self._check_parent_security(path.parent)
        try:
            st_file = os.lstat(path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ConfigError(
                what=f"Cannot inspect secrets file '{path}': {exc}",
                where=str(path),
                fix=f"Ensure '{path}' is readable only by the owner (chmod 600 {path})",
            ) from exc

        if stat.S_ISLNK(st_file.st_mode):
            raise ConfigError(
                what=f"Secrets file '{path}' must not be a symlink",
                where=str(path),
                fix=f"Remove symlink '{path}' and store secrets in a regular file",
            )
        if not stat.S_ISREG(st_file.st_mode):
            raise ConfigError(
                what=f"Secrets path '{path}' is not a regular file",
                where=str(path),
                fix=f"Remove '{path}' and store secrets in a regular file (chmod 600 {path})",
            )
        if hasattr(os, "getuid") and st_file.st_uid != os.getuid():
            raise ConfigError(
                what=(
                    f"Secrets file '{path}' is owned by uid {st_file.st_uid}, "
                    f"expected {os.getuid()}"
                ),
                where=str(path),
                fix=f"Fix ownership on '{path}' (chown {os.getuid()} {path})",
            )
        if (st_file.st_mode & 0o077) != 0:
            mode_oct = oct(st_file.st_mode & 0o777)
            raise ConfigError(
                what=(
                    f"Secrets file '{path}' has unsafe permissions {mode_oct} "
                    "(accessible by group or others)"
                ),
                where=str(path),
                fix=f"Run: chmod 600 {path}",
            )
        return True

    def _load_store(self, path: Path | None = None) -> dict[str, str]:
        target = path if path is not None else self._path
        if not self._check_file_security(target):
            return {}
        try:
            raw_bytes = target.read_bytes()
            parsed = tomllib.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise ConfigError(
                what=f"Corrupt or unreadable secrets file '{target}': {type(exc).__name__}",
                where=str(target),
                fix=f"Fix or recreate valid TOML in '{target}' with mode 600",
            ) from exc

        if not isinstance(parsed, dict):
            raise ConfigError(
                what=f"Invalid secrets file structure in '{target}'",
                where=str(target),
                fix=f"Recreate '{target}' as a flat key = \"value\" TOML file",
            )

        out: dict[str, str] = {}
        for k, v in parsed.items():
            if not isinstance(v, str):
                raise ConfigError(
                    what=f"Invalid value type for secret '{k}' in '{target}' (expected string)",
                    where=str(target),
                    fix=f"Ensure all entries in '{target}' are string values",
                )
            out[str(k)] = v
        return out

    def _write_store(self, data: Mapping[str, str], path: Path | None = None) -> None:
        target = path if path is not None else self._path
        parent = target.parent
        self._check_parent_security(parent)
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        self._check_parent_security(parent)

        payload = _serialize_toml(data).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".secrets.", suffix=".tmp", dir=str(parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload)
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _register_scrubber(self, value: str) -> None:
        if self.ctx is not None and getattr(self.ctx, "scrubber", None) is not None and value:
            try:
                self.ctx.scrubber.register(value)
            except Exception:
                pass

    def _order_capable_names(self) -> frozenset[str]:
        if self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                raw = self.ctx.params.get("secrets.order_capable_names")
                if raw is not None and str(raw).strip():
                    return frozenset(n.strip() for n in str(raw).split(",") if n.strip())
            except Exception:
                pass
        return _DEFAULT_ORDER_CAPABLE_NAMES

    def _is_live_authorized(self) -> bool:
        if self._cfg.allow_live_secrets or bool(self._cfg.operator_tool):
            return True
        if self.ctx is not None and getattr(self.ctx, "mode", None) == Mode.LIVE:
            return True
        return False

    def _journal_operator_access(self, name: str, op: str) -> None:
        if not self._cfg.operator_tool:
            return
        mode_obj = getattr(self.ctx, "mode", None) if self.ctx is not None else None
        if mode_obj == Mode.LIVE:
            return
        journal = getattr(self.ctx, "journal", None) if self.ctx is not None else None
        if journal is not None and hasattr(journal, "append"):
            try:
                journal.append(
                    "secrets.operator_access",
                    {"command": self._cfg.operator_tool, "name": name, "op": op},
                )
            except Exception:
                pass

    def _refuse_live_secret(self, name: str, op: str) -> NoReturn:
        mode_obj = getattr(self.ctx, "mode", None) if self.ctx is not None else None
        mode_str = str(getattr(mode_obj, "value", mode_obj) or "unknown")
        journal = getattr(self.ctx, "journal", None) if self.ctx is not None else None
        if journal is not None and hasattr(journal, "append"):
            try:
                journal.append("secrets.refused", {"name": name, "op": op, "mode": mode_str})
            except Exception:
                pass
        raise SafetyViolation(
            what=(
                f"Order-capable secret '{name}' is restricted to live mode (blocked in {mode_str})"
            ),
            where=f"FileSecretsPlugin.{op}",
            fix=f"Run in live mode or use 'algodesk secrets set --store live {name}'",
        )

    def _target_for_name(self, name: str, op: str) -> tuple[Path, bool]:
        """Return (store_path, is_live_store) after enforcing live-only access."""
        is_order_capable = name in self._order_capable_names()
        use_live = is_order_capable or self._cfg.store == "live"
        if use_live and not self._is_live_authorized():
            self._refuse_live_secret(name, op)
        if use_live:
            self._journal_operator_access(name, op)
        return (self._live_path if use_live else self._path), use_live

    def get(self, name: str) -> str:
        """Retrieve a secret value by name from the owner-only TOML store."""
        self.require("read")
        target, is_live = self._target_for_name(name, "get")
        store = self._load_store(target)
        if name not in store:
            fix_cmd = (
                f"algodesk secrets set --store live {name}"
                if is_live
                else f"algodesk secrets set {name}"
            )
            raise ConfigError(
                what=f"Secret '{name}' not found in '{target}'",
                where=f"secret:{name}",
                fix=f"Store the secret using '{fix_cmd}'",
            )
        val = store[name]
        self._register_scrubber(val)
        return val

    def set(self, name: str, value: str) -> None:
        """Store a secret value atomically in the owner-only TOML store."""
        self.require("write")
        if not name or not isinstance(name, str):
            raise ConfigError(
                what="Secret name must be a non-empty string",
                where="FileSecretsPlugin.set",
                fix="Provide a valid secret name",
            )
        target, _ = self._target_for_name(name, "set")
        store = self._load_store(target)
        store[name] = str(value)
        self._write_store(store, target)
        self._register_scrubber(str(value))

    def delete(self, name: str) -> None:
        """Delete a secret by name from the owner-only TOML store."""
        self.require("delete")
        target, _ = self._target_for_name(name, "delete")
        store = self._load_store(target)
        if name in store:
            del store[name]
            self._write_store(store, target)

    def names(self) -> Sequence[str]:
        """Return sorted secret names stored in the file (values never returned)."""
        self.require("read")
        if self._cfg.store == "live":
            if not self._is_live_authorized():
                self._refuse_live_secret("*", "names")
            self._journal_operator_access("*", "names")
            return sorted(self._load_store(self._live_path).keys())
        order_capable = self._order_capable_names()
        main_keys = {k for k in self._load_store(self._path).keys() if k not in order_capable}
        if self._is_live_authorized():
            self._journal_operator_access("*", "names")
            live_keys = set(self._load_store(self._live_path).keys())
            return sorted(main_keys | live_keys)
        return sorted(main_keys)

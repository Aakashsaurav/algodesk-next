"""Owner-only TOML file secrets provider plugin implementation."""

from __future__ import annotations

import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from algodesk.api import (
    ConfigError,
    PluginBase,
    PluginContext,
    PluginManifest,
    SecretsProvider,
)

from .config_schema import FileSecretsConfig

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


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

        super().__init__(manifest, raw_config, cast(PluginContext, ctx))
        self._path = self._resolve_path()

    def __repr__(self) -> str:
        return f"FileSecretsPlugin(path={str(self._path)!r})"

    @property
    def path(self) -> Path:
        """Return the resolved secrets file path."""
        return self._path

    def _resolve_path(self) -> Path:
        raw_path = self._cfg.path
        if not raw_path and self.ctx is not None and getattr(self.ctx, "params", None) is not None:
            try:
                p_val = self.ctx.params.get("runner.secrets_path")
                if p_val is not None and str(p_val).strip():
                    raw_path = str(p_val).strip()
            except Exception:
                pass
        if not raw_path:
            raw_path = ".algodesk/secrets.toml"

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
                what=f"Secrets directory '{parent}' is owned by uid {st_dir.st_uid}, expected {os.getuid()}",
                where=str(parent),
                fix=f"Fix ownership on '{parent}' (chown {os.getuid()} {parent})",
            )
        if (st_dir.st_mode & 0o077) != 0:
            mode_oct = oct(st_dir.st_mode & 0o777)
            raise ConfigError(
                what=f"Secrets directory '{parent}' has unsafe permissions {mode_oct} (readable/writable by group or others)",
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
                what=f"Secrets file '{path}' is owned by uid {st_file.st_uid}, expected {os.getuid()}",
                where=str(path),
                fix=f"Fix ownership on '{path}' (chown {os.getuid()} {path})",
            )
        if (st_file.st_mode & 0o077) != 0:
            mode_oct = oct(st_file.st_mode & 0o777)
            raise ConfigError(
                what=f"Secrets file '{path}' has unsafe permissions {mode_oct} (accessible by group or others)",
                where=str(path),
                fix=f"Run: chmod 600 {path}",
            )
        return True

    def _load_store(self) -> dict[str, str]:
        if not self._check_file_security(self._path):
            return {}
        try:
            raw_bytes = self._path.read_bytes()
            parsed = tomllib.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise ConfigError(
                what=f"Corrupt or unreadable secrets file '{self._path}': {type(exc).__name__}",
                where=str(self._path),
                fix=f"Fix or recreate valid TOML in '{self._path}' with mode 600",
            ) from exc

        if not isinstance(parsed, dict):
            raise ConfigError(
                what=f"Invalid secrets file structure in '{self._path}'",
                where=str(self._path),
                fix=f"Recreate '{self._path}' as a flat key = \"value\" TOML file",
            )

        out: dict[str, str] = {}
        for k, v in parsed.items():
            if not isinstance(v, str):
                raise ConfigError(
                    what=f"Invalid value type for secret '{k}' in '{self._path}' (expected string)",
                    where=str(self._path),
                    fix=f"Ensure all entries in '{self._path}' are string values",
                )
            out[str(k)] = v
        return out

    def _write_store(self, data: Mapping[str, str]) -> None:
        parent = self._path.parent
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
            os.replace(tmp_path, self._path)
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

    def get(self, name: str) -> str:
        """Retrieve a secret value by name from the owner-only TOML store."""
        self.require("read")
        store = self._load_store()
        if name not in store:
            raise ConfigError(
                what=f"Secret '{name}' not found in '{self._path}'",
                where=f"secret:{name}",
                fix=f"Store the secret using 'algodesk secrets set {name}'",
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
        store = self._load_store()
        store[name] = str(value)
        self._write_store(store)
        self._register_scrubber(str(value))

    def delete(self, name: str) -> None:
        """Delete a secret by name from the owner-only TOML store."""
        self.require("delete")
        store = self._load_store()
        if name in store:
            del store[name]
            self._write_store(store)

    def names(self) -> Sequence[str]:
        """Return sorted secret names stored in the file (values never returned)."""
        self.require("read")
        store = self._load_store()
        return sorted(store.keys())

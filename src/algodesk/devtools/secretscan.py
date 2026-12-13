"""Secret token and credential scanner (INV-9, NFR-14)."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from algodesk.api.checks import CheckResult, DoctorCheck, Severity

_DEFAULT_EXCLUDED_DIRS = {
    ".git",
    ".venv",
    ".local",
    "data",
    "logs",
    "results",
    "_workbench",
    ".agents",
    "__pycache__",
}
_DEFAULT_LOCK_PATTERNS = {"*.lock", "uv.lock", "poetry.lock", "package-lock.json", "Cargo.lock"}


@dataclass(frozen=True)
class SecretFinding:
    """An individual secret scan finding without sensitive values."""

    path: str
    line: int
    rule: str
    message: str

    def format(self) -> str:
        return f"{self.path}:{self.line} {self.rule} {self.message}"


@dataclass(frozen=True)
class SecretScanConfig:
    """Rules and exclusions loaded from config/secretscan.toml."""

    private_key_re: re.Pattern[str]
    cloud_access_key_re: re.Pattern[str]
    github_token_re: re.Pattern[str]
    telegram_token_re: re.Pattern[str]
    quoted_secret_re: re.Pattern[str]
    placeholder_keywords: tuple[str, ...]
    excluded_dirs: set[str]
    lock_patterns: set[str]


@dataclass(frozen=True)
class SecretScanReport:
    """Overall report from secret scanning."""

    scanned: int
    findings: list[SecretFinding]
    exit_code: int
    skipped_store_names: int | None = None


def load_secretscan_config(root: Path) -> SecretScanConfig:
    """Load patterns and exclusions from config/secretscan.toml."""
    cfg_file = root / "config" / "secretscan.toml"
    pk_str = r"-----BEGIN (?:[A-Z0-9_-]+ )?PRIVATE KEY-----"
    ak_str = r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    gh_str = r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[0-9a-zA-Z]{36}|github_pat_[0-9a-zA-Z_]{22,})\b"
    tg_str = r"\b\d{8,10}:[a-zA-Z0-9_-]{35}\b"
    qs_str = (
        r"(?i)\b(token|secret|password|passwd|api_key|apikey|credential)\b\s*[:=]\s*[\"']"
        r"([^\"']{16,})[\"']"
    )
    ph_keys = (
        "placeholder",
        "example",
        "dummy",
        "sample",
        "changeme",
        "your_",
        "default",
        "xxxx",
        "<",
        ">",
        "env:",
        "secret:",
        "fake-secret",
    )
    ex_dirs = set(_DEFAULT_EXCLUDED_DIRS)
    lock_pats = set(_DEFAULT_LOCK_PATTERNS)

    if cfg_file.is_file():
        try:
            data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            pats = data.get("patterns", {})
            pk_str = pats.get("private_key", pk_str)
            ak_str = pats.get("cloud_access_key", ak_str)
            gh_str = pats.get("github_token", gh_str)
            tg_str = pats.get("telegram_token", tg_str)
            qs_str = pats.get("quoted_secret_regex", qs_str)
            ph = data.get("placeholders", {})
            if "keywords" in ph:
                ph_keys = tuple(ph["keywords"])
            ex = data.get("exclusions", {})
            if "directories" in ex:
                ex_dirs = set(ex["directories"])
            if "file_patterns" in ex:
                lock_pats = set(ex["file_patterns"])
        except Exception:
            pass

    return SecretScanConfig(
        private_key_re=re.compile(pk_str),
        cloud_access_key_re=re.compile(ak_str),
        github_token_re=re.compile(gh_str),
        telegram_token_re=re.compile(tg_str),
        quoted_secret_re=re.compile(qs_str),
        placeholder_keywords=ph_keys,
        excluded_dirs=ex_dirs,
        lock_patterns=lock_pats,
    )


def load_secretscan_allow(root: Path) -> dict[str, str]:
    """Load config/secretscan_allow.toml mapping allowed paths to reasons."""
    allow_file = root / "config" / "secretscan_allow.toml"
    res: dict[str, str] = {}
    if not allow_file.is_file():
        return res
    try:
        data = tomllib.loads(allow_file.read_text(encoding="utf-8"))
        for entry in data.get("allow", []):
            path_val = str(entry.get("path", "")).strip()
            reason = str(entry.get("reason", "")).strip()
            if path_val and reason:
                res[path_val] = reason
    except Exception:
        pass
    return res


def _is_lock_or_binary_file(p: Path, lock_patterns: set[str]) -> bool:
    name = p.name
    if any(p.match(pat) for pat in lock_patterns) or name.endswith(".lock"):
        return True
    try:
        with open(p, "rb") as f:
            chunk = f.read(8192)
            if b"\x00" in chunk:
                return True
    except OSError:
        return True
    return False


def _is_placeholder_or_secret_ref(val: str, keywords: tuple[str, ...]) -> bool:
    if val.startswith("secret:"):
        return True
    val_lower = val.lower()
    if any(k.lower() in val_lower for k in keywords):
        return True
    if len(set(val)) <= 2:
        return True
    if val.isupper() and "_" in val:
        return True
    return False


def _scan_line_for_secrets(
    rel: str, line_idx: int, line: str, cfg: SecretScanConfig
) -> list[SecretFinding]:
    findings: list[SecretFinding] = []
    if "# fake-secret" in line or "#fake-secret" in line:
        return findings

    if cfg.private_key_re.search(line):
        findings.append(
            SecretFinding(
                path=rel,
                line=line_idx,
                rule="secrets.private_key",
                message="Private key block detected",
            )
        )

    if cfg.cloud_access_key_re.search(line):
        findings.append(
            SecretFinding(
                path=rel,
                line=line_idx,
                rule="secrets.cloud_access_key",
                message="Cloud access key ID detected",
            )
        )

    if cfg.github_token_re.search(line):
        findings.append(
            SecretFinding(
                path=rel,
                line=line_idx,
                rule="secrets.github_token",
                message="GitHub token pattern detected",
            )
        )

    if cfg.telegram_token_re.search(line):
        findings.append(
            SecretFinding(
                path=rel,
                line=line_idx,
                rule="secrets.telegram_token",
                message="Telegram bot token pattern detected",
            )
        )

    for m in cfg.quoted_secret_re.finditer(line):
        val = m.group(2)
        if not _is_placeholder_or_secret_ref(val, cfg.placeholder_keywords):
            findings.append(
                SecretFinding(
                    path=rel,
                    line=line_idx,
                    rule="secrets.quoted_secret",
                    message="Quoted secret token assigned to credential key",
                )
            )
    return findings


def gather_files_to_scan(root: Path, cfg: SecretScanConfig) -> list[Path]:
    """Gather all project files outside excluded dirs and lock files."""
    files: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in cfg.excluded_dirs for part in rel_parts):
            continue
        if _is_lock_or_binary_file(p, cfg.lock_patterns):
            continue
        files.append(p)
    return sorted(files)


def _resolve_store_path(
    root: Path,
    runtime: Any | None = None,
    *,
    param_key: str = "runner.secrets_path",
    default_rel: str = ".algodesk/secrets.toml",
) -> Path:
    """Resolve a secrets store path relative to project root."""
    raw_path: str | None = None
    params = getattr(runtime, "params", None) if runtime is not None else None
    if params is not None:
        try:
            val = params.get(param_key)
            if val is not None and str(val).strip():
                raw_path = str(val).strip()
        except Exception:
            pass
    if raw_path is None:
        runner_toml = root / "config" / "params" / "runner.toml"
        if runner_toml.is_file():
            try:
                data = tomllib.loads(runner_toml.read_text(encoding="utf-8"))
                for entry in data.get("param", []):
                    if entry.get("name") == param_key and entry.get("default"):
                        raw_path = str(entry["default"]).strip()
                        break
            except Exception:
                pass
    p = Path(raw_path or default_rel)
    return p if p.is_absolute() else (root / p)


def _resolve_secrets_store_path(root: Path, runtime: Any | None = None) -> Path:
    """Resolve the active profile's runner.secrets_path relative to project root."""
    return _resolve_store_path(
        root, runtime, param_key="runner.secrets_path", default_rel=".algodesk/secrets.toml"
    )


def _is_inside_project(root: Path, target: Path) -> bool:
    """Return True if target's lexical path is inside root."""
    try:
        Path(os.path.abspath(target)).relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _is_gitignored(root: Path, target: Path) -> bool:
    """Return True if target is covered by .gitignore (via git check-ignore or .gitignore rules)."""
    try:
        rel_posix = Path(os.path.abspath(target)).relative_to(root.resolve()).as_posix()
    except ValueError:
        return False

    if (root / ".git").exists() and shutil.which("git"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "check-ignore", "-q", rel_posix],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode in (0, 1):
                return proc.returncode == 0
        except Exception:
            pass

    gi_file = root / ".gitignore"
    if not gi_file.is_file():
        return False
    try:
        lines = gi_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False

    ignored = False
    rel_parts = Path(rel_posix).parts
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pat = line[1:].strip() if negated else line
        pat_clean = pat.strip("/")
        if not pat_clean:
            continue
        matched = (
            rel_posix == pat_clean
            or rel_posix.startswith(pat_clean + "/")
            or any(part == pat_clean for part in rel_parts[:-1])
            or fnmatch.fnmatch(rel_posix, pat_clean)
            or fnmatch.fnmatch(target.name, pat_clean)
        )
        if matched:
            ignored = not negated
    return ignored


def _should_skip_secrets_store(
    root: Path, store_path: Path, runtime: Any | None = None
) -> tuple[bool, int]:
    """Return (True, key_count) only when the single secrets store meets all safety checks."""
    if not _is_inside_project(root, store_path):
        return False, 0
    uid = os.getuid() if hasattr(os, "getuid") else None
    parent = store_path.parent
    try:
        st_dir = os.lstat(parent)
    except OSError:
        return False, 0
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        return False, 0
    if uid is not None and st_dir.st_uid != uid:
        return False, 0
    if (st_dir.st_mode & 0o077) != 0:
        return False, 0
    try:
        st = os.lstat(store_path)
    except OSError:
        return False, 0
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False, 0
    if (st.st_mode & 0o777) != 0o600:
        return False, 0
    if uid is not None and st.st_uid != uid:
        return False, 0
    if not _is_gitignored(root, store_path):
        return False, 0

    try:
        data = tomllib.loads(store_path.read_text(encoding="utf-8"))
        count = len(data) if isinstance(data, dict) else 0
    except Exception:
        count = 0
    return True, count


def run_secretscan(root: Path, *, runtime: Any | None = None) -> SecretScanReport:
    """Scan project files for raw secrets and exposed credentials."""
    cfg = load_secretscan_config(root)
    allow_map = load_secretscan_allow(root)
    files = gather_files_to_scan(root, cfg)
    store_path = _resolve_secrets_store_path(root, runtime)
    skip_store, skip_count = _should_skip_secrets_store(root, store_path, runtime)
    store_abs = os.path.abspath(store_path)

    live_store_path = _resolve_store_path(
        root,
        runtime,
        param_key="runner.live_secrets_path",
        default_rel=".algodesk/secrets_live.toml",
    )
    skip_live, skip_live_count = _should_skip_secrets_store(root, live_store_path, runtime)
    live_store_abs = os.path.abspath(live_store_path)

    skipped_store_names: int | None = None
    findings: list[SecretFinding] = []
    scanned_count = 0

    for f in files:
        f_abs = os.path.abspath(f)
        if skip_store and f_abs == store_abs:
            skipped_store_names = (skipped_store_names or 0) + skip_count
            continue
        if skip_live and f_abs == live_store_abs:
            skipped_store_names = (skipped_store_names or 0) + skip_live_count
            continue
        rel = f.relative_to(root).as_posix()
        if rel in allow_map or any(rel.endswith(al) for al in allow_map):
            continue
        scanned_count += 1
        try:
            content = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        for line_idx, line in enumerate(content.splitlines(), start=1):
            line_findings = _scan_line_for_secrets(rel, line_idx, line, cfg)
            findings.extend(line_findings)

    exit_code = 1 if findings else 0
    return SecretScanReport(
        scanned=scanned_count,
        findings=findings,
        exit_code=exit_code,
        skipped_store_names=skipped_store_names,
    )


def format_secretscan_text(report: SecretScanReport) -> str:
    """Format secret scan output. Never prints the secret value."""
    first_line = f"SECRETS: {report.scanned} files scanned, {len(report.findings)} findings"
    lines = [first_line]
    if report.skipped_store_names is not None:
        lines.append(f"secrets store: skipped (owner-only, {report.skipped_store_names} names)")
    for finding in report.findings:
        lines.append(finding.format())
    return "\n".join(lines)


def format_secretscan_json(report: SecretScanReport) -> str:
    """Format secret scan output as JSON without secret values."""
    data = {
        "summary": {
            "scanned": report.scanned,
            "findings": len(report.findings),
            "exit_code": report.exit_code,
        },
        "findings": [asdict(f) for f in report.findings],
    }
    return json.dumps(data, indent=2)


def make_secretscan_check(runtime: Any) -> DoctorCheck:
    """Create doctor diagnostic check for secrets (Severity.CRITICAL)."""
    root = Path(runtime.root)

    def check() -> CheckResult:
        rep = run_secretscan(root, runtime=runtime)
        if rep.findings:
            fix_msg = (
                "Remove exposed secrets (or ensure runner secrets store is mode 600, "
                "owner-only, non-symlink, and gitignored); "
                "use secret:<name> references or allow-list with reason"
            )
            return CheckResult(
                ok=False,
                severity=Severity.CRITICAL,
                message=f"Secret scan found {len(rep.findings)} exposed credential(s)",
                fix=fix_msg,
            )
        msg = f"No secrets found ({rep.scanned} files scanned)"
        if rep.skipped_store_names is not None:
            msg += f"; secrets store: skipped (owner-only, {rep.skipped_store_names} names)"
        return CheckResult(ok=True, message=msg)

    return DoctorCheck(id="secrets.scan", severity=Severity.CRITICAL, run=check)

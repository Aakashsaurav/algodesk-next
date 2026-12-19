"""Runner data manifest, SQLite online backup, pull, and merge helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from algodesk.api.errors import DataError
from algodesk.data.manifest import DataManifest
from algodesk.data.tick_merge import TickMergeResult, merge_tick_partition
from algodesk.results.index import register_pulled_run

_IST = ZoneInfo("Asia/Kolkata")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MANIFEST_ALLOWLIST: tuple[str, ...] = (
    "results/<run_id>/**",
    "data/ticks/**",
    "data/backup/**",
    "data/campaigns/<name>/campaign.json",
    "data/campaigns/<name>/days/**",
)
_FINISHED_RUN_MARKERS: tuple[str, ...] = ("manifest.json", "metrics.json", "SUMMARY.md")
_BACKUP_DB_NAMES: tuple[str, ...] = ("journal.db", "data_manifest.db", "results_index.db")


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """Single file entry in a runner transfer manifest."""

    path: str
    bytes: int
    mtime: str
    sha256: str


@dataclass(frozen=True, slots=True)
class BackupFileResult:
    """Outcome for one SQLite database backup."""

    name: str
    status: str
    path: str | None = None
    sha256: str | None = None
    bytes: int = 0


@dataclass(frozen=True, slots=True)
class BackupSummary:
    """Summary of a runner backup-db execution."""

    backup_dir: Path
    date_ist: str
    files: tuple[BackupFileResult, ...]
    pruned_dirs: tuple[str, ...]


def compute_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file in streaming chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def is_allowed_manifest_relpath(rel_path: str) -> bool:
    """Return True if a POSIX relative path matches the fixed runner allow-list."""
    parts = Path(rel_path).parts
    if not parts or Path(rel_path).is_absolute() or ".." in parts:
        return False
    if parts[0] == "results":
        return len(parts) >= 3
    if len(parts) >= 3 and parts[0] == "data" and parts[1] in ("ticks", "backup"):
        return True
    if parts[0] == "data" and len(parts) >= 4 and parts[1] == "campaigns":
        camp_name = parts[2]
        if not camp_name or camp_name in (".", ".."):
            return False
        if len(parts) == 4 and parts[3] == "campaign.json":
            return True
        if len(parts) >= 5 and parts[3] == "days":
            return True
        return False
    return False


def validate_safe_project_path(root: Path, rel_path: str) -> Path:
    """Resolve rel_path under root, refusing traversal, absolute paths, and symlinks."""
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise DataError(
            what=f"Invalid relative path in manifest: {rel_path!r}",
            where="ops.runner_sync.validate_safe_project_path",
            fix="Ensure manifest paths are relative POSIX paths inside the project root",
        )
    parts = Path(rel_path).parts
    if ".." in parts:
        raise DataError(
            what=f"Path traversal refused in manifest: {rel_path!r}",
            where="ops.runner_sync.validate_safe_project_path",
            fix="Remove '..' segments from manifest paths",
        )
    root_resolved = root.resolve()
    cur = root_resolved
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise DataError(
                what=f"Symlink path refused in manifest: {rel_path!r}",
                where="ops.runner_sync.validate_safe_project_path",
                fix="Replace symlinks with regular directories and files",
            )
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise DataError(
            what=f"Path resolves outside project root: {rel_path!r}",
            where="ops.runner_sync.validate_safe_project_path",
            fix="Keep all manifest files inside the project directory",
        )
    return resolved


def is_finished_run_dir(run_dir: Path) -> bool:
    """Return True when a results/<run_id> directory represents a finished run."""
    if not run_dir.is_dir() or run_dir.is_symlink():
        return False
    return any((run_dir / marker).is_file() for marker in _FINISHED_RUN_MARKERS)


def _walk_safe_files(root: Path, base_dir: Path) -> list[Path]:
    """Walk base_dir without following symlinks, refusing any symlink encountered."""
    if not base_dir.exists() and not base_dir.is_symlink():
        return []
    if base_dir.is_symlink():
        rel = base_dir.relative_to(root).as_posix()
        raise DataError(
            what=f"Symlink directory refused in manifest: {rel}",
            where="ops.runner_sync._walk_safe_files",
            fix="Remove symlinks from allow-listed directories",
        )
    if not base_dir.is_dir():
        return []
    collected: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
        dp = Path(dirpath)
        for dname in sorted(dirnames):
            cand_dir = dp / dname
            if cand_dir.is_symlink():
                rel = cand_dir.relative_to(root).as_posix()
                raise DataError(
                    what=f"Symlink directory refused in manifest: {rel}",
                    where="ops.runner_sync._walk_safe_files",
                    fix="Remove symlinks from allow-listed directories",
                )
        for fname in sorted(filenames):
            cand_file = dp / fname
            if cand_file.is_symlink():
                rel = cand_file.relative_to(root).as_posix()
                raise DataError(
                    what=f"Symlink file refused in manifest: {rel}",
                    where="ops.runner_sync._walk_safe_files",
                    fix="Remove symlinks from allow-listed directories",
                )
            rel = cand_file.relative_to(root).as_posix()
            validate_safe_project_path(root, rel)
            collected.append(cand_file)
    return collected


def build_runner_manifest(root: Path, *, since: date | None = None) -> dict[str, Any]:
    """Build transfer manifest over the fixed allow-list only."""
    root_res = root.resolve()
    candidates: list[Path] = []

    results_dir = root_res / "results"
    if results_dir.is_symlink():
        raise DataError(
            what="Symlink directory refused in manifest: results",
            where="ops.runner_sync.build_runner_manifest",
            fix="Replace results symlink with a regular directory",
        )
    if results_dir.is_dir():
        for entry in sorted(results_dir.iterdir()):
            if entry.is_symlink():
                raise DataError(
                    what=f"Symlink refused in manifest: results/{entry.name}",
                    where="ops.runner_sync.build_runner_manifest",
                    fix="Remove symlinks from results/",
                )
            if is_finished_run_dir(entry):
                candidates.extend(_walk_safe_files(root_res, entry))

    for sub in ("ticks", "backup"):
        candidates.extend(_walk_safe_files(root_res, root_res / "data" / sub))

    campaigns_dir = root_res / "data" / "campaigns"
    if campaigns_dir.is_symlink():
        raise DataError(
            what="Symlink directory refused in manifest: data/campaigns",
            where="ops.runner_sync.build_runner_manifest",
            fix="Replace data/campaigns symlink with a regular directory",
        )
    if campaigns_dir.is_dir():
        for camp_entry in sorted(campaigns_dir.iterdir()):
            if camp_entry.is_symlink():
                raise DataError(
                    what=f"Symlink refused in manifest: data/campaigns/{camp_entry.name}",
                    where="ops.runner_sync.build_runner_manifest",
                    fix="Remove symlinks from data/campaigns/",
                )
            if not camp_entry.is_dir():
                continue
            meta_file = camp_entry / "campaign.json"
            if meta_file.is_symlink():
                raise DataError(
                    what=(
                        f"Symlink file refused in manifest: "
                        f"data/campaigns/{camp_entry.name}/campaign.json"
                    ),
                    where="ops.runner_sync.build_runner_manifest",
                    fix="Replace symlink with a regular campaign.json file",
                )
            if meta_file.is_file():
                rel = meta_file.relative_to(root_res).as_posix()
                validate_safe_project_path(root_res, rel)
                candidates.append(meta_file)
            candidates.extend(_walk_safe_files(root_res, camp_entry / "days"))

    entries: list[dict[str, Any]] = []
    for path in sorted(candidates, key=lambda p: p.relative_to(root_res).as_posix()):
        rel = path.relative_to(root_res).as_posix()
        if not is_allowed_manifest_relpath(rel):
            continue
        st = path.stat()
        mtime_ist_date = datetime.fromtimestamp(st.st_mtime, tz=_IST).date()
        if since is not None and mtime_ist_date < since:
            continue
        entries.append(
            {
                "path": rel,
                "bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
                "sha256": compute_sha256(path),
            }
        )

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "since": since.isoformat() if since is not None else None,
        "allow_list": list(MANIFEST_ALLOWLIST),
        "files": entries,
    }


def _backup_single_sqlite(src: Path, dst: Path) -> BackupFileResult:
    """Copy a SQLite database safely using the stdlib online backup API."""
    if not src.is_file():
        return BackupFileResult(name=src.name, status="skipped (absent)")

    tmp_dst = dst.with_name(f"{dst.name}.tmp")
    if tmp_dst.exists():
        tmp_dst.unlink()

    src_uri = f"file:{src.resolve().as_posix()}?mode=ro"
    src_conn = sqlite3.connect(src_uri, uri=True)
    src_conn.execute("PRAGMA busy_timeout = 10000;")
    try:
        dst_conn = sqlite3.connect(tmp_dst)
        dst_conn.execute("PRAGMA busy_timeout = 10000;")
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            rows = dst_conn.execute("PRAGMA integrity_check").fetchall()
            if rows != [("ok",)]:
                raise DataError(
                    what=f"Backup integrity check failed for {src.name}: {rows}",
                    where="ops.runner_sync._backup_single_sqlite",
                    fix="Inspect source database with sqlite3 PRAGMA integrity_check",
                )
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    os.replace(tmp_dst, dst)
    sha = compute_sha256(dst)
    sidecar = dst.with_name(f"{dst.name}.sha256")
    sidecar.write_text(f"{sha}  {dst.name}\n", encoding="utf-8")
    return BackupFileResult(
        name=src.name,
        status="ok",
        path=dst.as_posix(),
        sha256=sha,
        bytes=dst.stat().st_size,
    )


def _prune_old_backups(backup_root: Path, keep_days: int) -> tuple[str, ...]:
    """Delete oldest YYYY-MM-DD backup directories beyond keep_days."""
    if not backup_root.is_dir():
        return ()
    date_dirs = sorted(
        (d for d in backup_root.iterdir() if d.is_dir() and _DATE_DIR_RE.match(d.name)),
        key=lambda d: d.name,
        reverse=True,
    )
    pruned: list[str] = []
    for old_dir in date_dirs[keep_days:]:
        shutil.rmtree(old_dir)
        pruned.append(old_dir.name)
    return tuple(pruned)


def backup_runner_dbs(
    root: Path,
    *,
    data_dir: Path | None = None,
    keep_days: int = 14,
    today_ist: date | None = None,
) -> BackupSummary:
    """Back up journal, data_manifest, and results_index SQLite DBs into data/backup/<IST date>/."""
    if keep_days < 1:
        raise DataError(
            what=f"Invalid backup_keep_days={keep_days}; must be >= 1",
            where="ops.runner_sync.backup_runner_dbs",
            fix="Set runner.backup_keep_days between 1 and 90",
        )
    base_data = data_dir if data_dir is not None else (root / "data")
    state_dir = base_data / "state"
    date_str = (today_ist or datetime.now(_IST).date()).isoformat()
    backup_dir = base_data / "backup" / date_str
    backup_dir.mkdir(parents=True, exist_ok=True)

    results: list[BackupFileResult] = []
    for db_name in _BACKUP_DB_NAMES:
        res = _backup_single_sqlite(state_dir / db_name, backup_dir / db_name)
        results.append(res)

    pruned = _prune_old_backups(base_data / "backup", keep_days)
    return BackupSummary(
        backup_dir=backup_dir,
        date_ist=date_str,
        files=tuple(results),
        pruned_dirs=pruned,
    )


_WHAT_PREFIXES: dict[str, str] = {
    "ticks": "data/ticks/",
    "results": "results/",
    "backup": "data/backup/",
    "campaigns": "data/campaigns/",
}


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured result of an external command invocation."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str], bytes | None], CommandResult]


def default_command_runner(cmd: list[str], stdin_bytes: bytes | None = None) -> CommandResult:
    """Execute an argument-list command via subprocess.run without shell=True."""
    proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, check=False)
    return CommandResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


@dataclass(frozen=True, slots=True)
class PullSummary:
    """Summary of a runner pull operation."""

    ssh_host: str
    inbox_dir: Path
    total_files: int
    transferred_files: int
    total_bytes: int
    verified_files: int
    dry_run: bool
    files: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MergeSummary:
    """Summary of a runner merge operation."""

    tick_partitions: tuple[TickMergeResult, ...]
    results_copied: tuple[str, ...]
    results_skipped: tuple[str, ...]
    backups_left_in_inbox: int
    dry_run: bool
    campaigns_copied: tuple[str, ...] = ()
    campaigns_skipped: tuple[str, ...] = ()


def parse_what_filter(what: str | None) -> tuple[str, ...]:
    """Parse and validate --what comma-separated categories."""
    if not what:
        return ("ticks", "results", "backup", "campaigns")
    items = [item.strip().lower() for item in what.split(",") if item.strip()]
    invalid = [item for item in items if item not in _WHAT_PREFIXES]
    if not items or invalid:
        raise DataError(
            what=f"Invalid --what value(s): {invalid or what!r}",
            where="ops.runner_sync.parse_what_filter",
            fix="Use comma-separated values from: ticks, results, backup, campaigns",
        )
    return tuple(dict.fromkeys(items))


def _matches_what(rel_path: str, what_cats: Sequence[str]) -> bool:
    return any(rel_path.startswith(_WHAT_PREFIXES[cat]) for cat in what_cats)


def _validate_and_filter_manifest(
    raw_json: str,
    inbox_host_dir: Path,
    what_cats: Sequence[str],
    ssh_host: str,
) -> list[dict[str, Any]]:
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise DataError(
            what=f"Invalid JSON manifest from {ssh_host}: {exc}",
            where="ops.runner_sync._validate_and_filter_manifest",
            fix="Check remote runner manifest command output",
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        raise DataError(
            what=f"Malformed manifest structure from {ssh_host}",
            where="ops.runner_sync._validate_and_filter_manifest",
            fix="Ensure remote runner is running matching algodesk version",
        )

    selected: list[dict[str, Any]] = []
    for entry in payload["files"]:
        if not isinstance(entry, dict) or "path" not in entry:
            raise DataError(
                what=f"Malformed manifest file entry from {ssh_host}: {entry!r}",
                where="ops.runner_sync._validate_and_filter_manifest",
                fix="Inspect remote runner manifest",
            )
        rel = str(entry["path"])
        if not is_allowed_manifest_relpath(rel):
            raise DataError(
                what=f"Disallowed path in remote manifest: {rel!r}",
                where="ops.runner_sync._validate_and_filter_manifest",
                fix=(
                    "Remote manifest may only contain "
                    "results/<run_id>/**, data/ticks/**, data/backup/**, "
                    "data/campaigns/<name>/campaign.json, data/campaigns/<name>/days/**"
                ),
            )
        validate_safe_project_path(inbox_host_dir, rel)
        if _matches_what(rel, what_cats):
            selected.append(entry)
    return selected


def _verify_inbox_entries(
    inbox_host_dir: Path, entries: Sequence[dict[str, Any]]
) -> tuple[list[str], int]:
    """Return (mismatched_or_missing_relpaths, verified_count)."""
    bad: list[str] = []
    verified = 0
    for entry in entries:
        rel = str(entry["path"])
        expected_sha = str(entry.get("sha256", ""))
        expected_bytes = int(entry.get("bytes", -1))
        local_path = validate_safe_project_path(inbox_host_dir, rel)
        if not local_path.is_file():
            bad.append(rel)
            continue
        if expected_bytes >= 0 and local_path.stat().st_size != expected_bytes:
            bad.append(rel)
            continue
        if compute_sha256(local_path) != expected_sha:
            bad.append(rel)
            continue
        verified += 1
    return bad, verified


def _ssh_cmd(ssh_host: str, remote_cmd: str) -> list[str]:
    """Build non-interactive SSH command with BatchMode=yes."""
    return ["ssh", "-o", "BatchMode=yes", ssh_host, remote_cmd]


def _run_rsync_files(
    runner: CommandRunner,
    ssh_host: str,
    remote_dir: str,
    inbox_host_dir: Path,
    rel_paths: Sequence[str],
) -> None:
    if not rel_paths:
        return
    inbox_host_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "rsync",
        "-avz",
        "--partial",
        "-e",
        "ssh -o BatchMode=yes",
        "--files-from=-",
        f"{ssh_host}:{remote_dir.rstrip('/')}/",
        f"{inbox_host_dir.as_posix().rstrip('/')}/",
    ]
    stdin_data = ("\n".join(rel_paths) + "\n").encode("utf-8")
    res = runner(cmd, stdin_data)
    if res.returncode != 0:
        raise DataError(
            what=(
                f"rsync transfer failed from {ssh_host} "
                f"(exit {res.returncode}): {res.stderr.strip()}"
            ),
            where="ops.runner_sync._run_rsync_files",
            fix="Check SSH/rsync connectivity and re-run 'algodesk runner pull' to resume",
        )


@dataclass(frozen=True, slots=True)
class PreflightCheckResult:
    """Single preflight check outcome for runner pull --check."""

    name: str
    ok: bool
    detail: str
    fix: str = ""


@dataclass(frozen=True, slots=True)
class PreflightSummary:
    """Overall preflight result for runner pull --check."""

    ssh_host: str
    remote_dir: str
    remote_script: str
    checks: tuple[PreflightCheckResult, ...]

    @property
    def all_ok(self) -> bool:
        """Return True when every preflight check passed."""
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def first_failure(self) -> PreflightCheckResult | None:
        """Return the first failed check, or None when all passed."""
        for c in self.checks:
            if not c.ok:
                return c
        return None


def _remote_script_path(remote_dir: str, remote_script: str) -> str:
    if remote_script.startswith("/"):
        return remote_script
    return f"{remote_dir.rstrip('/')}/{remote_script.lstrip('/')}"


def build_remote_exec_command(
    remote_dir: str,
    remote_script: str,
    algodesk_args: Sequence[str],
) -> str:
    """Build a shlex-quoted non-interactive SSH command invoking runner_exec.sh."""
    script_path = _remote_script_path(remote_dir, remote_script)
    return " ".join(shlex.quote(part) for part in ("bash", script_path, *algodesk_args))


def _classify_ssh_failure(ssh_host: str, res: CommandResult, default_fix: str) -> str:
    stderr_l = res.stderr.lower()
    if res.returncode == 255:
        if (
            "permission denied" in stderr_l
            or "publickey" in stderr_l
            or "passphrase" in stderr_l
            or "batchmode" in stderr_l
        ):
            return (
                "MAC: ssh-add --apple-use-keychain ~/.ssh/algodesk_runner "
                "(enter the passphrase once)"
            )
        return f"check `ssh {ssh_host}` works and the host key is known"
    if res.returncode == 127 or "uv: command not found" in stderr_l or "uv not found" in stderr_l:
        return "uv not found on this machine; install uv as in docs/RUNBOOK.md"
    return default_fix


def preflight_runner_pull(
    *,
    ssh_host: str = "runner",
    remote_dir: str = "algodesk-next",
    remote_script: str = "scripts/runner_exec.sh",
    command_runner: CommandRunner | None = None,
) -> PreflightSummary:
    """Run ordered SSH preflight checks before runner pull."""
    cmd_runner = command_runner or default_command_runner
    script_path = _remote_script_path(remote_dir, remote_script)
    checks: list[PreflightCheckResult] = []

    def _run_step(
        name: str,
        remote_cmd: str,
        default_fix: str,
        ok_detail: Callable[[CommandResult], str],
    ) -> bool:
        res = cmd_runner(_ssh_cmd(ssh_host, remote_cmd), None)
        if res.returncode != 0:
            err = res.stderr.strip() or f"exit {res.returncode}"
            fix = _classify_ssh_failure(ssh_host, res, default_fix)
            checks.append(PreflightCheckResult(name=name, ok=False, detail=err, fix=fix))
            return False
        checks.append(PreflightCheckResult(name=name, ok=True, detail=ok_detail(res)))
        return True

    if not _run_step(
        "ssh key usable",
        "true",
        "MAC: ssh-add --apple-use-keychain ~/.ssh/algodesk_runner (enter the passphrase once)",
        lambda _r: "agent key ok",
    ):
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    if not _run_step(
        "ssh reachable",
        "true",
        f"check `ssh {ssh_host}` works and the host key is known",
        lambda _r: ssh_host,
    ):
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    if not _run_step(
        "remote directory",
        f"test -d {shlex.quote(remote_dir)}",
        f"ensure '{remote_dir}' exists on '{ssh_host}' or update runner.remote_dir",
        lambda _r: remote_dir,
    ):
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    if not _run_step(
        "wrapper present",
        f"test -f {shlex.quote(script_path)}",
        "on the SERVER run: cd ~/algodesk-next && git pull",
        lambda _r: script_path,
    ):
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    if not _run_step(
        "wrapper selftest",
        build_remote_exec_command(remote_dir, remote_script, ["--selftest"]),
        f"run 'bash {script_path} --selftest' on '{ssh_host}'",
        lambda r: r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "ok",
    ):
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    if not _run_step(
        "rsync present",
        "command -v rsync",
        f"install rsync on '{ssh_host}' (e.g. sudo apt-get install -y rsync)",
        lambda r: r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "rsync",
    ):
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    mf_cmd = build_remote_exec_command(remote_dir, remote_script, ["runner", "manifest", "--json"])
    mf_res = cmd_runner(_ssh_cmd(ssh_host, mf_cmd), None)
    if mf_res.returncode != 0:
        err = mf_res.stderr.strip() or f"exit {mf_res.returncode}"
        fix = _classify_ssh_failure(
            ssh_host, mf_res, f"run 'bash {script_path} runner manifest --json' on '{ssh_host}'"
        )
        checks.append(PreflightCheckResult(name="runner manifest", ok=False, detail=err, fix=fix))
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    try:
        parsed = json.loads(mf_res.stdout)
        files = parsed["files"]
        if not isinstance(files, list):
            raise ValueError("manifest 'files' is not a list")
    except Exception as exc:
        checks.append(
            PreflightCheckResult(
                name="runner manifest",
                ok=False,
                detail=f"invalid manifest JSON: {exc}",
                fix="ensure 'runner manifest --json' emits valid JSON without shell noise",
            )
        )
        return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))

    checks.append(
        PreflightCheckResult(name="runner manifest", ok=True, detail=f"{len(files)} file(s)")
    )
    return PreflightSummary(ssh_host, remote_dir, remote_script, tuple(checks))


def format_preflight_table(summary: PreflightSummary) -> str:
    """Format runner pull --check preflight results as a compact single-screen table."""
    lines = [
        f"Runner Pull Preflight ({summary.ssh_host}:{summary.remote_dir})",
        f"{'Check':<20} {'Status':<6} Detail",
        "-" * 68,
    ]
    for c in summary.checks:
        status = "OK" if c.ok else "FAIL"
        lines.append(f"{c.name:<20} {status:<6} {c.detail}")
        if not c.ok and c.fix:
            lines.append(f"  FIX: {c.fix}")
    return "\n".join(lines)


def pull_from_runner(
    root: Path,
    *,
    data_dir: Path | None = None,
    ssh_host: str = "runner",
    remote_dir: str = "algodesk-next",
    remote_script: str = "scripts/runner_exec.sh",
    since: date | None = None,
    what: str | None = None,
    dry_run: bool = False,
    command_runner: CommandRunner | None = None,
) -> PullSummary:
    """Fetch allow-listed files from remote runner into data/runner_inbox/<host>/ and verify."""
    cmd_runner = command_runner or default_command_runner
    what_cats = parse_what_filter(what)
    base_data = data_dir if data_dir is not None else (root / "data")
    inbox_host_dir = base_data / "runner_inbox" / ssh_host

    preflight = preflight_runner_pull(
        ssh_host=ssh_host,
        remote_dir=remote_dir,
        remote_script=remote_script,
        command_runner=cmd_runner,
    )
    if not preflight.all_ok:
        failed = preflight.first_failure
        assert failed is not None
        raise DataError(
            what=f"Runner pull preflight failed at '{failed.name}': {failed.detail}",
            where="ops.runner_sync.pull_from_runner",
            fix=failed.fix,
        )

    args = ["runner", "manifest", "--json"]
    if since is not None:
        args.extend(["--since", since.isoformat()])
    remote_cmd = build_remote_exec_command(remote_dir, remote_script, args)
    ssh_res = cmd_runner(_ssh_cmd(ssh_host, remote_cmd), None)
    if ssh_res.returncode != 0:
        raise DataError(
            what=(
                f"Remote manifest command failed on '{ssh_host}' "
                f"(exit {ssh_res.returncode}): {ssh_res.stderr.strip()}"
            ),
            where="ops.runner_sync.pull_from_runner",
            fix=_classify_ssh_failure(
                ssh_host,
                ssh_res,
                (
                    f"Verify 'ssh {ssh_host}' and "
                    f"'bash {_remote_script_path(remote_dir, remote_script)} --selftest'"
                ),
            ),
        )

    selected = _validate_and_filter_manifest(ssh_res.stdout, inbox_host_dir, what_cats, ssh_host)
    total_bytes = sum(int(e.get("bytes", 0)) for e in selected)
    pending_before, _ = _verify_inbox_entries(inbox_host_dir, selected)

    if dry_run:
        return PullSummary(
            ssh_host=ssh_host,
            inbox_dir=inbox_host_dir,
            total_files=len(selected),
            transferred_files=len(pending_before),
            total_bytes=total_bytes,
            verified_files=len(selected) - len(pending_before),
            dry_run=True,
            files=tuple(str(e["path"]) for e in selected),
        )

    _run_rsync_files(cmd_runner, ssh_host, remote_dir, inbox_host_dir, pending_before)
    bad_after_first, verified_count = _verify_inbox_entries(inbox_host_dir, selected)
    if bad_after_first:
        _run_rsync_files(cmd_runner, ssh_host, remote_dir, inbox_host_dir, bad_after_first)
        bad_after_retry, verified_count = _verify_inbox_entries(inbox_host_dir, selected)
        if bad_after_retry:
            raise DataError(
                what=(
                    f"Checksum verification failed after retry for {len(bad_after_retry)} "
                    f"file(s): {', '.join(bad_after_retry[:5])}"
                ),
                where="ops.runner_sync.pull_from_runner",
                fix="Re-run 'algodesk runner pull' or inspect remote files on the runner",
            )

    return PullSummary(
        ssh_host=ssh_host,
        inbox_dir=inbox_host_dir,
        total_files=len(selected),
        transferred_files=len(pending_before),
        total_bytes=total_bytes,
        verified_files=verified_count,
        dry_run=False,
        files=tuple(str(e["path"]) for e in selected),
    )


def merge_runner_inbox(
    root: Path,
    *,
    data_dir: Path | None = None,
    results_dir: Path | None = None,
    dry_run: bool = False,
) -> MergeSummary:
    """Merge verified ticks and new results from data/runner_inbox/<host>/ into Mac stores."""
    base_data = data_dir if data_dir is not None else (root / "data")
    base_results = results_dir if results_dir is not None else (root / "results")
    inbox_root = base_data / "runner_inbox"
    if not inbox_root.is_dir():
        return MergeSummary(
            tick_partitions=(),
            results_copied=(),
            results_skipped=(),
            backups_left_in_inbox=0,
            dry_run=dry_run,
        )

    manifest = None if dry_run else DataManifest(base_data / "state" / "data_manifest.db")
    tick_results: list[TickMergeResult] = []
    results_copied: list[str] = []
    results_skipped: list[str] = []
    campaigns_copied: list[str] = []
    campaigns_skipped: list[str] = []
    backups_count = 0

    try:
        for host_dir in sorted(
            p for p in inbox_root.iterdir() if p.is_dir() and not p.is_symlink()
        ):
            ticks_inbox = host_dir / "data" / "ticks"
            if ticks_inbox.is_dir():
                by_part: dict[Path, list[Path]] = {}
                for pq_file in sorted(ticks_inbox.rglob("*.parquet")):
                    rel_part = pq_file.parent.relative_to(ticks_inbox)
                    by_part.setdefault(rel_part, []).append(pq_file)
                for rel_part, files in sorted(by_part.items()):
                    target_part_dir = base_data / "ticks" / rel_part
                    res = merge_tick_partition(
                        target_part_dir,
                        files,
                        manifest,
                        dry_run=dry_run,
                    )
                    tick_results.append(res)

            results_inbox = host_dir / "results"
            if results_inbox.is_dir():
                for run_dir in sorted(results_inbox.iterdir()):
                    if not is_finished_run_dir(run_dir):
                        continue
                    dest_run = base_results / run_dir.name
                    if dest_run.exists():
                        results_skipped.append(run_dir.name)
                        continue
                    if not dry_run:
                        base_results.mkdir(parents=True, exist_ok=True)
                        shutil.copytree(run_dir, dest_run)
                        register_pulled_run(base_data, dest_run)
                    results_copied.append(run_dir.name)

            backup_inbox = host_dir / "data" / "backup"
            if backup_inbox.is_dir():
                backups_count += sum(1 for p in backup_inbox.rglob("*") if p.is_file())

            camp_inbox = host_dir / "data" / "campaigns"
            if camp_inbox.is_dir() and not camp_inbox.is_symlink():
                for src_file in sorted(_walk_safe_files(host_dir, camp_inbox)):
                    rel = src_file.relative_to(host_dir).as_posix()
                    if not is_allowed_manifest_relpath(rel):
                        continue
                    dst_file = validate_safe_project_path(root, rel)
                    if dst_file.exists():
                        campaigns_skipped.append(rel)
                        continue
                    if not dry_run:
                        dst_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_file, dst_file)
                    campaigns_copied.append(rel)
    finally:
        if manifest is not None:
            manifest.close()

    return MergeSummary(
        tick_partitions=tuple(tick_results),
        results_copied=tuple(results_copied),
        results_skipped=tuple(results_skipped),
        backups_left_in_inbox=backups_count,
        dry_run=dry_run,
        campaigns_copied=tuple(campaigns_copied),
        campaigns_skipped=tuple(campaigns_skipped),
    )

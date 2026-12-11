# File Secrets Plugin

Owner: Aakash · Version: 1.0 · Date: 11 December 2026

## Summary

The `secrets/file` plugin stores `secret:<name>` values in a single owner-only TOML file (default `.algodesk/secrets.toml`, git-ignored) with directory mode `0o700` and file mode `0o600`. It fails closed if the file or directory is accessible by group or others, owned by another user, symlinked, or contains corrupt TOML, naming the path and exact `chmod` fix without ever printing values. Writes are atomic (`mkstemp`, `fchmod(0o600)`, `fsync`, `os.replace`) and reads register values with `Scrubber`.

## Capabilities & Usage

- `get`, `set`, `delete`, `names` across all modes (`research`, `backtest`, `paper`, `live`).
- `order_capable = false`; uses Python stdlib (`os`, `stat`, `tomllib`, `tempfile`) — no new dependencies.
- Missing secrets file is treated as an empty store (`names()` returns `[]`, `get()` raises `ConfigError`).

# AlgoDesk Runner Guide

Owner: Aakash · Version: 1.0 · Date: 14 December 2026

## Summary

The runner is a headless Ubuntu micro VM that runs unattended paper and shadow sessions every trading weekday, records ticks and journals locally, pings Healthchecks every 5 minutes, and backs up SQLite state daily. Your Mac pulls results and ticks over SSH/rsync for local replay and analysis.

## What the Runner Is and Daily Flow

- **08:30 IST (`algodesk-runner.timer`)**: Starts `runner morning`, refreshes instruments, checks conformance and login readiness, and launches `demo_shadow` (paper + Zerodha shadow translation; no live orders).
- **09:15–15:35 IST**: Streams market data, journals events, and sends Telegram alerts; `algodesk-heartbeat.timer` pings Healthchecks every 5 minutes.
- **16:30 IST (`algodesk-backup.timer`)**: Runs `runner backup-db` to snapshot journal, results index, and instruments databases under `data/backup/YYYY-MM-DD/`.
- **Evening (Mac)**: Pulls new ticks, results, and backups via `runner pull`, merges into local stores via `runner merge`, and runs `replay` / `results compare`.

## Commands (MAC vs SERVER)

| Where | Command | Purpose |
|---|---|---|
| SERVER | `bash scripts/runner_exec.sh runner status` | One-screen health check (units, session, backup, conformance) |
| SERVER | `sudo journalctl -u algodesk-runner.service -f --no-pager` | Watch live runner logs (Ctrl-C stops watching; session keeps running) |
| SERVER | `bash scripts/runner_exec.sh runner backup-db` | Manual SQLite backup to `data/backup/YYYY-MM-DD/` |
| SERVER | `bash scripts/runner_exec.sh runner heartbeat` | Send an immediate Healthchecks ping |
| MAC | `uv run algodesk runner pull --check` | Preflight SSH key, wrapper, rsync, and manifest |
| MAC | `uv run algodesk runner pull --since YYYY-MM-DD` | Fetch new ticks, results, and backups into `data/runner_inbox/runner/` |
| MAC | `uv run algodesk runner merge` | Merge pulled ticks and results into local stores |
| MAC | `uv run algodesk replay --session <run_id>` | Replay a pulled server session locally |
| MAC | `uv run algodesk runner probe --compare <srv.json> <mac.json>` | Compare server vs Mac latency probe |

## Reading `runner status` and Alerts

- **Units**: `algodesk-runner.*`, `algodesk-heartbeat.*`, `algodesk-backup.*`. If `unit differs from repo` appears, run `sudo cp deploy/runner/algodesk-*.service deploy/runner/algodesk-*.timer /etc/systemd/system/ && sudo systemctl daemon-reload`.
- **Running session / Last session**: Shows active `run_id` and start time, or last finished `verdict` and `stop_reason`.
- **Last heartbeat**: `ok`, `idle (session ended)`, `ended: FAIL`, or `fail` (stale stats during open session).
- **Last backup**: Date and age in hours; `[WARN: older than 36h]` if stale.
- **conformance**: `current` when all run plugins match the conformance store; `stale (N plugins)` means run `bash scripts/runner_exec.sh plugins test --all --run demo_shadow` on SERVER.
- **Telegram alerts**: Startup/stop summaries, `login` readiness reminders (run `/login zerodha` or `runner login zerodha`), risk blocks/kill-switch trips, and `alert.failed` notices.

## Recovery

1. **Restart service (SERVER)**: `sudo systemctl restart algodesk-runner.service` (within `runner.latest_start` 15:00 IST and `runner.max_restarts_per_day` 3).
2. **Reboot VM (SERVER)**: `sudo reboot`; `algodesk-runner.timer` (`OnBootSec=3min`, `Persistent=true`) fires 3 minutes after boot. `runner morning` is idempotent: it exits 0 on closed days or when today's session already completed/is running, resumes a crashed or stopped-early session before `runner.latest_start` (sending a Telegram restart notice and respecting `runner.max_restarts_per_day`), and alerts once without starting after `runner.latest_start`. `algodesk-heartbeat.timer` resumes automatically.
3. **Rebuild from volume backup**: Attach/restore the latest volume snapshot, verify `.algodesk/secrets.toml`, run `bash scripts/runner_exec.sh runner status`.
4. **Rebuild VM and move reserved IP**: Provision Ubuntu VM, clone repo (`source scripts/env.sh && uv sync`), copy `deploy/runner/algodesk-*.{service,timer}` with `sudo cp` + `sudo systemctl daemon-reload` + `sudo systemctl enable --now algodesk-heartbeat.timer algodesk-backup.timer algodesk-runner.timer`, restore `.algodesk/` and `data/backup/YYYY-MM-DD/`, and reassign the reserved IP to the new VM.

## Known Limits

- **Micro VM sizing**: 1 GB RAM + swap; expect higher GC/latency spikes than Mac and monitor `memory_available` / `swap_used`.
- **No real orders**: Runner executes `paper` / `shadow` only; `secrets_live.toml` is blocked outside `live` mode.
- **Home IP never whitelisted**: Only the runner's reserved static IP is intended for future live broker whitelisting; Mac connects to the runner over SSH (`BatchMode=yes` with `ssh-add --apple-use-keychain ~/.ssh/algodesk_runner`).

# Runner Systemd Deployment

## Summary
Systemd unit and timer templates for unattended daily operation on the Ubuntu micro runner (`/home/ubuntu/algodesk-next`). `algodesk-runner.timer` triggers `algodesk-runner.service` at `08:30 IST` (`03:00 UTC`, since IST is UTC+05:30) on weekdays and 3 minutes after boot (`OnBootSec=3min`, `Persistent=true`) to run idempotent `runner morning`, `algodesk-heartbeat.timer` triggers `algodesk-heartbeat.service` every 5 minutes (`Persistent=true`) to send dead-man pings via `runner heartbeat`, and `algodesk-backup.timer` triggers `algodesk-backup.service` daily at `16:30 IST` (`11:00 UTC`, `Persistent=true`) to run `runner backup-db`.

## Service Settings
- `algodesk-runner.service`: `Type=simple`, `User=ubuntu`, `WorkingDirectory=/home/ubuntu/algodesk-next`, `ExecStart=/home/ubuntu/algodesk-next/scripts/runner_exec.sh runner morning`
- Restart policy: `Restart=on-failure`, `RestartSec=30`, `StartLimitIntervalSec=1800`, `StartLimitBurst=3` (at most 3 systemd restarts in 30 minutes, alongside the daily `runner.max_restarts_per_day` guard)
- Shutdown: `TimeoutStopSec=90` with `KillSignal=SIGTERM` for clean session stop and result finalization
- `algodesk-runner.timer`: `OnCalendar=Mon..Fri *-*-* 03:00:00 UTC` (`08:30 IST = 03:00 UTC`), `OnBootSec=3min`, `Persistent=true` (on reboot, triggers `runner morning` 3 minutes after boot; `runner morning` is idempotent and skips if the market is closed or today's session already completed or is running, and resumes a crashed/stopped session before `runner.latest_start` within `runner.max_restarts_per_day`)
- `algodesk-heartbeat.timer`: `OnCalendar=*:0/5`, `Persistent=true`
- `algodesk-backup.timer`: `OnCalendar=*-*-* 11:00:00 UTC` (`16:30 IST = 11:00 UTC`), `Persistent=true`

## Install (SERVER)
- `SERVER`: `sudo cp /home/ubuntu/algodesk-next/deploy/runner/algodesk-*.service /home/ubuntu/algodesk-next/deploy/runner/algodesk-*.timer /etc/systemd/system/`
- `SERVER`: `sudo systemctl daemon-reload`
- `SERVER`: `sudo systemctl enable --now algodesk-heartbeat.timer algodesk-backup.timer`
- `SERVER`: `sudo systemctl enable --now algodesk-runner.timer` (enable only after verifying manual `runner morning --dry-run`)

## Rollback (SERVER)
- `SERVER`: `sudo systemctl disable --now algodesk-runner.timer algodesk-heartbeat.timer algodesk-backup.timer`
- `SERVER`: `sudo systemctl stop algodesk-runner.service algodesk-heartbeat.service algodesk-backup.service`
- `SERVER`: `sudo rm -f /etc/systemd/system/algodesk-runner.service /etc/systemd/system/algodesk-runner.timer /etc/systemd/system/algodesk-heartbeat.service /etc/systemd/system/algodesk-heartbeat.timer /etc/systemd/system/algodesk-backup.service /etc/systemd/system/algodesk-backup.timer`
- `SERVER`: `sudo systemctl daemon-reload`

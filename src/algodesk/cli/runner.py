"""Runner host initialization CLI commands."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import typer

from algodesk.cli.common import _open_rt, handle_cli_errors

runner_app = typer.Typer(help="Runner host setup and initialization commands.")


def init_runner_dirs(
    root: Path, dirs_with_modes: list[tuple[str, Path, int | None]]
) -> list[tuple[str, Path, str]]:
    """Create missing runner directories idempotently without touching existing files."""
    results: list[tuple[str, Path, str]] = []
    for label, path, mode in dirs_with_modes:
        if path.exists():
            results.append((label, path, "left alone"))
            continue
        if mode is not None:
            path.mkdir(mode=mode, parents=True, exist_ok=True)
            os.chmod(path, mode)
        else:
            path.mkdir(parents=True, exist_ok=True)
        results.append((label, path, "created"))
    return results


@runner_app.command("init")
@handle_cli_errors
def runner_init_cmd(ctx: typer.Context) -> None:
    """Create data, logs, results, .local, and .algodesk (mode 700) directories idempotently."""
    with _open_rt(ctx, ensure=False) as rt:
        targets: list[tuple[str, Path, int | None]] = [
            ("data", rt.paths.data, 0o700),
            ("logs", rt.paths.logs, 0o700),
            ("results", rt.paths.results, 0o700),
            ("local", rt.paths.local, 0o700),
            (".algodesk", rt.root / ".algodesk", 0o700),
        ]
        outcomes = init_runner_dirs(rt.root, targets)

    for label, path, status in outcomes:
        typer.echo(f"{status}: {label} ({path})")
    if sys.platform.startswith("linux"):
        typer.echo("Add to ~/.bashrc to enable the runner profile by default:")
        typer.echo("  export ALGODESK_PROFILE=runner")

#!/usr/bin/env bash
# scripts/runner_exec.sh — non-interactive wrapper for running algodesk on a remote runner.
set -euo pipefail

_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
_PROJECT_ROOT="$(cd "$_SCRIPT_DIR/.." && pwd -P)"
cd "$_PROJECT_ROOT"

# shellcheck disable=SC1091
source "$_PROJECT_ROOT/scripts/env.sh" >/dev/null

if [ -z "${ALGODESK_PROFILE+x}" ]; then
    export ALGODESK_PROFILE="runner"
fi

UV_BIN=""
if [ -n "${HOME:-}" ] && [ -x "${HOME}/.local/bin/uv" ]; then
    UV_BIN="${HOME}/.local/bin/uv"
elif command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
else
    echo "uv not found on this machine; install uv as in docs/RUNBOOK.md" >&2
    exit 127
fi

if [ "${1:-}" = "--selftest" ]; then
    UV_VER="$("$UV_BIN" --version | awk '{print $2}')"
    echo "ok uv ${UV_VER} profile=${ALGODESK_PROFILE}"
    exit 0
fi

exec "$UV_BIN" run algodesk "$@"

#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export HYPO_PI_SESSIONS_DIR="${HYPO_PI_SESSIONS_DIR:-$root/data/pi-sessions}"
mkdir -p -- "$HYPO_PI_SESSIONS_DIR"
exec flock --nonblock --no-fork "$HYPO_PI_SESSIONS_DIR/host.lock" node "$root/pi_host/src/main.ts"

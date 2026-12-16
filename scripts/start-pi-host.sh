#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export HYPO_PI_SESSIONS_DIR="${HYPO_PI_SESSIONS_DIR:-$root/data/pi-sessions}"
mkdir -p -- "$HYPO_PI_SESSIONS_DIR"
exec "${HYPO_PI_PYTHON:-python3}" -c '
import fcntl
import os
import sys

fd = os.open(os.path.join(os.environ["HYPO_PI_SESSIONS_DIR"], "host.lock"),
             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("Pi Host 已在使用此会话目录，无法重复启动。")
os.set_inheritable(fd, True)
os.execvp("node", ["node", sys.argv[1]])
' "$root/pi_host/src/main.ts"

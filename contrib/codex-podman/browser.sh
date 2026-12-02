#!/bin/sh
set -eu
umask 077
mkdir -p "$HOME" "$CODEX_HOME" /work/browser /work/out
if [ "$#" -gt 0 ]; then exec "$@"; fi
exec chromium --headless --no-first-run --no-default-browser-check \
    --disable-dev-shm-usage --disable-gpu --remote-debugging-address=127.0.0.1 \
    --remote-debugging-port=9222 --user-data-dir=/work/browser --restore-last-session

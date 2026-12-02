#!/bin/sh
set -eu
umask 077
mkdir -p "$HOME" "$CODEX_HOME" /work/browser /work/out
if [ "${1-}" = "--ready" ]; then
    exec node -e '
        const { setTimeout: sleep } = require("node:timers/promises");
        (async () => {
            const end = Date.now() + 15000;
            while (Date.now() < end) {
                try {
                    const r = await fetch("http://127.0.0.1:9222/json/version", {signal: AbortSignal.timeout(1000)});
                    if ((await r.json()).webSocketDebuggerUrl) return;
                } catch {}
                await sleep(200);
            }
            console.error("Chromium не открыл порт управления за 15 секунд");
            process.exitCode = 1;
        })();'
fi
if [ "$#" -gt 0 ]; then exec "$@"; fi
exec chromium --headless --no-first-run --no-default-browser-check \
    --disable-dev-shm-usage --disable-gpu --remote-debugging-address=127.0.0.1 \
    --remote-debugging-port=9222 --user-data-dir=/work/browser --restore-last-session

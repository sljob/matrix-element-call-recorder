#!/bin/bash
set -Eeuo pipefail
export RECORDER_CODE_DIR=/work
export NODE_PATH="${NODE_PATH:-/app/node_modules:/node_modules:/usr/local/lib/node_modules}"
export OBSERVER_JS=/work/p63-observer.mjs
if [[ -z "${CHROME_PATH:-}" ]]; then
  CHROME_PATH="$(command -v chromium || command -v chromium-browser || true)"
  if [[ -z "$CHROME_PATH" && -x /ms-playwright/chromium-1148/chrome-linux/chrome ]]; then
    CHROME_PATH=/ms-playwright/chromium-1148/chrome-linux/chrome
  fi
fi
[[ -n "$CHROME_PATH" && -x "$CHROME_PATH" ]] || { echo 'Chromium not found; set CHROME_PATH'; exit 1; }
export CHROME_PATH
node -e 'require("puppeteer-core")'
if [[ -n "${TLS_CA_FILE:-}" ]]; then
  [[ -r "$TLS_CA_FILE" ]] || { echo 'TLS_CA_FILE unreadable'; exit 1; }
  export NODE_EXTRA_CA_CERTS="$TLS_CA_FILE"
fi
exec bash /work/entrypoint.sh

#!/bin/bash
# Auditable GitHub source installer. No encoded application payloads.
#
# Modes:
#   --check           validation only: plan, blockers. Changes nothing.
#   --install         installation or update.
#   --verify          acceptance: every point of the record button chain.
#   --doctor          read-only diagnostics.
#   --uninstall       remove containers and the module; recordings and bot
#                     profiles are kept.
#   --save-images     save all images into .tar archives for another server.
#   --sanitize        de-personalized copy of the package for publishing.
#   --import-secrets  recover bot passwords from an old installation into
#                     0600 files.
#   --version         print the installer version.
#
# --check and --install download the pinned sources (SOURCE_COMMIT +
# installer/sources.json SHA-256 manifest) from GitHub. Maintenance modes run
# locally against this checkout without any network fetch.
set -euo pipefail
umask 077
command -v python3 >/dev/null || { echo 'python3 is required'; exit 1; }

MODE="${1:-}"
case "$MODE" in
  --check|--install)
    if [ $# -lt 2 ]; then echo "Usage: bash install.sh $MODE /root/answers.conf"; exit 1; fi
    exec python3 - "$@" <<'BOOTSTRAP_PY'
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request

REPOSITORY = 'sljob/matrix-element-call-recorder'
if len(sys.argv) != 3 or sys.argv[1] not in ('--check', '--install'):
    raise SystemExit('Usage: bash install.sh --check|--install /root/answers.conf')
if os.geteuid() != 0:
    raise SystemExit('Run as root')
mode, answers = sys.argv[1], Path(sys.argv[2]).resolve()
values = {}
for raw in answers.read_text(encoding='utf-8').splitlines():
    raw = raw.strip()
    if not raw or raw.startswith('#'):
        continue
    if not re.match(r'^[A-Z][A-Z0-9_]*=', raw):
        raise SystemExit('Invalid answers syntax')
    key, value = raw.split('=', 1)
    if key in values:
        raise SystemExit('Duplicate setting: ' + key)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    values[key] = value
commit = values.get('SOURCE_COMMIT', '')
if not re.fullmatch(r'[0-9a-fA-F]{40}', commit):
    raise SystemExit('SOURCE_COMMIT must be the full 40-character commit SHA containing the published source release')
commit = commit.lower()
base = 'https://raw.githubusercontent.com/' + REPOSITORY + '/' + commit + '/'

def download(path, limit):
    request = urllib.request.Request(base + path, headers={'User-Agent': 'matrix-recorder-source-installer'})
    with urllib.request.urlopen(request, timeout=60) as response:
        if not response.url.startswith(base):
            raise RuntimeError('Unexpected download redirect')
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError('Download too large: ' + path)
    return data

try:
    print('Source repository:', REPOSITORY, flush=True)
    print('Pinned commit:', commit, flush=True)
    manifest = json.loads(download('installer/sources.json', 1048576))
    if manifest.get('schema') != 1 or not isinstance(manifest.get('files'), dict):
        raise RuntimeError('Invalid source manifest')
    entries = manifest['files']
    if not 1 <= len(entries) <= 200 or 'installer/install.py' not in entries:
        raise RuntimeError('Incomplete source manifest')
    with tempfile.TemporaryDirectory(prefix='matrix-recorder-source.') as temp:
        root = Path(temp)
        for path, expected in entries.items():
            parts = path.split('/')
            if (not re.fullmatch(r'[A-Za-z0-9_./-]+', path) or
                    any(p in ('', '.', '..') for p in parts) or
                    not re.fullmatch(r'[0-9a-f]{64}', expected)):
                raise RuntimeError('Invalid manifest entry')
            data = download(path, 5 * 1024 * 1024)
            if hashlib.sha256(data).hexdigest() != expected:
                raise RuntimeError('SHA256 mismatch: ' + path)
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            print('Verified:', path, flush=True)
        # Validate the optional addon selection BEFORE the main engine changes anything.
        bridge = root / 'addons/staff-directory/answers_bridge.py'
        if bridge.is_file():
            check = subprocess.run([sys.executable, str(bridge), '--check', str(answers)])
            if check.returncode:
                raise SystemExit(check.returncode)
        result = subprocess.run([sys.executable, str(root / 'installer/install.py'), mode, str(answers)])
        if result.returncode:
            raise SystemExit(result.returncode)
        if mode == '--install':
            addon = subprocess.run([sys.executable, str(bridge), '--install', str(answers)]) if bridge.is_file() else None
            if addon is not None and addon.returncode:
                print('Main stack completed; optional staff addon failed. Do NOT rerun the main installer on production.', flush=True)
                raise SystemExit(addon.returncode)
        raise SystemExit(0)
except (OSError, ValueError, RuntimeError) as error:
    raise SystemExit('Source installation stopped: ' + str(error))
BOOTSTRAP_PY
    ;;
  --verify|--doctor|--uninstall|--save-images|--sanitize|--import-secrets|--version)
    HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
    ENGINE="$HERE/installer/install.py"
    if [ ! -f "$ENGINE" ]; then
      # Standalone bootstrap: deploy() copies install.sh, installer/, locales/,
      # tools/, VERSION and answers.example into <INSTALL_DIR>/, so the engine
      # normally sits right next to this script. When it does not, discover
      # the installation via the answers file (INSTALL_DIR=...) or fall back
      # to the documented default location.
      INSTALL_DIR=""
      if [ -n "${2:-}" ] && [ -f "${2:-}" ]; then
        INSTALL_DIR="$(sed -n 's/^INSTALL_DIR=//p' "${2:-}" | tail -n 1 | tr -d "\"'\r")"
      fi
      if [ -n "$INSTALL_DIR" ] && [ -f "$INSTALL_DIR/installer/install.py" ]; then
        ENGINE="$INSTALL_DIR/installer/install.py"
      elif [ -f "/opt/element-stack/installer/install.py" ]; then
        ENGINE="/opt/element-stack/installer/install.py"
      fi
    fi
    if [ ! -f "$ENGINE" ]; then
      echo "installer/install.py not found next to install.sh ($HERE), in INSTALL_DIR from the answers file, or at /opt/element-stack/installer/install.py" >&2
      exit 1
    fi
    exec python3 "$ENGINE" "$@"
    ;;
  *)
    echo "Unknown or missing mode: ${MODE:-<none>}" >&2
    echo "Modes: --check --install --verify --doctor --uninstall --save-images --sanitize --import-secrets --version" >&2
    exit 1
    ;;
esac

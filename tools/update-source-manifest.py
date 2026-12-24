#!/usr/bin/env python3
"""Sync installer/sources.json with the runtime file set of the package.

Adds missing runtime files, removes entries whose files are gone and refreshes
every SHA-256. Commit the manifest together with the sources.
"""
import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parent.parent
path = root / 'installer/sources.json'

RUNTIME_FILES = [
    # installer engine
    'VERSION',
    'install.sh',
    'answers.example',
    'installer/install.py',
    'installer/answers.py',
    'installer/accounts.py',
    'installer/import_secrets.py',
    'installer/sanitize.py',
    'installer/shell.py',
    # Element Web module (official Module API)
    'element-module/index.js',
    'element-module/manifest.json',
    'element-module/package.json',
    'element-module/locales/ru.json',
    'element-module/locales/en.json',
    # portal locales used by the recordings page
    'locales/ru.json',
    'locales/en.json',
    # recorder worker + pool router
    'src/recorder/server.js',
    'src/recorder/p63-observer.js',
    'src/recorder/entrypoint.sh',
    'src/recorder/pool-loopback-supervisor.py',
    'src/recorder/package.json',
    'src/recorder/package-lock.json',
    'src/recorder/Dockerfile',
    'src/pool/pool-router.py',
    'src/pool/Dockerfile',
    # controller, portal, publisher
    'src/controller/app.py',
    'src/controller/Dockerfile',
    'src/recordings-auth/app.py',
    'src/recordings-auth/Dockerfile',
    'src/portal/recordings_page.py',
    'src/publisher/publish.py',
    'src/publisher/Dockerfile',
    # optional addon sources (kept from the previous manifest)
    'addons/staff-directory/GITHUB-DESKTOP.ru.md',
    'addons/staff-directory/LICENSE',
    'addons/staff-directory/README.md',
    'addons/staff-directory/README.ru.md',
    'addons/staff-directory/TEST-RESULTS.txt',
    'addons/staff-directory/acceptance.py',
    'addons/staff-directory/acceptance.sh',
    'addons/staff-directory/answers_bridge.py',
    'addons/staff-directory/collector.py',
    'addons/staff-directory/credentials.py',
    'addons/staff-directory/device_origin.py',
    'addons/staff-directory/device_snapshot.py',
    'addons/staff-directory/disable-addon.sh',
    'addons/staff-directory/docker_adapter.py',
    'addons/staff-directory/install.sh',
    'addons/staff-directory/provision.py',
    'addons/staff-directory/server_support.py',
    'addons/staff-directory/staff_directory.py',
    'addons/staff-directory/test_cloud.py',
    'addons/staff-directory/test_origin.py',
]

manifest = json.loads(path.read_text())
files = manifest.get('files', {})
for name in list(files):
    if name not in RUNTIME_FILES:
        del files[name]
        print('Removed stale entry:', name)
for name in RUNTIME_FILES:
    target = (root / name).resolve()
    if not target.is_relative_to(root):
        raise SystemExit('Unsafe manifest path')
    if not target.is_file():
        raise SystemExit('Runtime file missing: ' + name)
    data = target.read_bytes()
    if b'\r\n' in data:
        # Guard against the Windows CRLF/LF drift that broke SOURCE_COMMIT
        # verification on Linux: git stores LF, raw.githubusercontent.com
        # serves LF, so the hashed bytes must be LF too.
        data = data.replace(b'\r\n', b'\n')
        target.write_bytes(data)
        print('Normalized CRLF to LF:', name)
    files[name] = hashlib.sha256(data).hexdigest()
manifest['files'] = dict(sorted(files.items()))
path.write_text(json.dumps(manifest, indent=2) + '\n')
print('Updated installer/sources.json:', len(files), 'files; commit the manifest together with sources.')


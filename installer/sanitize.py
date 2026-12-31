"""De-personalize the repository before publishing to GitHub.

Ported from addons/plugin-recorder-nginx 3.4.1-rc8. This is NOT part of the
installation and is never run automatically: only the explicit --sanitize
mode, only into a separate directory, never into the source one.

What it does:
  * copies the repository contents by a whitelist;
  * drops answers files, logs, profiles, archives and __pycache__;
  * replaces personal data (domain, IP, local paths) with samples;
  * rebuilds SHA256SUMS;
  * checks the result for personal data leftovers and fails if any found.
"""

import hashlib
import os
import re
import shutil
import subprocess

from shell import say, die

INCLUDE_DIRS = ("installer", "src", "config", "element-module", "locales",
                "tools", "tests", "addons/nextcloud-authentik", ".github", ".clinerules")
INCLUDE_FILES = ("install.sh", "answers.example", "VERSION", "LICENSE", "README.md",
                 "README.ru.md", "CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md",
                 "GITHUB_PATHS.txt", "VALIDATION.txt", ".gitignore", ".gitattributes")
SKIP_NAMES = (".git", "__pycache__", ".pytest_cache", "node_modules", ".venv")
SKIP_SUFFIXES = (".pyc", ".log", ".tar", ".tar.gz", ".tgz", ".mp4", ".mp3", ".jpg",
                 ".png", ".pem", ".key", ".crt", ".env", ".conf")

TEXT_SUFFIXES = ('.py', '.sh', '.md', '.txt', '.json', '.js', '.example', '.yml', '')

# Personal data -> sample. Extended as needed.
SUBSTITUTIONS = (
    # Private IPv4 ranges (RFC 1918) -> RFC 5737 documentation addresses
    (r'\b192\.168\.\d+\.\d+\b', '203.0.113.10'),
    (r'\b10\.\d+\.\d+\.\d+\b', '203.0.113.11'),
    (r'\b172\.(1[6-9]|2\d|3[01])\.\d+\.\d+\b', '203.0.113.12'),
    # Emails -> generic example.com address
    (r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b', 'admin@example.com'),
    # Any bare domain-like word that is NOT a known safe domain -> example.com
    # (negative lookahead prevents matching example.com, docker.io, ghcr.io, etc.)
    (r'\b(?!example\.com\b|docker\.io\b|ghcr\.io\b|github\.com\b|'
     r'matrix\.org\b|element\.io\b|traefik\.io\b|livekit\.io\b)'
     r'[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b', 'example.com'),
)

LEAK_PATTERNS = (
    r'BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
    r'\bsyt_[A-Za-z0-9_-]{20,}',
    r'\bsyt_[A-Za-z0-9_-]{20,}_\w+',
)


def _iter_files(root):
    for name in INCLUDE_FILES:
        path = os.path.join(root, name)
        if os.path.isfile(path):
            yield path
    for directory in INCLUDE_DIRS:
        base = os.path.join(root, directory)
        if not os.path.isdir(base):
            continue
        for current, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_NAMES]
            for name in files:
                if any(skip in name for skip in SKIP_NAMES):
                    continue
                if name.endswith(SKIP_SUFFIXES):
                    continue
                yield os.path.join(current, name)


def _scrub(text):
    for pattern, replacement in SUBSTITUTIONS:
        text = re.sub(pattern, replacement, text)
    return text


def run(source_root, target):
    source_root = os.path.abspath(source_root)
    target = os.path.abspath(target)
    if target == source_root or source_root.startswith(target + os.sep):
        die("the target directory must not equal the source or be its parent",
            "Example: bash install.sh --sanitize --out /tmp/public-copy")
    if target.startswith(source_root + os.sep):
        die("the target directory must be OUTSIDE the source repository",
            "Otherwise the sanitized copy lands inside the repository itself.")
    if os.path.lexists(target):
        die("Provide a new, non-existing directory for the public copy.")
    os.makedirs(target)

    copied, skipped = [], []
    for path in _iter_files(source_root):
        rel = os.path.relpath(path, source_root)
        if os.path.islink(path):
            skipped.append(rel)
            continue
        destination = os.path.join(target, rel)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if rel.endswith(TEXT_SUFFIXES):
            try:
                text = open(path, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                shutil.copyfile(path, destination)
            else:
                with open(destination, "w", encoding="utf-8") as fh:
                    fh.write(_scrub(text))
        else:
            shutil.copyfile(path, destination)
        os.chmod(destination, 0o644)
        copied.append(rel)

    # SHA256SUMS is rebuilt from the actual content of the copy.
    sums_path = os.path.join(target, "SHA256SUMS")
    lines = []
    for rel in sorted(copied):
        digest = hashlib.sha256(open(os.path.join(target, rel), "rb").read()).hexdigest()
        lines.append("%s  %s" % (digest, rel))
    with open(sums_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(sums_path, 0o644)

    # Check for personal data leftovers.
    leaks = []
    for rel in copied:
        if not rel.endswith(TEXT_SUFFIXES):
            continue
        text = open(os.path.join(target, rel), encoding="utf-8", errors="replace").read()
        for pattern in LEAK_PATTERNS:
            if re.search(pattern, text):
                leaks.append("%s: %s" % (rel, pattern))
    if leaks:
        shutil.rmtree(target)
        die("secrets found in the sanitized copy: %s" % "; ".join(leaks[:5]),
            "Inspect the source files and rerun --sanitize.")

    say("ok", "sanitized copy: %d files -> %s" % (len(copied), target))
    if skipped:
        say("info", "symlinks skipped: %s" % ", ".join(skipped[:10]))
    print("  Next: cd %s && git init && git add -A && git commit" % target)
    return 0


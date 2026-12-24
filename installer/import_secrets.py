"""Import bot passwords from an existing installation into 0600 files.

Ported from addons/plugin-recorder-nginx 3.4.1-rc8 and adapted to the
monolith: the 0.1 installer kept worker passwords in config/worker-accounts.json
and in container env. Starting with 0.2, passwords live as separate 0600
files (<INSTALL_DIR>/config/secrets/bot-N.password); this mode moves them
there without changing the Synapse accounts.

Sources, in priority order; for each account the first one that produced a
password wins:
  1. RECORDER_BOT_PASSWORD_DIR/bot-N.password (already imported) - keep
  2. RECORDER_BOT_PASSWORD_FILES from the answers
  3. <INSTALL_DIR>/config/secrets/bot-N.password of this installation
  4. <INSTALL_DIR>/config/worker-accounts.json of the old installation
     (with passwords)
  5. the answers.conf.generated.json sidecar of the old installation
     (RECORDER_PASSWORD)
  6. docker inspect of recorder-p44 / rec-worker-* / recorder containers:
     env REC_PASS / RECORDER_PASSWORD / PASSWORD

stdout prints only the paths of written files, never the passwords.
"""

import json
import os
import stat

import shell
from shell import say

PASSWORD_KEYS = ("RECORDER_PASSWORD", "REC_PASS", "PASSWORD", "RECORDER_BOT_PASSWORD")
ENV_CONTAINERS = ("recorder-p44", "rec-recorder", "recorder")


def _read_one_line(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
                return None
            data = fh.read(4096)
    except OSError:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return lines[0] if len(lines) == 1 else None


def _docker_env(container):
    return shell.container_env(container)


def _candidates(count):
    seen = []
    for name in shell.all_containers():
        if name in ENV_CONTAINERS or name.startswith("rec-worker-"):
            seen.append(name)
    return seen


def run(a, root, users):
    """a: answers object; root: INSTALL_DIR; users: list of bot local names.

    Returns (found, written, list of paths).
    """
    import answers as answers_mod

    target_dir = a.raw("RECORDER_BOT_PASSWORD_DIR")
    if not target_dir or answers_mod.is_auto(target_dir):
        target_dir = os.path.join(str(root), "config", "secrets")
    os.makedirs(target_dir, exist_ok=True)
    os.chmod(target_dir, 0o700)

    explicit = []
    try:
        explicit = a.passwords()
    except answers_mod.AnswersError as exc:
        say("err", str(exc))
        return 0, 0, []

    accounts_file = os.path.join(str(root), "config", "worker-accounts.json")
    legacy_accounts = []
    try:
        with open(accounts_file, encoding="utf-8") as fh:
            legacy_accounts = json.load(fh)
        if not isinstance(legacy_accounts, list):
            legacy_accounts = []
    except (OSError, ValueError):
        legacy_accounts = []

    sidecar = os.path.join(os.path.dirname(os.path.abspath(a.source or ".")),
                           os.path.basename(a.source or "answers.conf") + ".generated.json")
    sidecar_password = ""
    try:
        with open(sidecar, encoding="utf-8") as fh:
            sidecar_password = json.load(fh).get("RECORDER_PASSWORD") or ""
    except (OSError, ValueError):
        sidecar_password = ""

    docker_passwords = {}
    for container in _candidates(len(users)):
        env = _docker_env(container)
        for key in PASSWORD_KEYS:
            value = env.get(key) or ""
            if value:
                docker_passwords.setdefault(container, value)

    written, paths, found = 0, [], 0
    for index, user in enumerate(users, 1):
        name = "bot-%d.password" % index
        destination = os.path.join(target_dir, name)
        if os.path.isfile(destination):
            found += 1
            paths.append(destination)
            continue
        password = ""
        source = ""
        if explicit and index <= len(explicit):
            password, source = explicit[index - 1], "answers"
        elif index <= len(legacy_accounts) and legacy_accounts[index - 1].get("password"):
            password = legacy_accounts[index - 1]["password"]
            source = "worker-accounts.json"
        elif index == 1 and sidecar_password:
            password, source = sidecar_password, os.path.basename(sidecar)
        else:
            for container, value in docker_passwords.items():
                if str(index) in ("1",) or container.endswith("-%d" % index):
                    password, source = value, "env " + container
                    break
        if not password:
            continue
        found += 1
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(password + "\n")
        written += 1
        paths.append(destination)
        say("ok", "%s <- %s (mode 0600)" % (destination, source))

    say("info", "passwords found: %d of %d; written: %d into %s"
        % (found, len(users), written, target_dir))
    if found < len(users):
        say("warn", "not every password was found. Create the missing files manually: "
            "install -m 600 /dev/null %s/bot-N.password && nano %s/bot-N.password"
            % (target_dir, target_dir))
    return found, written, paths


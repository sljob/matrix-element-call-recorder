"""Import bot passwords from an existing (monolith / Traefik-plugin) install.

Why: the rc3 stand failed with "@spk: Synapse rejected the login" because the
password of the already working recorder bot lived in the OLD stack's env or
answers file and nobody could tell where. This mode finds it and writes one
0600 file per account into RECORDER_BOT_PASSWORD_DIR (default
/root/recorder-secrets) -- OUTSIDE PLUGIN_DIR, because the installer writes
its own working copies into <PLUGIN_DIR>/secrets.

Sources, in order; the first that yields a password for an account wins:
  1. RECORDER_BOT_PASSWORD_DIR/bot-N.password (already imported) -> kept
  2. a previous answers file named by RECORDER_LEGACY_ANSWERS (or auto-found)
     -> RECORDER_BOT_PASSWORDS / _JSON / _FILES of that file
  3. /tmp/stand/**/worker-accounts.json  [{user, password}, ...]
  4. docker inspect <container>: RECORDER_PASSWORD / REC_PASS / PASSWORD of
     containers whose image or name matches recorder|p44|p63

Nothing is printed to stdout except the file paths that were written.
"""
import glob
import json
import os
import re
import stat
import subprocess
import sys

import answers
import shell
from shell import say, tr

PASSWORD_KEYS = ("RECORDER_PASSWORD", "REC_PASS", "PASSWORD", "RECORDER_BOT_PASSWORD")


def _localpart(user):
    return user[1:].split(":", 1)[0] if user.startswith("@") else user.split(":", 1)[0]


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
    try:
        out = subprocess.run(["docker", "inspect", container], capture_output=True,
                             text=True, timeout=15, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    try:
        item = json.loads(out)[0]
    except (ValueError, IndexError, KeyError):
        return {}
    env = {}
    for line in item.get("Config", {}).get("Env", []) or []:
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env


def _docker_candidates():
    try:
        out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}"],
                             capture_output=True, text=True, timeout=15, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        name, image = line.split("\t", 1)
        if re.search(r"recorder|rec-|p44|p63|observer", name + " " + image, re.I):
            found.append(name)
    return found


def _from_legacy_answers(a, users):
    """Passwords from an older answers file (monolith / Traefik plugin)."""
    candidates = []
    explicit = a.s("RECORDER_LEGACY_ANSWERS", "")
    if explicit:
        candidates.append(explicit)
    else:
        patterns = ["/root/*.env", "/matrix/*.env", "/matrix/config/*.env", "/matrix/*/*.env",
                    "/opt/recorder-plugin/*.env", "/root/*/answers*.env", "/root/*/*.env"]
        for pattern in patterns:
            candidates.extend(sorted(glob.glob(pattern)))
    for path in candidates:
        if os.path.abspath(path) == os.path.abspath(a.source):
            continue
        try:
            old = answers.Answers.load(path)
            pw = list(old.passwords())
        except Exception:
            continue
        old_users = [u for u in (old.s("RECORDER_BOT_USERS", "") or "").split(",") if u.strip()]
        if not pw:
            continue
        result = {}
        for i, user in enumerate(users):
            lp = _localpart(user)
            # positional match first, then by localpart
            if i < len(pw) and (not old_users or _localpart(old_users[i].strip()) == lp):
                result[user] = pw[i]
            else:
                for j, ou in enumerate(old_users):
                    if _localpart(ou.strip()) == lp and j < len(pw):
                        result[user] = pw[j]
                        break
        if result:
            return result, path
    return {}, None


def _from_accounts_json(users):
    roots = ["/matrix", "/opt", "/root", "/srv"]
    extra = os.environ.get("RECORDER_SEARCH_ROOT", "")
    if extra and extra not in roots:
        roots.append(extra)
    paths = set()
    for root in roots:
        if os.path.isdir(root):
            paths.update(glob.glob(os.path.join(root, "**", "worker-accounts.json"), recursive=True))
    for path in sorted(paths):
        try:
            data = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = data if isinstance(data, list) else data.get("accounts", []) if isinstance(data, dict) else []
        table = {}
        for item in items:
            if isinstance(item, dict) and item.get("user") and item.get("password"):
                table[_localpart(str(item["user"]))] = str(item["password"])
        hit = {u: table[_localpart(u)] for u in users if _localpart(u) in table}
        if hit:
            return hit, path
    return {}, None


def _from_docker(users):
    envs = [_docker_env(c) for c in _docker_candidates()]
    hit = {}
    for user in users:
        lp = _localpart(user).lower()
        for env in envs:
            owner = (env.get("RECORDER_USER") or env.get("REC_USER") or env.get("USER") or "").lower()
            owner = owner.lstrip("@").split(":", 1)[0]
            if owner and owner != lp:
                continue
            for key in PASSWORD_KEYS:
                if env.get(key):
                    hit[user] = env[key]
                    break
            if user in hit:
                break
    return hit


def run(a, plan):
    users = plan["users"]
    target_dir = a.s("RECORDER_BOT_PASSWORD_DIR", "") or "/root/recorder-secrets"
    say("step", tr("Импорт паролей ботов из существующей установки", "Import bot passwords from an existing install"))
    say("info", "каталог назначения: %s" % target_dir)
    print()

    found = {}
    report = []
    # 1. already imported
    for i, user in enumerate(users, 1):
        path = os.path.join(target_dir, "bot-%d.password" % i)
        existing = _read_one_line(path)
        if existing:
            found[user] = existing
            report.append((user, path, "keeps"))
    # 2/3/4
    if len(found) < len(users):
        missing = [u for u in users if u not in found]
        for label, fn in (("answers", _from_legacy_answers), ("worker-accounts.json", _from_accounts_json)):
            hit, src = fn(a, missing) if label == "answers" else fn(missing)
            for user, pw in hit.items():
                if user not in found:
                    found[user] = pw
                    report.append((user, src, label))
            missing = [u for u in users if u not in found]
        if missing:
            for user, pw in _from_docker(missing).items():
                found[user] = pw
                report.append((user, "docker inspect", "container env"))

    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    os.chmod(target_dir, 0o700)
    for i, user in enumerate(users, 1):
        path = os.path.join(target_dir, "bot-%d.password" % i)
        if user not in found:
            continue
        if any(r[0] == user and r[2] == "keeps" for r in report):
            continue
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(found[user].rstrip("\n") + "\n")
        os.chmod(path, 0o600)

    print()
    for user, src, how in report:
        say("ok", "%s <- %s (%s)" % (user, src, how))
    missing = [u for u in users if u not in found]
    for i, user in enumerate(users, 1):
        if user in missing:
            say("warn", "%s: пароль не найден. Создайте файл сами:" % user)
            print("  install -m 600 /dev/null %s/bot-%d.password && nano %s/bot-%d.password"
                  % (target_dir, i, target_dir, i))
    print()
    if missing:
        say("warn", "файлы создаются ВНЕ %s (установщик сам пишет рабочие копии туда)" % plan["plugin_dir"])
        return 1
    say("ok", "все пароли на месте; в файле ответов достаточно:")
    print('  RECORDER_BOT_PASSWORD_DIR="%s"' % target_dir)
    print('  RECORDER_BOT_PASSWORD_FILES=""   # или не задавать вовсе')
    return 0

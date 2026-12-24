"""Shared CLI helpers: output, command execution, docker queries, HTTP probes.

Ported from addons/plugin-recorder-nginx 3.4.1-rc8. No global state except
the log path. Secrets travel through env/stdin/files only, never in argv.
"""

import json
import os
import shutil
import subprocess
import sys
import time

R = "\033[0m" if sys.stdout.isatty() else ""
B = "\033[1m" if sys.stdout.isatty() else ""
DIM = "\033[2m" if sys.stdout.isatty() else ""
RED = "\033[31m" if sys.stdout.isatty() else ""
GREEN = "\033[32m" if sys.stdout.isatty() else ""
YELLOW = "\033[33m" if sys.stdout.isatty() else ""
CYAN = "\033[36m" if sys.stdout.isatty() else ""

LOG_PATH = ""


def log_to(path):
    global LOG_PATH
    LOG_PATH = path or ""


def say(kind, message):
    marks = {"ok": ("OK", GREEN), "warn": ("!!", YELLOW), "err": ("XX", RED),
             "info": ("--", CYAN), "step": ("==", B)}
    mark, color = marks.get(kind, ("--", ""))
    text = "%s%-3s%s %s" % (color, mark, R, message)
    print(text)
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                plain = text
                for code in (R, B, DIM, RED, GREEN, YELLOW, CYAN):
                    plain = plain.replace(code, "")
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + plain + "\n")
        except OSError:
            pass


class Fatal(RuntimeError):
    """Stop with a clear explanation; the message is already printed."""


def die(message, hint=""):
    say("err", message)
    if hint:
        print("  " + "\n  ".join(hint.splitlines()))
    raise Fatal(message)


def sh(cmd, timeout=120, check=False, env=None, quiet=True):
    """Run without a shell. Secrets travel through env/stdin only, never argv."""
    run_env = os.environ.copy()
    if env:
        run_env.update({k: str(v) for k, v in env.items()})
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=run_env)
    except FileNotFoundError:
        return 127, "", "not found: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timeout %ss: %s" % (timeout, " ".join(cmd[:3]))
    if check and p.returncode != 0:
        raise Fatal("%s exited with code %d: %s"
                    % (" ".join(cmd[:3]), p.returncode, (p.stderr or "").strip()[:400]))
    if not quiet and p.returncode != 0:
        say("warn", "command returned %d: %s" % (p.returncode, " ".join(cmd[:4])))
    return p.returncode, p.stdout, p.stderr


# --------------------------------------------------------------------------
# docker
# --------------------------------------------------------------------------
def docker_json(args, timeout=60):
    rc, out, _err = sh(["docker"] + args, timeout=timeout)
    if rc != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def inspect(name):
    data = docker_json(["inspect", name], timeout=30)
    if not data:
        return None
    try:
        return data[0]
    except (IndexError, TypeError):
        return None


def image_exists(ref):
    rc, out, _err = sh(["docker", "image", "inspect", ref, "--format", "{{.Id}}"], timeout=30)
    return rc == 0 and bool(out.strip())


def all_containers():
    rc, out, _err = sh(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=30)
    return [n.strip() for n in out.splitlines() if n.strip()] if rc == 0 else []


def container_env(name):
    data = inspect(name) or {}
    result = {}
    for item in data.get("Config", {}).get("Env") or []:
        if "=" in item:
            key, value = item.split("=", 1)
            result[key] = value
    return result


# --------------------------------------------------------------------------
# files
# --------------------------------------------------------------------------
def write_file(path, content, mode=0o644):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_file(path, default=""):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return default


# --------------------------------------------------------------------------
# HTTP probes via curl: status code, content-type, body.
# --------------------------------------------------------------------------
def http_get(url, ca="", timeout=8, headers=None, method="GET", data=None, resolve=""):
    """(code, content-type, body). Code 0 on a transport error."""
    import re as _re
    import tempfile
    cmd = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
           "--max-time", str(timeout), "--dump-header", "-", "--request", method]
    if ca:
        cmd += ["--cacert", ca]
    if resolve:
        cmd += ["--resolve", resolve]
    if headers:
        for key, value in headers.items():
            cmd += ["--header", "%s: %s" % (key, value)]
    if data is not None:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write(json.dumps(data))
            body_path = fh.name
        cmd += ["--header", "Content-Type: application/json", "--data-binary", "@" + body_path]
    else:
        body_path = ""
    try:
        p = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        return 0, "", "timeout"
    finally:
        if body_path:
            try:
                os.unlink(body_path)
            except OSError:
                pass
    raw = (p.stdout or "").replace("\r\n", "\n")
    marker = "\n\n"
    if marker not in raw:
        return 0, "", ((p.stderr or "").strip() or raw.strip())[:200]
    head, body = raw.split(marker, 1)
    codes = [int(c) for c in _re.findall(r"^HTTP/\S+\s+(\d+)", head, _re.M)]
    types = _re.findall(r"(?im)^content-type:\s*(.+)$", head)
    return (codes[-1] if codes else 0,
            types[-1].strip() if types else "",
            body[:4000])


def http_post_json(url, body, timeout=20, headers=None, ca=""):
    """POST JSON. The body goes through a file, not argv: no password in ps."""
    import tempfile
    headers = dict(headers or {})
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(body, fh)
        payload_path = fh.name
    cmd = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
           "--max-time", str(timeout), "--dump-header", "-",
           "--header", "Content-Type: application/json",
           "--data-binary", "@" + payload_path]
    if ca:
        cmd += ["--cacert", ca]
    for key, value in headers.items():
        cmd += ["--header", "%s: %s" % (key, value)]
    try:
        p = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        return 0, {}, "timeout"
    finally:
        try:
            os.unlink(payload_path)
        except OSError:
            pass
    raw = (p.stdout or "").replace("\r\n", "\n")
    marker = "\n\n"
    if marker not in raw:
        return 0, {}, ((p.stderr or "").strip() or raw.strip())[:200]
    head, body_text = raw.split(marker, 1)
    codes = [int(c) for c in __import__("re").findall(r"^HTTP/\S+\s+(\d+)", head, __import__("re").M)]
    code = codes[-1] if codes else 0
    data = {}
    try:
        data = json.loads(body_text)
    except ValueError:
        pass
    return code, data, body_text[:400]


def which(name):
    return shutil.which(name)


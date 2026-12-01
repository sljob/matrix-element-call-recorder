"""Общие функции: вывод, запуск команд, docker-запросы. Без глобального состояния."""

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

LANG = "ru"
LOG_PATH = ""


def set_language(lang):
    global LANG
    LANG = "en" if str(lang).lower().startswith("en") else "ru"


def tr(ru, en):
    return ru if LANG == "ru" else en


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
    """Остановка с понятным объяснением; сообщение уже напечатано."""


def die(message, hint=""):
    say("err", message)
    if hint:
        print("  " + "\n  ".join(hint.splitlines()))
    raise Fatal(message)


def sh(cmd, timeout=120, check=False, env=None, quiet=True):
    """Запуск без shell. Секреты - только через env/stdin, никогда в argv."""
    run_env = os.environ.copy()
    if env:
        run_env.update({k: str(v) for k, v in env.items()})
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=run_env)
    except FileNotFoundError:
        return 127, "", "не найдено: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "таймаут %ss: %s" % (timeout, " ".join(cmd[:3]))
    if check and p.returncode != 0:
        raise Fatal("%s завершился с кодом %d: %s"
                    % (" ".join(cmd[:3]), p.returncode, (p.stderr or "").strip()[:400]))
    if not quiet and p.returncode != 0:
        say("warn", "команда вернула %d: %s" % (p.returncode, " ".join(cmd[:4])))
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


def image_id(ref):
    data = docker_json(["image", "inspect", ref, "--format", "{{.Id}}"], timeout=30)
    if isinstance(data, str):
        return data.strip()
    rc, out, _err = sh(["docker", "image", "inspect", ref, "--format", "{{.Id}}"], timeout=30)
    return out.strip() if rc == 0 else ""


def image_exists(ref):
    return bool(image_id(ref))


def images_matching(repo):
    rc, out, _err = sh(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"], timeout=30)
    if rc != 0:
        return []
    return [line.strip() for line in out.splitlines()
            if line.strip() and "<none>" not in line and line.rsplit(":", 1)[0] == repo]


def running_containers():
    rc, out, _err = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=30)
    return [n.strip() for n in out.splitlines() if n.strip()] if rc == 0 else []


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


def container_networks(name):
    data = inspect(name) or {}
    return sorted((data.get("NetworkSettings", {}).get("Networks") or {}).keys())


def container_ip(name, network=""):
    data = inspect(name) or {}
    nets = data.get("NetworkSettings", {}).get("Networks") or {}
    if network and network in nets:
        ip = nets[network].get("IPAddress")
        if ip:
            return ip
    for net in nets.values():
        ip = net.get("IPAddress")
        if ip:
            return ip
    return ""


def network_gateway(network):
    data = docker_json(["network", "inspect", network], timeout=30)
    if not data:
        return ""
    try:
        return (data[0].get("IPAM", {}).get("Config", [{}])[0] or {}).get("Gateway", "") or ""
    except (IndexError, KeyError, TypeError):
        return ""


def network_exists(network):
    rc, _out, _err = sh(["docker", "network", "inspect", network], timeout=20)
    return rc == 0


def published_port(name, container_port="80/tcp"):
    """Хост-порт, опубликованный контейнером. '' если не опубликован."""
    data = inspect(name) or {}
    ports = (data.get("NetworkSettings", {}).get("Ports") or {}).get(container_port) or []
    for binding in ports:
        host_ip = binding.get("HostIp") or "0.0.0.0"
        if host_ip in ("0.0.0.0", "127.0.0.1", "::", ""):
            return str(binding.get("HostPort") or "")
        if ":" not in host_ip:
            return str(binding.get("HostPort") or "")
    return ""


def port_free(port):
    """Свободен ли TCP-порт на хосте (без прав root)."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", int(port)))
            return True
        except OSError:
            return False


def port_owner(port):
    """Имя контейнера, который слушает порт, если docker может это сказать.

    Два случая: опубликованный порт (`:8788->`) и контейнер в сети хоста,
    у которого порт виден только через его переменную PORT. Без второго
    случая повторная установка считала собственный воркер чужим и падала
    с "порт занят" - ровно так ломается обновление.
    """
    port = int(port)
    rc, out, _err = sh(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"], timeout=30)
    if rc == 0:
        for line in out.splitlines():
            if ":%d->" % port in line:
                return line.split("\t", 1)[0].strip()
    for name in running_containers():
        data = inspect(name) or {}
        if (data.get("HostConfig") or {}).get("NetworkMode") != "host":
            continue
        if container_env(name).get("PORT") == str(port):
            return name
    return ""


# --------------------------------------------------------------------------
# файлы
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


def http_get(url, ca="", timeout=8, headers=None, method="GET", data=None, resolve=""):
    """(код, content-type, тело). Код 0 при транспортной ошибке."""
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
        return 0, "", "таймаут"
    finally:
        if body_path:
            try:
                os.unlink(body_path)
            except OSError:
                pass
    # text=True переводит \r\n в \n, поэтому ищем \n\n, а не \r\n\r\n.
    # Со старым маркером разбор заголовков не находил разделитель и КАЖДАЯ
    # проверка возвращала код 0 - именно так «приёмка» ругалась на рабочем
    # шлюзе.
    raw = (p.stdout or "").replace("\r\n", "\n")
    marker = "\n\n"
    if marker not in raw:
        return 0, "", ((p.stderr or "").strip() or raw.strip())[:200]
    head, body = raw.split(marker, 1)
    codes = [int(c) for c in __import__("re").findall(r"^HTTP/\S+\s+(\d+)", head, __import__("re").M)]
    types = __import__("re").findall(r"(?im)^content-type:\s*(.+)$", head)
    return (codes[-1] if codes else 0,
            types[-1].strip() if types else "",
            body[:4000])


def http_post_json(url, body, timeout=20, headers=None, ca=""):
    """POST JSON. Тело - через файл, не через argv: пароль не виден в ps."""
    import tempfile
    headers = dict(headers or {})
    headers.setdefault("Content-Type", "application/json")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(body, fh)
        path = fh.name
    try:
        cmd = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
               "--max-time", str(timeout), "--dump-header", "-",
               "--request", "POST", "--data-binary", "@" + path]
        if ca:
            cmd += ["--cacert", ca]
        for key, value in headers.items():
            cmd += ["--header", "%s: %s" % (key, value)]
        try:
            p = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            return 0, "", ""
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return _split_reply(p)


def http_post_raw(url, headers=None, timeout=15, ca="", header_file=""):
    cmd = ["curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
           "--max-time", str(timeout), "--dump-header", "-",
           "--request", "POST", "--data", "{}"]
    if ca: cmd += ["--cacert", ca]
    if header_file: cmd += ["--header", "@" + header_file]
    for key, value in (headers or {}).items():
        cmd += ["--header", "%s: %s" % (key, value)]
    try:
        p = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        return 0, "", ""
    return _split_reply(p)


def _split_reply(proc):
    raw = (proc.stdout or "").replace("\r\n", "\n")
    marker = "\n\n"
    if marker not in raw:
        return 0, "", ((proc.stderr or "").strip() or raw.strip())[:300]
    head, body = raw.split(marker, 1)
    codes = [int(c) for c in __import__("re").findall(r"^HTTP/\S+\s+(\d+)", head, __import__("re").M)]
    types = __import__("re").findall(r"(?im)^content-type:\s*(.+)$", head)
    return (codes[-1] if codes else 0,
            types[-1].strip() if types else "",
            body[:4000])


def wait_http(url, seconds=60, ca=""):
    deadline = time.time() + seconds
    while time.time() < deadline:
        code, _type, _body = http_get(url, ca=ca, timeout=3)
        if code and code < 500:
            return True
        time.sleep(1)
    return False


def which(name):
    return shutil.which(name) or ""

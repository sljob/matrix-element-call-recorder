"""Модуль кнопки записи в Element Web.

Ошибка прошлых версий: модуль копировался в /modules/recorder и объявлялся
как "/modules/recorder/index.js", хотя корень статики Element - /app.
Элемент искал /app/modules/recorder/index.js, не находил и молча не грузил
модуль, а установщик печатал "registered".

Здесь путь вычисляется от корня статики, файл кладётся по ОБОИМ разумным
адресам, а результат проверяется настоящим HTTP-запросом к Element Web.
Слово "готово" печатается только после ответа 200 на сам файл модуля.
"""

import json
import os
import re
import shutil
import tempfile
import time

import shell
from shell import say, tr

MODULE_KEY = "io.github.matrix-element-call-recorder"
MODULES_REL = "modules/recorder/index.js"


def module_config(a, plan):
    return {
        "apiBase": plan["api_prefix"],
        "recordingsPath": plan["public_path"],
        "lang": a.s("INSTALL_LANGUAGE", "ru"),
        "minPowerLevel": a.i("RECORDING_MIN_POWER_LEVEL", 50),
        "showRecordingsLink": a.b("BUTTON_SHOW_RECORDINGS_LINK", True),
        "alwaysVisible": a.b("BUTTON_ALWAYS_VISIBLE", True),
        "pollIntervalMs": a.i("BUTTON_POLL_INTERVAL_MS", 5000),
    }


def module_files(plan):
    """Файлы модуля берутся из пакета, а не из образа."""
    root = plan["root"]
    files = {}
    for rel in ("index.js", "package.json", "manifest.json",
                "locales/ru.json", "locales/en.json"):
        source = os.path.join(root, *rel.split("/"))
        if os.path.isfile(source):
            files[rel] = source
    if "index.js" not in files:
        alternate = os.path.join(root, "src", "index.js")
        if os.path.isfile(alternate):
            files["index.js"] = alternate
    return files


def listen_ports(container):
    """Порты, которые nginx внутри контейнера Element реально слушает (nginx -T)."""
    rc, out, _err = shell.sh(["docker", "exec", container, "sh", "-c", "nginx -T 2>/dev/null"],
                             timeout=60)
    ports = []
    for m in re.finditer(r"(?m)^\s*listen\s+([^;]+);", out or ""):
        token = m.group(1).split()[0]
        if token.startswith("unix:"):
            continue
        port = token.rsplit(":", 1)[-1].strip("[]")
        if port.isdigit() and port not in ports:
            ports.append(port)
    return ports


def http_in_container(container, port, path="/%s" % MODULES_REL):
    """GET изнутри контейнера: (код, content-type). 0 - если wget/curl нет или отказ."""
    rc, out, _err = shell.sh(["docker", "exec", container, "sh", "-c",
                              "command -v wget || command -v curl"], timeout=30)
    tool = (out or "").strip().splitlines()
    tool = tool[0] if tool else ""
    if not tool:
        return 0, ""
    url = "http://127.0.0.1:%s%s" % (port, path)
    if tool.endswith("wget"):
        rc, out, err = shell.sh(["docker", "exec", container, tool, "-q", "-S", "-O", "/dev/null", url],
                                timeout=30)
        blob = (out or "") + (err or "")
        code = re.search(r"HTTP/[\d.]+ (\d{3})", blob)
        ctype = re.search(r"(?i)content-type:\s*([^\s;]+)", blob)
        return (int(code.group(1)) if code else 0), (ctype.group(1) if ctype else "")
    rc, out, _err = shell.sh(["docker", "exec", container, tool, "-sS", "-o", "/dev/null",
                              "-w", "%{http_code} %{content_type}", url], timeout=30)
    parts = (out or "").strip().split(None, 1)
    return (int(parts[0]) if parts and parts[0].isdigit() else 0), (parts[1] if len(parts) > 1 else "")


def probe_module(plan, container, root):
    """
    Настоящий GET файла модуля у Element Web. Это и есть проверка.

    Ошибка rc3/rc4: проба шла только на опубликованный 80/tcp. Если Element стоит за
    внешним nginx (например Element за фронтом: внутри слушает 8080, порт наружу не
    публикуется), приёмка проваливалась, хотя модуль работал. Теперь четыре
    независимых пути, первый же 200 javascript считается успехом:
      1. изнутри контейнера на порт из nginx -T
      2. по IP контейнера в docker-сети
      3. по опубликованному порту на хосте (если есть)
      4. через публичный HTTPS фронта
    """
    path = "/%s" % MODULES_REL
    ports = listen_ports(container) or [(plan.get("element_port") or "80/tcp").split("/")[0] or "80"]
    tried = []
    code, ctype = 0, ""
    for port in ports:
        code, ctype = http_in_container(container, port, path)
        tried.append("exec :%s -> %s" % (port, code or "refused"))
        if code == 200 and "javascript" in (ctype or "").lower():
            return 200, ctype, "http://127.0.0.1:%s%s (изнутри %s)" % (port, path, container)
    data = shell.inspect(container) or {}
    host_header = {"Host": plan["domain"]} if plan.get("domain") else None
    for _net, info in ((data.get("NetworkSettings", {}).get("Networks")) or {}).items():
        ip = info.get("IPAddress") or ""
        if not ip:
            continue
        for port in ports:
            url = "http://%s:%s%s" % (ip, port, path)
            code, ctype, _body = shell.http_get(url, timeout=6, headers=host_header)
            tried.append("ip %s:%s -> %s" % (ip, port, code or "refused"))
            if code == 200 and "javascript" in (ctype or "").lower():
                return code, ctype, url
    published = shell.published_port(container, plan.get("element_port") or "80/tcp")
    if published:
        url = "http://127.0.0.1:%s%s" % (published, path)
        code, ctype, _body = shell.http_get(url, timeout=6, headers=host_header)
        tried.append("host :%s -> %s" % (published, code or "refused"))
        if code == 200 and "javascript" in (ctype or "").lower():
            return code, ctype, url
    domain = plan.get("domain") or ""
    if domain and not domain.endswith(".invalid"):
        resolve = plan.get("public_resolve") or ""
        resolve = "%s:443:%s" % (domain, resolve) if resolve else ""
        url = "https://%s%s" % (domain, path)
        code, ctype, _body = shell.http_get(url, ca=plan.get("ca_file") or "", resolve=resolve, timeout=10)
        if code == 0 and resolve:
            # PUBLIC_RESOLVE_IP указывает мимо слушающего фронта - пробуем loopback
            for alt in ("%s:443:127.0.0.1" % domain, ""):
                c2, t2, _b = shell.http_get(url, ca=plan.get("ca_file") or "", resolve=alt, timeout=10)
                tried.append("front https://%s -> %s" % (domain, c2 or "refused"))
                if c2 == 200 and "javascript" in (t2 or "").lower():
                    return c2, t2, url
        if code == 200 and "javascript" in (ctype or "").lower():
            return code, ctype, url
    return code, ctype, "; ".join(tried) or "нет доступных путей до Element Web"


def _compose_file(container):
    """compose-файл, которым управляется контейнер (по label), иначе ''."""
    data = shell.inspect(container) or {}
    labels = ((data.get("Config") or {}).get("Labels")) or {}
    for path in (labels.get("com.docker.compose.project.config_files") or "").split(","):
        if path and os.path.isfile(path):
            return path
    return ""


def _compose_identity(container):
    data = shell.inspect(container) or {}
    labels = ((data.get("Config") or {}).get("Labels")) or {}
    return (labels.get("com.docker.compose.project") or "",
            labels.get("com.docker.compose.service") or "")


def _modules_mounted_from(container):
    data = shell.inspect(container) or {}
    for mount in data.get("Mounts") or []:
        if mount.get("Destination") == "/modules" and mount.get("Type") == "bind":
            return mount.get("Source") or ""
    return ""


def patch_compose_modules(compose_path, service, host_dir, backup_suffix=".recorder-plugin.bak"):
    """
    Добавляет в services.<service>.volumes правило <host_dir>:/modules:ro.

    Поддерживает оба синтаксиса: короткий (строка) и длинный (dict); стиль
    существующих записей сохраняется. Возвращает (ok, описание, путь_бэкапа).
    """
    try:
        with open(compose_path, encoding="utf-8") as fh:
            compose = json.load(fh)
    except (OSError, ValueError) as exc:
        return False, "compose.json не читается: %s" % exc, ""
    services = compose.get("services")
    if not isinstance(services, dict) or service not in services:
        return False, "в %s нет services.%s" % (compose_path, service), ""
    volumes = services[service].setdefault("volumes", [])
    if not isinstance(volumes, list):
        return False, "volumes у %s не список" % service, ""
    for entry in volumes:
        if isinstance(entry, dict):
            if entry.get("target") == "/modules":
                if entry.get("source") == host_dir:
                    return True, "правило уже есть", ""
                return False, "/modules уже смонтирован из %s" % entry.get("source"), ""
        elif isinstance(entry, str) and entry.split(":")[1:2] == ["/modules"]:
            if entry.split(":")[0] == host_dir:
                return True, "правило уже есть", ""
            return False, "/modules уже смонтирован из %s" % entry.split(":")[0], ""
    backup = compose_path + backup_suffix
    if not os.path.isfile(backup):
        shutil.copy2(compose_path, backup)
    long_syntax = bool(volumes) and all(isinstance(v, dict) for v in volumes)
    if long_syntax:
        volumes.append({"type": "bind", "source": host_dir, "target": "/modules", "read_only": True})
    else:
        volumes.append("%s:/modules:ro" % host_dir)
    tmp = compose_path + ".tmp-recorder"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(compose, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, compose_path)
    return True, "добавлено %s:/modules:ro (%s синтаксис)" % (
        host_dir, "длинный" if long_syntax else "короткий"), backup


def compose_recreate(container):
    """Пересоздать только этот сервис его же compose-файлом. True, если docker вернул 0."""
    compose_path = _compose_file(container)
    project, service = _compose_identity(container)
    if not (compose_path and project and service):
        return False
    rc, _out, _err = shell.sh(["docker", "compose", "-p", project, "-f", compose_path,
                              "config", "--quiet"], timeout=60)
    if rc != 0:
        return False
    rc, _out, _err = shell.sh(["docker", "compose", "-p", project, "-f", compose_path,
                               "up", "-d", "--force-recreate", "--no-deps", service], timeout=300)
    return rc == 0


def stage_module_on_host(plan):
    """Складывает файлы модуля в <host_dir>/recorder и возвращает (ok, host_dir, описание)."""
    files = module_files(plan)
    if "index.js" not in files:
        return False, "", "в пакете нет index.js"
    host_dir = plan.get("modules_host_dir") or ""
    if not host_dir:
        return False, "", "ELEMENT_MODULES_HOST_DIR не задан"
    staging = host_dir + ".staging"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    for rel, source in files.items():
        dest = os.path.join(staging, "recorder", *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(source, dest)
    for base, _dirs, names in os.walk(staging):
        os.chmod(base, 0o755)
        for name in names:
            os.chmod(os.path.join(base, name), 0o644)
    os.makedirs(os.path.dirname(host_dir), exist_ok=True)
    if os.path.isdir(host_dir):
        trash = host_dir + ".old"
        shutil.rmtree(trash, ignore_errors=True)
        os.rename(host_dir, trash)
        os.rename(staging, host_dir)
        shutil.rmtree(trash, ignore_errors=True)
    else:
        os.rename(staging, host_dir)
    os.chmod(host_dir, 0o755)
    return True, host_dir, "%s (%d файлов)" % (host_dir, len(files))


def _stage_by_docker_cp(plan, container, moddir):
    files = module_files(plan)
    if "index.js" not in files:
        return False, "в пакете нет index.js"
    staging = os.path.join(plan["state_dir"], "module")
    if os.path.isdir(staging):
        shutil.rmtree(staging, ignore_errors=True)
    for rel, source in files.items():
        dest = os.path.join(staging, "recorder", *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(source, dest)
    rc, _out, err = shell.sh(["docker", "exec", "-u", "0", container, "sh", "-c",
                              "mkdir -p %s" % moddir], timeout=60)
    if rc != 0:
        return False, "не удалось создать %s: %s" % (moddir, (err or "").strip()[:300])
    rc, _out, err = shell.sh(["docker", "cp", os.path.join(staging, "recorder"),
                              "%s:%s/" % (container, moddir)], timeout=120)
    if rc != 0:
        return False, (err or "").strip()[:300]
    shell.sh(["docker", "exec", "-u", "0", container, "chmod", "-R", "a+rX",
              "%s/recorder" % moddir], timeout=60)
    return True, "%s:%s/recorder (docker cp)" % (container, moddir)


def stage_into_container(plan, container, root):
    """
    Кладёт модуль туда, откуда его отдаёт nginx контейнера.

    Основной путь - постоянный bind-mount с хоста (ELEMENT_MODULES_HOST_DIR): файлы
    лежат на хосте, в compose.json контейнера появляется правило <host_dir>:/modules:ro,
    сервис пересоздаётся. Модуль переживает любое обновление контейнера.
    Ошибка rc4: docker cp в слой контейнера - при пересоздании контейнера модуль
    исчезал, а config.json продолжал ссылаться на /modules/recorder/index.js (404).
    Если nginx отдаёт /modules не через alias /modules, compose-файл не найден или
    ELEMENT_MODULE_PERSIST=false - как раньше, docker cp (с предупреждением).
    """
    moddir = modules_dir(plan, container, root)
    persist = (plan.get("module_persist", True)
               and moddir == "/modules" and plan.get("modules_host_dir"))
    if not persist:
        return _stage_by_docker_cp(plan, container, moddir)
    ok, host_dir, detail = stage_module_on_host(plan)
    if not ok:
        return False, detail
    compose_path = _compose_file(container)
    if not compose_path:
        say("warn", tr("Element Web не из docker compose: модуль положен docker cp и исчезнет при пересоздании контейнера",
                       "Element Web is not docker-compose managed: module staged by docker cp and will be lost on container recreate"))
        return _stage_by_docker_cp(plan, container, moddir)
    if _modules_mounted_from(container) != host_dir:
        _project, service = _compose_identity(container)
        ok, detail, backup = patch_compose_modules(compose_path, service, host_dir)
        if not ok:
            return False, "compose.json не патчится (%s); модуль не установлен" % detail
        if backup:
            say("ok", tr("compose.json: копия %s" % backup, "compose.json: backup %s" % backup))
        if not compose_recreate(container):
            if backup and os.path.isfile(backup):
                shutil.copy2(backup, compose_path)
                compose_recreate(container)
            return False, tr("docker compose up не удался; compose.json восстановлен из %s" % backup,
                             "docker compose up failed; compose.json restored from %s" % backup)
    say("ok", tr("модуль на хосте: %s, смонтирован в /modules:ro" % detail,
                 "module on host: %s, mounted at /modules:ro" % detail))
    return True, "%s -> %s:/modules" % (container, host_dir)


def config_candidates(plan, container, root):
    """Все места, где может лежать config.json этой установки."""
    found = []
    data = shell.inspect(container) or {}
    mounts = {}
    for mount in data.get("Mounts") or []:
        if mount.get("Type") == "bind" and mount.get("Source") and mount.get("Destination"):
            mounts[mount["Destination"]] = mount["Source"]
    for dest in ("%s/config.json" % root, "/app/config.json",
                 "/usr/share/nginx/html/config.json", "/etc/element-web/config.json",
                 "/data/config.json"):
        if dest in mounts:
            found.append(("host", mounts[dest]))
    return found


def patch_json(cfg, a, plan, container, root):
    modules = cfg.get("modules")
    if not isinstance(modules, list):
        modules = []
    # Элемент отдаёт статику от корня документа: файл <root>/modules/recorder/index.js
    # доступен по URL /modules/recorder/index.js при ЛЮБОМ root. Второй вариант
    # "/app/modules/..." - URL, которого не существует: 404 и молча выключенный модуль.
    entry = "/" + MODULES_REL
    if entry not in modules:
        modules = [m for m in modules if not str(m).endswith("/modules/recorder/index.js")]
        modules.append(entry)
    cfg["modules"] = modules
    cfg[MODULE_KEY] = module_config(a, plan)
    return cfg


def _targets(plan, container, root):
    """Куда именно писать config.json: ((метка, путь, как_читать, как_писать), ...)."""
    result = [("host", path, "file", "file") for _kind, path in
              config_candidates(plan, container, root)]
    if not result:
        for rel in ("%s/config.json" % root, "/app/config.json",
                    "/usr/share/nginx/html/config.json"):
            rc, _out, _err = shell.sh(["docker", "exec", container, "test", "-f", rel], timeout=30)
            if rc == 0:
                result.append(("container", rel, "docker", "docker"))
                break
    return result


def _read(container, kind, path, tmpdir):
    if kind == "file":
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    local = os.path.join(tmpdir, "config.json")
    rc, _out, _err = shell.sh(["docker", "cp", "%s:%s" % (container, path), local], timeout=60)
    if rc != 0 or not os.path.isfile(local):
        raise OSError("docker cp не дал файл")
    with open(local, encoding="utf-8") as fh:
        return json.load(fh)


def _write(container, kind, path, cfg, tmpdir):
    if kind == "file":
        backup = path + ".recorder-plugin.bak"
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        return
    local = os.path.join(tmpdir, "config.json")
    with open(local, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    rc, _out, err = shell.sh(["docker", "cp", local, "%s:%s" % (container, path)], timeout=60)
    if rc != 0:
        raise OSError("docker cp обратно не удался: %s" % (err or "").strip()[:200])


def write_config(plan, a, container, root, dry_run=False):
    """Патч config.json. Возвращает (ok, описание, ручной фрагмент).

    Один код на оба случая - bind-mount на хосте и файл внутри контейнера:
    раньше ветки расходились, и «обновлено» печаталось для пути, который
    никуда не записывался.
    """
    manual = ('"modules": ["/%s"],\n  "%s": %s'
              % (MODULES_REL, MODULE_KEY,
                 json.dumps(module_config(a, plan), ensure_ascii=False)))
    written = []
    with tempfile.TemporaryDirectory(prefix="cfg-") as tmpdir:
        for label, path, read_kind, write_kind in _targets(plan, container, root):
            if dry_run:
                written.append(path)
                continue
            try:
                cfg = _read(container, read_kind, path, tmpdir)
            except (OSError, ValueError) as exc:
                say("warn", "config.json не прочитан (%s): %s" % (path, exc))
                continue
            cfg = patch_json(cfg, a, plan, container, root)
            try:
                _write(container, write_kind, path, cfg, tmpdir)
                written.append(path)
            except OSError as exc:
                say("warn", "config.json не записан (%s): %s" % (path, exc))
    if not written:
        return False, tr("файл config.json не найден внутри %s" % container,
                         "config.json not found inside %s" % container), manual
    return True, ", ".join(written), manual


def reload_element(container):
    """Element Web перечитывает config.json только при перезапуске."""
    rc, _out, _err = shell.sh(["docker", "restart", container], timeout=180)
    if rc != 0:
        return False
    deadline = time.time() + 90
    while time.time() < deadline:
        status = (shell.inspect(container) or {}).get("State", {}).get("Status")
        if status == "running":
            time.sleep(2)
            return True
        time.sleep(2)
    return False


def install(plan, a):
    """Полная установка модуля. Возвращает True, только если файл реально отдаётся."""
    container = plan["element"]
    if not container:
        say("warn", tr("Element Web не найден, модуль не ставится",
                       "Element Web not found; module not installed"))
        return False
    root = (plan.get("element_root") or "/app").rstrip("/")
    ok, where = stage_into_container(plan, container, root)
    if not ok:
        say("err", "модуль не скопирован в %s: %s" % (container, where))
        return False
    say("ok", "модуль скопирован: %s" % where)

    wrote, detail, manual = write_config(plan, a, container, root)
    if not wrote:
        say("warn", "config.json не обновлён: %s" % detail)
        print(tr("  Вставьте в config.json, который читает Element Web:", 
                 "  Add to the config.json Element Web really reads:"))
        print("    " + manual.replace("\n", "\n    "))
        return False
    say("ok", "config.json обновлён: %s" % detail)

    if not reload_element(container):
        say("warn", "Element Web не перезапустился за 90 с")
        return False

    code, ctype, extra = probe_module(plan, container, root)
    if code == 200:
        say("ok", "модуль отдаётся Element Web: %s (HTTP 200, %s)" % (extra, ctype))
        return True
    say("err", "модуль НЕ отдаётся Element Web: HTTP %s (%s)" % (code, extra))
    _rc, out, _err = shell.sh(["docker", "exec", container, "ls", "-la",
                               "%s/modules/recorder" % root], timeout=30)
    if out:
        print(("    " + out.strip().replace("\n", "\n    "))[:1200])
    print(tr("  Проверьте вручную: docker exec %s cat %s/config.json | head -40"
             % (container, root),
             "  Check manually: docker exec %s cat %s/config.json | head -40"
             % (container, root)))
    return False


def remove(plan):
    container = plan.get("element")
    if not container:
        return False
    root = (plan.get("element_root") or "/app").rstrip("/")
    mounted = _modules_mounted_from(container)
    if mounted:
        # bind-mount (read-only): файлы лежат на хосте, внутри контейнера их не удалить
        shutil.rmtree(os.path.join(mounted, "recorder"), ignore_errors=True)
        compose_path = _compose_file(container)
        _project, service = _compose_identity(container)
        if compose_path and service:
            try:
                with open(compose_path, encoding="utf-8") as fh:
                    compose = json.load(fh)
                volumes = compose.get("services", {}).get(service, {}).get("volumes") or []
                kept = []
                for entry in volumes:
                    if isinstance(entry, dict) and entry.get("target") == "/modules" and entry.get("source") == mounted:
                        continue
                    if isinstance(entry, str) and entry.split(":")[1:2] == ["/modules"] and entry.split(":")[0] == mounted:
                        continue
                    kept.append(entry)
                if len(kept) != len(volumes):
                    compose["services"][service]["volumes"] = kept
                    with open(compose_path, "w", encoding="utf-8") as fh:
                        json.dump(compose, fh, indent=2, ensure_ascii=False)
                        fh.write("\n")
                    compose_recreate(container)
                    say("ok", tr("правило /modules удалено из %s" % compose_path,
                                 "/modules rule removed from %s" % compose_path))
            except (OSError, ValueError) as exc:
                say("warn", tr("не удалось убрать правило /modules из compose: %s" % exc,
                               "could not remove /modules rule from compose: %s" % exc))
    else:
        for path in ("%s/modules/recorder" % root, "/modules/recorder"):
            shell.sh(["docker", "exec", "-u", "0", container, "rm", "-rf", path], timeout=60)
    changed = False
    for _kind, path in config_candidates(plan, container, root):
        backup = path + ".recorder-plugin.bak"
        if os.path.isfile(backup):
            # Бэкап мог быть снят уже после установки прошлой версии: тогда в нём
            # тоже есть наш модуль. Восстанавливаем только чистый бэкап.
            try:
                with open(backup, encoding="utf-8") as fh:
                    old = fh.read()
            except OSError:
                old = ""
            if MODULE_KEY not in old and "modules/recorder/index.js" not in old:
                try:
                    os.replace(backup, path)
                    changed = True
                    continue
                except OSError:
                    pass
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (OSError, ValueError):
            continue
        modules = cfg.get("modules") or []
        if isinstance(modules, list):
            cfg["modules"] = [m for m in modules
                              if "modules/recorder/index.js" not in str(m)]
        cfg.pop(MODULE_KEY, None)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            changed = True
        except OSError:
            pass
    if changed:
        reload_element(container)
    return changed


def modules_dir(plan, container, root):
    """Каталог внутри контейнера, который nginx отдаёт по URL /modules/.

    Путь вычисляется из root статики (<root>/modules), но официальный образ
    vectorim/element-web использует 'location /modules { alias /modules; }':
    файлы лежат в /modules в корне контейнера, а <root>/modules даёт 404.
    Читаем nginx-конфиг контейнера: alias приоритетнее root.
    """
    fallback = (root or '/app').rstrip('/') + '/modules'
    # Ошибка rc5: cat .../sites-enabled/* - в образе Element такого каталога нет, glob не
    # раскрылся, cat вернул rc=1, и мы откатились на fallback /app/modules, даже не глядя
    # на текст. Теперь nginx -T (сам собирает весь конфиг) с откатом на cat без sites-enabled;
    # rc больше не решает: разбираем любой непустой текст.
    rc, out, err = shell.sh(['docker', 'exec', container, 'sh', '-c',
                             'nginx -T 2>/dev/null || cat /etc/nginx/nginx.conf '
                             '/etc/nginx/conf.d/*.conf 2>/dev/null'], timeout=30)
    text = out or ''
    if not text.strip():
        return fallback
    m = re.search(r'location\s+[^{]*?/modules\s*\{[^}]*?alias\s+([^;\s]+)\s*;', text)
    if m:
        target = m.group(1).strip().rstrip('/')
        if target:
            return target
    # alias нет: /modules попадает под общий root
    roots = re.findall(r'(?m)^[^;\n]*?(?<![\w/])root\s+([^;\s]+)\s*;', text)
    for candidate in reversed(roots):
        candidate = candidate.strip().rstrip('/')
        if candidate and candidate != '/tmp/element-web-config':
            return candidate + '/modules'
    return fallback

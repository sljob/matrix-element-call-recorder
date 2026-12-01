"""Разрешение плана установки: профиль, пути, порты, контейнеры, endpoint'ы.

Ничего не меняет на диске и в docker - только читает. Всё, что можно узнать
у docker, узнаётся здесь и попадает в план; шаблоны конфигурации ничего не
домысливают.
"""

import json
import os
import re
import shutil

import answers as answers_mod
import shell
from shell import say, die, tr

PLUGIN_VERSION = "3.4.1-rc8"
PROJECT = "recorder-plugin"
CONTAINERS = {
    "gateway": "record-plugin-static",
    "controller": "rec-controller",
    "portal": "rec-portal",
    "publisher": "rec-publisher",
}
NEVER_TOUCH = re.compile(r"^(?:matrix-|synapse$|element|livekit|coturn|redis|postgres|traefik)")


class Plan(dict):
    def add_issue(self, level, code, text, hint=""):
        self.setdefault("issues", []).append(
            {"level": level, "code": code, "text": text, "hint": hint})

    @property
    def blocked(self):
        return [i for i in self.get("issues", []) if i["level"] == "blocker"]

    @property
    def warnings(self):
        return [i for i in self.get("issues", []) if i["level"] == "warn"]


DOMAIN_KEYS = ("MATRIX_SERVER_NAME", "ELEMENT_WEB_DOMAIN", "SERVER_NAME", "DOMAIN",
               "PUBLIC_BASEURL", "ELEMENT_BASE_URL")


def detect_domain(a, element):
    """Домен ищется в стеке, а не берётся из зашитого значения.

    Порядок: переменные контейнера Element Web, его traefik-метки, серверные
    имена в собранном nginx-конфиге (bind-mount), конфиг фронта на хосте.
    Пусто - честный блокер с просьбой задать DOMAIN в файле ответов.
    """
    explicit = a.s("DOMAIN")
    if explicit:
        return explicit
    data = shell.inspect(element) if element else {}
    env = shell.container_env(element) if element else {}

    for key in DOMAIN_KEYS:
        value = (env.get(key) or "").strip()
        if not value:
            continue
        value = re.sub(r"^[a-z]+://", "", value).split("/")[0].split(":")[0]
        if re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", value):
            return value

    labels = (data.get("Config", {}).get("Labels") or {}) if data else {}
    for key, value in labels.items():
        found = re.search(r"Host\(\s*`([^`]+)`", str(value) or "")
        if found and re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", found.group(1)):
            return found.group(1)

    for mount in (data.get("Mounts") or []):
        if mount.get("Type") != "bind":
            continue
        source = mount.get("Source") or ""
        if not os.path.isfile(source):
            continue
        try:
            text = open(source, encoding="utf-8", errors="replace").read(400000)
        except OSError:
            continue
        try:
            cfg = json.loads(text)
        except ValueError:
            cfg = None
        if isinstance(cfg, dict):
            for key in DOMAIN_KEYS:
                value = str(cfg.get(key) or "").strip()
                value = re.sub(r"^[a-z]+://", "", value).split("/")[0].split(":")[0]
                if re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", value):
                    return value
        for found in re.finditer(r"server_name\s+([^;]+);", text):
            for name in found.group(1).split():
                name = name.strip()
                if name.startswith("~") or name in ("_", "localhost", ""):
                    continue
                name = name.lstrip("*.").split(":")[0]
                if re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", name):
                    return name
    return ""


def element_root_and_port(element):
    """Где лежит статика Element Web и какой порт она слушает внутри."""
    data = shell.inspect(element) or {}
    env = shell.container_env(element)
    root = env.get("ELEMENT_WEB_ROOT") or ""
    if not root:
        for mount in data.get("Mounts") or []:
            if mount.get("Destination") in ("/app", "/usr/share/nginx/html", "/var/www/html"):
                root = mount["Destination"]
                break
    root = root or "/app"
    port = ""
    for key in ("80/tcp", "8080/tcp"):
        if shell.published_port(element, key):
            port = key
            break
    if not port:
        exposed = list((data.get("Config", {}).get("ExposedPorts") or {}).keys())
        port = "80/tcp" if "80/tcp" in exposed else (exposed[0] if exposed else "80/tcp")
    return root, port


# Только каталоги, где лежит СВОЙ CA. /etc/ssl/certs сюда не входит: там сотни
# публичных Root CA, и автоопределение взяло бы чужой сертификат.
CA_SEARCH_DIRS = ("/matrix", "/opt/<platform>", "/opt/matrix", "/etc/nginx/ssl",
                  "/etc/nginx/certs", "/etc/ssl/local", "/usr/local/share/ca-certificates")
# rc5 не знал fullchain.pem и подкаталога certs/ платформы (скрипт 64, раздел 9)
CA_FILE_PATTERNS = ("*ca*.crt", "*ca*.pem", "ca.*", "*CA*.crt", "*CA*.pem", "fullchain*.pem")


def _ca_roots(a):
    """Корни поиска CA: PLUGIN_DIR + стандартные; у каждого ещё и <root>/certs."""
    roots = [a.as_path("PLUGIN_DIR", "/opt/recorder-plugin")]
    for root in CA_SEARCH_DIRS:
        if "<platform>" in root:
            import glob
            platforms = sorted(glob.glob("/opt/*"))
            for path in platforms:
                roots.append(path)
                roots.append(path + "/certs")
            continue
        roots.append(root)
        roots.append(root + "/certs")
    return roots


def resolve_ca_file(a):
    """
    (путь_к_CA_или_'', (level, code, text[, hint])_или_None).

    TLS_CA_FILE задан явно  - файл обязан существовать, иначе blocker (как в rc4).
    TLS_CA_FILE="auto"      - ищем CA в стандартных каталогах и рядом с PLUGIN_DIR:
                              файл *ca*.crt|*ca*.pem|ca.crt|ca.pem с BEGIN CERTIFICATE.
                              Ничего не нашли - warn, а не blocker: публичный сертификат
                              CA и не нужен, а самоподписанный тогда указывается явно.
    Ошибка стенда: на meet CA лежал не там, где искал rc4, и --verify ругался на HTTPS.
    """
    import glob
    explicit = a.s("TLS_CA_FILE")
    if explicit:
        path = os.path.abspath(os.path.expanduser(explicit))
        if not os.path.isfile(path):
            return path, ("blocker", "TLS", "TLS_CA_FILE не найден: %s" % path,
                          "Укажите существующий путь к CA, которым подписан сертификат сервера.")
        return path, None
    roots = _ca_roots(a)
    seen = []
    for root in roots:
        for pattern in CA_FILE_PATTERNS:
            for path in sorted(glob.glob(os.path.join(root, pattern))):
                if path in seen or not os.path.isfile(path) or os.path.getsize(path) > 100000:
                    continue
                seen.append(path)
                try:
                    with open(path, encoding="utf-8", errors="ignore") as fh:
                        head = fh.read(4096)
                except OSError:
                    continue
                if "BEGIN CERTIFICATE" in head:
                    return path, None
    return "", ("warn", "TLS", "TLS_CA_FILE=auto: CA не найден в стандартных каталогах",
                "Для публичного сертификата это нормально. Для самоподписанного задайте TLS_CA_FILE явно.")


def find_container(a, role, image_hint, key):
    explicit = a.s(key)
    names = shell.running_containers()
    if explicit and explicit not in ("auto",):
        if explicit not in names:
            return "", "задан %s=%s, но такого контейнера нет среди запущенных" % (key, explicit)
        return explicit, ""
    pattern = re.compile(image_hint, re.I)
    for name in names:
        data = shell.inspect(name) or {}
        image = (data.get("Config", {}).get("Image") or "") + " " + name
        if role == "synapse" and "admin" in image.lower():
            continue
        if pattern.search(image):
            return name, ""
    return "", "не найден контейнер с образом, похожим на %s" % image_hint


def shared_network(element, synapse, preferred):
    """Сеть, в которой видны и Element, и Synapse (по умолчанию - сеть Element)."""
    element_nets = set(shell.container_networks(element)) if element else set()
    synapse_nets = set(shell.container_networks(synapse)) if synapse else set()
    if preferred and preferred in element_nets:
        return preferred
    common = sorted(element_nets & synapse_nets)
    if common:
        return common[0]
    if element_nets:
        return sorted(element_nets)[0]
    return preferred or "bridge"


def guess_livekit(a, network):
    for name in shell.running_containers():
        image = ((shell.inspect(name) or {}).get("Config", {}).get("Image") or "").lower()
        if "livekit-server" not in image and "livekit/livekit" not in image:
            continue
        port = shell.published_port(name, "7880/tcp")
        if port:
            return "127.0.0.1:%s" % port, name
        ip = shell.container_ip(name, network) or shell.container_ip(name)
        if ip:
            return "%s:7880" % ip, name
    return "", ""


def resolve_profile(a, plan):
    requested = a.enum("INSTALL_PROFILE", ("gateway", "full", "auto"), "auto")
    if requested != "auto":
        return requested
    source = a.s("IMAGE_SOURCE", "auto")
    explicit = [a.s(k) for k in ("CONTROLLER_IMAGE", "PORTAL_IMAGE", "PUBLISHER_IMAGE", "RECORDER_IMAGE")]
    if any(explicit):
        present = all(shell.image_exists(ref) for ref in explicit if ref)
        return "full" if present else "gateway"
    if source == "build" or os.path.isdir(os.path.join(ROOT_DIR, "src", "controller")):
        local = all(shell.images_matching(repo) for repo in
                    ("recorder-plugin/controller", "recorder-plugin/portal"))
        if local:
            return "full"
    return "gateway"


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def build(a, check_ports=True, need_secrets=True):
    plan = Plan()
    plan["version"] = PLUGIN_VERSION
    plan["root"] = ROOT_DIR
    plan["answers_path"] = getattr(a, "source", "")
    for key in a.notes:
        say("info", key)

    shell.set_language(a.s("INSTALL_LANGUAGE", "ru"))

    if a.b("ADOPT_EXISTING"):
        die("ADOPT_EXISTING=1 не поддерживается: этот установщик ставит свой стек",
            "Уберите ключ из файла ответов. Перенос чужих контейнеров - отдельная задача.")

    # --- контейнеры стека ------------------------------------------------
    element, element_err = find_container(a, "element", r"element", "ELEMENT_WEB_CONTAINER")
    plan["element"] = element
    if not element:
        plan.add_issue("blocker", "STACK", "Element Web не найден: " + element_err,
                       "Задайте ELEMENT_WEB_CONTAINER=<имя контейнера> в файле ответов.")
    synapse, synapse_err = find_container(a, "synapse", r"synapse|dendrite", "SYNAPSE_CONTAINER")
    plan["synapse"] = synapse
    if not synapse:
        plan.add_issue("warn", "STACK", "Synapse не найден: " + synapse_err,
                       "Нужен для входа бота; без него запись не начнётся.")
    element_call, call_err = find_container(a, "call", r"element-call|element/call|call", "ELEMENT_CALL_CONTAINER")
    plan["element_call"] = element_call
    if not element_call:
        plan.add_issue("warn", "STACK", "Element Call не найден: " + call_err,
                       "Воркеру некуда заходить; проверьте имя контейнера.")

    domain = detect_domain(a, element)
    if not domain:
        plan.add_issue("blocker", "DOMAIN", "домен не определён",
                       'Задайте DOMAIN="meet.example.org" в файле ответов.')
        domain = "invalid.invalid"
    plan["domain"] = domain

    network = shared_network(element, synapse, a.s("DOCKER_ADDONS_NETWORK"))
    plan["network"] = network
    if not shell.network_exists(network):
        plan.add_issue("blocker", "NET", "docker-сеть %r не существует" % network,
                       "DOCKER_ADDONS_NETWORK должен указывать на сеть, где живут Element и Synapse.")

    if element:
        root, port = element_root_and_port(element)
        plan["element_root"] = root
        plan["element_port"] = port
        plan["element_host_port"] = shell.published_port(element, port)
    else:
        plan["element_root"], plan["element_port"], plan["element_host_port"] = "/app", "80/tcp", ""

    # --- пути ------------------------------------------------------------
    plugin_dir = a.as_path("PLUGIN_DIR", "/opt/recorder-plugin")
    plan["plugin_dir"] = plugin_dir
    plan["nginx_dir"] = os.path.join(plugin_dir, "nginx")
    plan["state_dir"] = os.path.join(plugin_dir, "state")
    # Статика живёт рядом с конфигом шлюза: один каталог на всё, что
    # монтируется в record-plugin-static.
    plan["www_dir"] = os.path.join(plugin_dir, "nginx", "www")
    plan["output_dir"] = os.path.join(plugin_dir, "output")
    plan["public_dir"] = a.as_path("RECORDINGS_DIR", os.path.join(plugin_dir, "public"))
    plan["profile_dir"] = a.as_path("RECORDER_BOT_PROFILE_DIR", os.path.join(plugin_dir, "profile-recorder"))
    plan["secrets_dir"] = os.path.join(plugin_dir, "secrets")
    plan["modules_host_dir"] = a.as_path("ELEMENT_MODULES_HOST_DIR",
                                        os.path.join(plugin_dir, "element-modules"))
    plan["module_persist"] = a.b("ELEMENT_MODULE_PERSIST", True)
    plan["public_resolve"] = a.s("PUBLIC_RESOLVE_IP")
    for key in ("plugin_dir", "nginx_dir", "state_dir", "www_dir", "output_dir", "public_dir"):
        if plan[key].startswith(("/bin", "/sbin", "/usr", "/etc", "/boot", "/lib")):
            plan.add_issue("blocker", "PATH", "%s указывает в системный каталог: %s"
                           % (key, plan[key]), "PLUGIN_DIR и RECORDINGS_DIR должны быть отдельными каталогами.")

    # --- порты -----------------------------------------------------------
    plan["gateway_port"] = a.i("STANDALONE_PORT", 18085)
    plan["controller_port"] = a.i("CONTROLLER_PORT", 8765)
    plan["portal_port"] = a.i("PORTAL_PORT", 8899)
    plan["worker_port"] = a.i("WORKER_PORT", 8788)
    for key in ("gateway_port", "controller_port", "portal_port", "worker_port"):
        if not 1 <= plan[key] <= 65535:
            plan.add_issue("blocker", "PORT", "%s вне диапазона: %s" % (key, plan[key]))

    # --- endpoint'ы ------------------------------------------------------
    plan["gateway_ip"] = shell.network_gateway(network)
    plan["recorder_url"] = (a.s("RECORDER_URL")
                            or ("http://%s:%d" % (plan["gateway_ip"], plan["worker_port"])
                                if plan["gateway_ip"] else ""))

    synapse_net = ""
    if synapse:
        nets = shell.container_networks(synapse)
        synapse_net = network if network in nets else (nets[0] if nets else "")
        plan["synapse_ip"] = shell.container_ip(synapse, synapse_net)
        port = shell.published_port(synapse, "8008/tcp")
        plan["synapse_host"] = a.s("SYNAPSE_HOST_URL") or ("http://127.0.0.1:%s" % port if port else "")
    else:
        plan["synapse_ip"], plan["synapse_host"], synapse_net = "", a.s("SYNAPSE_HOST_URL"), ""
    plan["synapse_internal"] = (a.s("SYNAPSE_INTERNAL_URL")
                                or ("http://%s:8008" % synapse if synapse_net == network and synapse else ""))

    lk_value = a.s("LK_INTERNAL_URL")
    plan["lk_internal"] = lk_value
    if not lk_value:
        plan["lk_internal"], lk_name = guess_livekit(a, network)
        plan["livekit"] = lk_name
        if not plan["lk_internal"]:
            plan.add_issue("warn", "LIVEKIT", "LK_INTERNAL_URL не задан и LiveKit не найден",
                           "Задайте LK_INTERNAL_URL=<ip>:7880; без него видео в записи не появится.")

    call_port = shell.published_port(element_call) if element_call else ""
    plan["element_call_url"] = a.s("ELEMENT_CALL_URL") or (
        "http://127.0.0.1:%s" % call_port if call_port else "")
    if not plan["element_call_url"]:
        plan.add_issue("warn", "CALLC", "Element Call не опубликован на хост",
                       "Воркер работает в сети хоста: задайте ELEMENT_CALL_URL.")

    plan["display_base"] = a.i("X11_DISPLAY_BASE", 99)
    plan["ca_file"], ca_note = resolve_ca_file(a)
    if ca_note:
        plan.add_issue(*ca_note)
    plan["spki"] = a.s("CHROMIUM_SPKI_HASH")
    plan["api_prefix"] = a.s("RECORDING_API_PREFIX", "/recording").rstrip("/") or "/recording"
    plan["public_path"] = a.s("RECORDINGS_PUBLIC_PATH", "/recordings/")
    if not plan["public_path"].endswith("/"):
        plan["public_path"] += "/"

    plan["profile_mode"] = a.enum("RECORDER_PROFILE_MODE", ("existing", "new"), "existing")
    plan["strict_accounts"] = a.b("STRICT_ACCOUNTS", False)
    plan["nginx_mode"] = a.enum("NGINX_MODE", ("standalone", "external"), "standalone")

    # --- профиль и образы ------------------------------------------------
    plan["container_name"] = CONTAINERS["gateway"]
    routes = [plan['api_prefix'], plan['public_path'].rstrip('/')]
    if (any(not re.fullmatch(r'/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*', x) for x in routes)
            or any(x.startswith(('/_matrix','/_synapse','/.well-known')) for x in routes)
            or os.path.commonpath(routes) in routes):
        plan.add_issue('blocker','ROUTE','Пути API и архива должны быть отдельными безопасными префиксами.')
    plan["profile"] = resolve_profile(a, plan)
    plan["images"] = resolve_images(a, plan)
    for role,info in plan["images"].items():
        if info["source"] not in ("local","skip","missing") or (info["source"]=="missing" and not plan.get("image_archive")): plan.add_issue("blocker","IMAGE","Нет локального образа: "+role+" "+info["ref"])

    # --- бот -------------------------------------------------------------
    plan["users"] = a.users(domain)
    plan["passwords"] = []
    plan["password_files"] = []
    plan["password_source"] = "не требуется для этого режима"
    if plan["profile"] == "full" and need_secrets:
        # Источник паролей: только ОДИН из FILES / DIR / CSV / JSON.
        # DIR (по умолчанию /root/recorder-secrets) - основной способ: по одному файлу 0600 на аккаунт,
        # вне PLUGIN_DIR (каталог плагина установщик перезаписывает сам).
        if not (a.raw("RECORDER_BOT_PASSWORD_FILES") or a.raw("RECORDER_BOT_PASSWORDS")
                or a.raw("RECORDER_BOT_PASSWORDS_JSON")):
            default_dir = a.s("RECORDER_BOT_PASSWORD_DIR") or plan["secrets_dir"]
            candidates = [os.path.join(default_dir, "bot-%d.password" % (i + 1))
                          for i in range(len(plan["users"]))]
            missing = [x for x in candidates if not os.path.isfile(x)]
            if not missing:
                a["RECORDER_BOT_PASSWORD_FILES"] = ",".join(candidates)
                plan["password_source"] = "files(default) " + default_dir
            else:
                plan["password_source"] = "не задан"
                return_plan_passwords_hint(plan, default_dir, candidates)
        if plan["password_source"] != "не задан":
            try:
                plan["passwords"] = a.passwords()
                plan["password_files"] = list(getattr(a, "password_files", []))
                if plan["password_source"] == "не требуется для этого режима":
                    plan["password_source"] = ("files " if a.raw("RECORDER_BOT_PASSWORD_FILES") else "answers")
            except Exception as exc:  # AnswersError
                plan["passwords"] = []
                plan["password_source"] = "ошибка: %s" % exc
                plan.add_issue("blocker", "AUTH", str(exc),
                               "Один источник паролей: либо файлы 0600 в RECORDER_BOT_PASSWORD_DIR (/root/recorder-secrets/bot-N.password, найдутся сами), "
                               "либо RECORDER_BOT_PASSWORD_FILES=файл,файл,...; остальные источники (PASSWORDS, _JSON) оставьте пустыми. Пароли старой установки: bash install.sh --import-secrets.")
    plan["workers"] = max(1, min(a.i("RECORDER_BOT_COUNT", 1), len(plan["users"])))
    plan["device_ids"] = [a.s("WORKER_%d_DEVICE_ID" % j, "RECORDER%03d" % j) for j in range(1, plan["workers"] + 1)]
    if plan["profile"] == "full" and need_secrets:
        auth_already = any(i.get("code") == "AUTH" and i.get("level") == "blocker" for i in plan.get("issues", []))
        if len(plan["passwords"]) != len(plan["users"]) and not auth_already:
            plan.add_issue("blocker", "AUTH",
                           "число паролей и аккаунтов различается (%d != %d)"
                           % (len(plan["passwords"]), len(plan["users"])),
                           "По одному файлу 0600 на аккаунт в RECORDER_BOT_PASSWORD_DIR (по умолчанию /root/recorder-secrets):\n"
                           "  /root/recorder-secrets/bot-1.password, bot-2.password, ... (порядок = RECORDER_BOT_USERS).\n"
                           "Алььернатива: RECORDER_BOT_PASSWORD_FILES=файл,файл,... (порядок = RECORDER_BOT_USERS).")
        if not plan['lk_internal'] or not plan['element_call_url']: plan.add_issue('blocker','CALL','Не заданы LiveKit/Element Call')
        from urllib.parse import urlsplit
        try:
            endpoint = urlsplit(plan['recorder_url'])
            # WORKER_BIND is used by the host-network listener; URL syntax
            # such as userinfo or a path is not a bind address.
            from ipaddress import IPv4Address
            bind = IPv4Address(endpoint.hostname or '')
            valid = (endpoint.scheme == 'http' and endpoint.port == plan['worker_port']
                     and not (endpoint.username is not None or endpoint.password is not None
                              or endpoint.path or endpoint.query or endpoint.fragment)
                     and not (bind.is_unspecified or bind.is_multicast or bind.is_loopback))
        except ValueError:
            valid = False
        if not valid:
            plan.add_issue('blocker', 'POOL', 'RECORDER_URL: нужен http://IPv4-шлюз:WORKER_PORT без пути и credentials')
        N = plan['workers']
        if N != a.i('RECORDER_BOT_COUNT',1) or len(plan['users']) != N or len(set(plan['users'])) != N:
            plan.add_issue('blocker','AUTH','Нужен один уникальный Matrix-аккаунт на каждый воркер')
        dirs = [a.as_path('WORKER_%d_PROFILE_DIR'%j,plan['profile_dir'] if j==1 else plan['profile_dir']+'-'+str(j)) for j in range(1,N+1)]
        plan['profiles'] = list(map(os.path.realpath, dirs))
        for j,d in enumerate(plan['profiles'],1):
            mode=a.enum('WORKER_%d_PROFILE_MODE'%j,('existing','new'),plan['profile_mode'])
            used=os.path.isdir(d) and bool(os.listdir(d))
            if (os.path.lexists(d) and not os.path.isdir(d)) or (mode=='existing' and not os.path.isdir(os.path.join(d,'Default'))) or (mode=='existing') != used or any(os.path.commonpath([d,other]) in (d,other) for other in plan['profiles'][:j-1]):
                plan.add_issue('blocker','PROFILE','Проверьте режим и независимый каталог профиля: '+d)
        ports=[plan[k] for k in ('gateway_port','portal_port','controller_port')]+list(range(plan['worker_port'],plan['worker_port']+N))
        if min(ports)<1 or max(ports)>65535 or len(set(ports))!=len(ports):
            plan.add_issue('blocker','PORT','Пересечение портов или порт вне диапазона')
        if not plan['synapse_internal'] or not plan['synapse_host']:
            plan.add_issue('blocker','STACK','Не заданы оба адреса Synapse')

    # --- занятость портов ------------------------------------------------
    if check_ports and plan["profile"] == "full":
        for key,name,port in [('controller_port','rec-controller',plan['controller_port']),('portal_port','rec-portal',plan['portal_port'])]+[('worker_port','rec-worker-%d'%(j+1),plan['worker_port']+j) for j in range(plan['workers'])]:
            if not 1<=port<=65535: continue
            if shell.port_free(port):
                continue
            owner = shell.port_owner(port)
            # Порты могли остаться от предыдущей установки этого же плагина:
            # это не конфликт, а повод пересоздать свой контейнер.
            if owner == name:
                continue
            plan.add_issue("blocker", "PORT", "порт %d занят%s"
                           % (port, (": " + owner) if owner else ""),
                           "Закройте владельца порта или задайте другой %s." % key.upper())
    if plan["gateway_port"] in (plan["controller_port"], plan["portal_port"], plan["worker_port"]):
        plan.add_issue("blocker", "PORT", "STANDALONE_PORT совпадает с другим портом плагина")

    return plan


IMAGE_REPOS = {
    "controller": ("recorder-plugin/controller", r"controller"),
    "portal": ("recorder-plugin/portal", r"portal"),
    "publisher": ("recorder-plugin/publisher", r"publisher"),
    "recorder": ("recorder-plugin/recorder", r"recorder"),
}

DOCKER_REPOS = {
    "controller": os.path.join(ROOT_DIR, "src", "controller"),
    "portal": os.path.join(ROOT_DIR, "src", "portal"),
    "publisher": os.path.join(ROOT_DIR, "src", "publisher"),
    "recorder": os.path.join(ROOT_DIR, "src", "recorder"),
}


def return_plan_passwords_hint(plan, default_dir, candidates):
    missing = [x for x in candidates if not os.path.isfile(x)]
    plan.add_issue("warn", "AUTH", "файлы паролей не найдены: %s" % ", ".join(missing),
                   "Создайте по одному файлу на аккаунта (одна строка = пароль, права 0600):\n"
                   "  install -m 600 /dev/null %s && $EDITOR %s\n"
                   "Заполнять перед --install; --check, --verify и --uninstall работают без них."
                   % (missing[0], missing[0]) if missing else "")


def nginx_image(a, plan):
    explicit = a.s("NGINX_IMAGE")
    if explicit and shell.image_exists(explicit):
        return {"ref": explicit, "id": shell.image_id(explicit), "source": "local"}
    if explicit and not answers_mod.is_auto(explicit):
        return {"ref": explicit, "id": "", "source": "pull"}
    for tag in ("nginx:1.27-alpine", "nginx:alpine", "nginx:1.25-alpine", "nginx:latest"):
        if shell.image_exists(tag):
            return {"ref": tag, "id": shell.image_id(tag), "source": "local"}
    found = shell.images_matching("nginx")
    if found:
        return {"ref": found[0], "id": shell.image_id(found[0]), "source": "local"}
    return {"ref": "nginx:alpine", "id": "", "source": "pull"}


def resolve_images(a, plan):
    """Для каждой роли: local / build / pull / missing. Ничего не запускает."""
    result = {"nginx": nginx_image(a, plan)}
    if plan["profile"] == "gateway":
        for role in ("controller", "portal", "publisher", "recorder"):
            result[role] = {"ref": "", "id": "", "source": "skip"}
        return result

    explicit_mode = a.enum("IMAGE_SOURCE", ("auto", "local", "build", "pull", "archive"), "auto")
    archive = a.as_path("IMAGE_ARCHIVE", "")
    for role, (repo, _pattern) in IMAGE_REPOS.items():
        explicit = a.s(role.upper() + "_IMAGE")
        candidates = [explicit] if explicit else ["%s:%s" % (repo, PLUGIN_VERSION)] + shell.images_matching(repo)
        chosen = ""
        for ref in candidates:
            if ref and shell.image_exists(ref):
                chosen = ref
                break
        if chosen:
            result[role] = {"ref": chosen, "id": shell.image_id(chosen), "source": "local"}
            continue
        if explicit_mode == "archive":
            result[role] = {"ref": explicit or "%s:%s" % (repo, PLUGIN_VERSION), "id": "",
                            "source": "missing"}
            continue
        if explicit_mode == "pull" and explicit:
            result[role] = {"ref": explicit, "id": "", "source": "pull"}
            continue
        if explicit_mode == "local":
            result[role] = {"ref": explicit or "%s:%s" % (repo, PLUGIN_VERSION), "id": "",
                            "source": "missing"}
            continue
        if os.path.isdir(DOCKER_REPOS[role]):
            result[role] = {"ref": "%s:%s" % (repo, PLUGIN_VERSION), "id": "", "source": "build"}
            continue
        result[role] = {"ref": explicit or "%s:%s" % (repo, PLUGIN_VERSION), "id": "",
                        "source": "missing"}
    plan["image_archive"] = archive
    return result


def print_plan(a, plan):
    print()
    print("%sПлан установки %s (%s)%s" % (shell.B, PLUGIN_VERSION, tr("nginx-издание", "nginx edition"), shell.R))
    rows = [
        (tr("профиль", "profile"), plan["profile"]),
        (tr("домен", "domain"), plan["domain"]),
        (tr("каталог плагина", "plugin dir"), plan["plugin_dir"]),
        (tr("записи", "recordings"), plan["public_dir"]),
        (tr("профиль бота", "bot profile"), plan["profile_dir"]),
        (tr("сеть docker", "docker network"), plan["network"]),
        ("Element Web", "%s (root=%s, %s)" % (plan["element"], plan["element_root"], plan["element_port"])
         if plan["element"] else "-"),
        ("Synapse", "%s %s" % (plan["synapse"] or "-", plan["synapse_internal"])),
        ("Element Call", plan["element_call_url"] or "-"),
        ("LiveKit", plan.get("lk_internal") or "-"),
        (tr("шлюз", "gateway"), "127.0.0.1:%d -> %s" % (plan["gateway_port"], CONTAINERS["gateway"])),
        (tr("воркер", "worker"), "%d -> %s" % (plan["worker_port"], plan["recorder_url"] or "-")),
        (tr("боты", "bots"), ", ".join(plan["users"])),
        (tr("воркеры", "workers"), "%d (порты %d..%d)" % (plan["workers"], plan["worker_port"], plan["worker_port"] + plan["workers"] - 1)),
        (tr("пароли", "passwords"), "%d из %d · %s" % (len(plan.get("passwords") or []), len(plan["users"]), plan.get("password_source", "-"))),
        (tr("маршруты", "routes"), "%s/* %s*" % (plan["api_prefix"], plan["public_path"])),
    ]
    for label, value in rows:
        print("  %-20s %s" % (label + " :", value))
    if plan["images"]:
        print("  %-20s %s" % (tr("образы :", "images :"),
                              ", ".join("%s=%s(%s)" % (role, info["ref"] or "-", info["source"])
                                        for role, info in sorted(plan["images"].items()))))
    print()


def print_issues(plan):
    blockers = plan.blocked
    warns = plan.warnings
    if blockers:
        print()
        print("%sБЛОКЕРЫ (%d)%s" % (shell.RED, len(blockers), shell.R))
        for item in blockers:
            print("  %sXX %-5s%s %s" % (shell.RED, item["code"], shell.R, item["text"]))
            if item["hint"]:
                print("            %s" % item["hint"])
    if warns:
        print()
        print("%sПРЕДУПРЕЖДЕНИЯ (%d)%s" % (shell.YELLOW, len(warns), shell.R))
        for item in warns:
            print("  %s!!  %-5s%s %s" % (shell.YELLOW, item["code"], shell.R, item["text"]))
            if item["hint"]:
                print("            %s" % item["hint"])
    print()
    print("  %sблокеров %d · предупреждений %d%s"
          % (shell.B, len(blockers), len(warns), shell.R))

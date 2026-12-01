"""Генерация nginx-конфигурации. Единственный источник location-блоков.

Жёсткие правила, выведенные из отказов прошлых версий:

* Внутренний шлюз разрешает имена сервисов через Docker DNS во время запроса.
* Префикс снимает РОВНО ОДИН участок пути. Внешний фронт передаёт
  /recording/... как есть, шлюз снимает префикс один раз. Двойной снос
  приводил к 404 на публичном архиве.
* /recording/api/health отвечает сам шлюз, поэтому приёмка шлюза не зависит
  от контроллера.
"""

import os
import re

import shell
from shell import say

BEGIN = "# >>> recorder-plugin"
END = "# <<< recorder-plugin"
DEFAULT_FILE = "00-recorder-plugin.conf"
LOCATIONS_FILE = "includes/recorder.locations.inc"
FRONT_FILE = "includes/recorder.front.inc"
CONF_ROOT_IN_CONTAINER = "/etc/nginx/conf.d"
WWW_ROOT_IN_CONTAINER = "/usr/share/nginx/www"
CONTAINER_PORT = 80


def server_file(plan):
    return os.path.join(plan["nginx_dir"], "conf.d", DEFAULT_FILE)


def locations_path(plan):
    return os.path.join(plan["nginx_dir"], "conf.d", LOCATIONS_FILE)


def front_path(plan):
    return os.path.join(plan["nginx_dir"], "conf.d", FRONT_FILE)


def health_json(plan, controller, portal):
    return ('{"ok":true,"service":"rec-gateway","version":"%s",'
            '"controller":%s,"portal":%s}' % (
                plan["version"], "true" if controller else "false",
                "true" if portal else "false"))


def render_locations(plan, api_host, api_port, portal_host, portal_port,
                     controller=True, portal=True):
    prefix = plan["api_prefix"]
    public = plan["public_path"].rstrip("/")
    # Каталог статики в контейнере; в нём лежит подкаталог <prefix>.
    static_root = WWW_ROOT_IN_CONTAINER
    prefix_static = prefix.strip("/")
    health = health_json(plan, controller, portal)

    api_block = ("""location ^~ {prefix}/api/ {{
    # ^~ перекрывает статику ниже: весь API уходит в контроллер целиком.
    resolver 127.0.0.11 valid=5s ipv6=off;
    set $controller {api_host}:{api_port};
    rewrite ^{prefix}/(.*)$ /$1 break;
    proxy_pass http://$controller;
    proxy_http_version 1.1;
    proxy_set_header Host              $http_host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    # Токен Matrix едет в этом заголовке; без него любой старт - "не авторизован".
    proxy_set_header Authorization     "";
    proxy_buffering        off;
    proxy_read_timeout     180s;
    proxy_connect_timeout  5s;
    client_max_body_size   8m;
}}""".format(prefix=prefix, api_host=api_host, api_port=api_port) if controller else
        """location ^~ {prefix}/api/ {{
    # В этой установке контроллера нет (профиль gateway).
    # Отвечаем машинно-читаемой причиной, а не пустым 502 и не 404.
    default_type application/json;
    add_header Cache-Control "no-store" always;
    return 502 '{{"ok":false,"service":"rec-gateway","error":"controller-not-installed","hint":"INSTALL_PROFILE=full добавляет контроллер"}}';
}}""".format(prefix=prefix))

    portal_block = ("""location ^~ {public}/ {{
    resolver 127.0.0.11 valid=5s ipv6=off;
    set $portal {portal_host}:{portal_port};
    rewrite ^{public}/(.*)$ /$1 break;
    proxy_pass http://$portal;
    proxy_http_version 1.1;
    proxy_set_header Host              $http_host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering          off;
    proxy_max_temp_file_size 0;
    proxy_read_timeout       300s;
    send_timeout             3600s;
}}""".format(public=public, portal_host=portal_host, portal_port=portal_port) if portal else
        """location ^~ {public}/ {{
    default_type application/json;
    return 502 '{{"ok":false,"service":"rec-gateway","error":"portal-not-installed","hint":"INSTALL_PROFILE=full добавляет портал записей"}}';
}}""".format(public=public))

    health_stub = "" if controller else 'location = {prefix}/api/health {{\n    access_log off;\n    default_type application/json;\n    add_header Cache-Control "no-store" always;\n    return 200 \'{health}\';\n}}\n\n'.format(prefix=prefix,health=health)
    return """{begin} {version} locations
# Сгенерировано. Не править: перегенерировать
#   bash install.sh --repair <answers.env>
{end}

location = {prefix} {{
    return 308 {prefix}/;
}}

{health_stub}

location = {prefix}/gateway-health {{
    access_log off;
    default_type application/json;
    add_header Cache-Control "no-store" always;
    return 200 '{health}';
}}

location = /healthz {{
    access_log off;
    default_type text/plain;
    return 200 'ok\\n';
}}

{api_block}

location = {prefix}/index.html {{
    root {static_root};
    add_header Cache-Control "no-store" always;
}}

location {prefix}/ {{
    # Точные блоки для статики: alias для каталога склеивает <alias>+<URI> и
    # отдаёт 404, поэтому путь к файлу задан целиком (проверено на живом nginx).
    alias {static_root}/{prefix_static}/;
    index index.html;
    # Явные типы: образ nginx может не включать mime.types, а без него
    # браузер получает text/plain и отказывается исполнять модуль кнопки.
    types {{
        text/html                html htm;
        application/javascript   js mjs;
        text/css                 css;
        application/json         json;
        image/svg+xml            svg;
        font/woff2               woff2;
    }}
    default_type application/octet-stream;
    add_header Cache-Control "no-store" always;
}}

{portal_block}

location = {public} {{
    return 308 {public}/;
}}

location / {{
    # Шлюз обсуживает только свои два префикса. Чужой трафик на этом порту -
    # ошибка маршрутизации у оператора, и её нужно видеть, а не прятать.
    return 404;
}}
{begin}end {end}
""".format(begin=BEGIN, end=END, version=plan["version"], prefix=prefix, public=public,
           health_stub=health_stub, static_root=static_root, prefix_static=prefix_static, api_block=api_block, portal_block=portal_block, health=health)


def render_server(plan):
    return """# {version} standalone gateway: 127.0.0.1:{port} -> {container}:{cport}
# Слушает ВСЕГДА {cport} внутри контейнера; наружу публикуется {port}.
server {{
    listen {cport} default_server;
    listen [::]:{cport};
    server_name _;
    server_tokens off;
    client_max_body_size 8m;

    # Сюда попадает и Host: <домен> от внешнего фронта, и Host: 127.0.0.1:N
    # при локальной проверке. Ограничение по имени хоста делает внешний фронт,
    # а не шлюз: иначе локальные проверки пришлось бы подделывать.
    include {conf}/{loc};
}}
""".format(version=plan["version"], port=plan["gateway_port"],
           container=plan["container_name"], cport=CONTAINER_PORT,
           conf=CONF_ROOT_IN_CONTAINER, loc=LOCATIONS_FILE)


def render_front(plan, host, port, domain):
    """Include для ЧУЖОГО nginx: один хоп, путь не меняется.

    Префикс снимает шлюз. Если снять его здесь, шлюз получит уже укороченный
    путь и не найдёт маршрут - именно так ломался публичный /recordings/.
    """
    prefix = plan["api_prefix"]
    public = plan["public_path"].rstrip("/")
    return """{begin} {version} front include
# Для внешнего nginx. Вставить строкой внутрь server{{}} домена {domain}:
#   include {path};
{end}

location = {prefix} {{
    if ($host != "{domain}") {{ return 404; }}
    return 308 {prefix}/;
}}

location ^~ {prefix}/ {{
    if ($host != "{domain}") {{ return 404; }}
    proxy_pass http://{host}:{port};
    proxy_http_version 1.1;
    proxy_set_header Host              $http_host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Authorization     "";
    proxy_buffering          off;
    proxy_max_temp_file_size 0;
    proxy_read_timeout       180s;
    client_max_body_size     8m;
}}

location = {public} {{
    if ($host != "{domain}") {{ return 404; }}
    return 308 {public}/;
}}

location ^~ {public}/ {{
    if ($host != "{domain}") {{ return 404; }}
    proxy_pass http://{host}:{port};
    proxy_http_version 1.1;
    proxy_set_header Host              $http_host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering          off;
    proxy_max_temp_file_size 0;
    proxy_read_timeout       300s;
    send_timeout             3600s;
}}
{begin}end {end}
""".format(begin=BEGIN, end=END, version=plan["version"], domain=domain,
           prefix=prefix, public=public, host=host, port=port, path=front_path(plan))


def write_files(plan, domain, controller=True, portal=True):
    www = os.path.join(plan["www_dir"])
    for sub in ("", "recording", "recordings"):
        os.makedirs(os.path.join(www, sub), exist_ok=True)
    os.makedirs(os.path.dirname(locations_path(plan)), exist_ok=True)

    shell.write_file(locations_path(plan),
                     render_locations(plan, "rec-controller",
                                      8765,
                                      "rec-portal",
                                      8899,
                                      controller=controller, portal=portal))
    shell.write_file(server_file(plan), render_server(plan))
    if plan["nginx_mode"] == "external" and domain:
        shell.write_file(front_path(plan), render_front(plan, "127.0.0.1",
                                                        plan["gateway_port"], domain))
    return locations_path(plan)


def static_ui(plan):
    """Страница кнопки и её скрипт - то, что отдаёт /recording/."""
    root = plan["root"]
    destination = os.path.join(plan["www_dir"], plan["api_prefix"].strip("/"))
    os.makedirs(destination, exist_ok=True)
    index_src = os.path.join(root, "src", "ui", "index.html")
    script_src = os.path.join(root, "index.js")
    if os.path.isfile(index_src):
        shell.write_file(os.path.join(destination, "index.html"), shell.read_file(index_src))
    else:
        shell.write_file(os.path.join(destination, "index.html"), ui_page(plan))
    if os.path.isfile(script_src):
        shell.write_file(os.path.join(destination, "record-button.js"),
                         shell.read_file(script_src))
    return destination


def ui_page(plan):
    prefix = plan["api_prefix"]
    return """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Запись звонка - Matrix Element Call Recorder</title>
<style>
 body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
      font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
      background:#0f172a;color:#e2e8f0}
 .card{max-width:34rem;padding:2rem 2.4rem;background:#111c33;border-radius:14px;
       box-shadow:0 10px 40px rgba(0,0,0,.45);text-align:center}
 h1{font-size:1.25rem;margin:0 0 .6rem}
 p{margin:.4rem 0;color:#94a3b8}
 code{background:#1e293b;padding:.12rem .4rem;border-radius:5px;font-size:.9em}
 a{color:#60a5fa}
</style>
</head>
<body>
<div class="card">
  <h1>Matrix Element Call Recorder</h1>
  <p>Кнопка записи встраивается в Element Web, в шапку комнаты.</p>
  <p>Служебные адреса этой установки:</p>
  <p><code>%(prefix)s/api/health</code> - состояние шлюза<br>
     <code>%(prefix)s/api/version</code> - версия контроллера<br>
     <a href="%(prefix)s/api/health">проверить</a></p>
</div>
</body>
</html>
""" % {"prefix": prefix}


def verify_container(container):
    """nginx -t внутри контейнера. Возвращает (ok, вывод)."""
    rc, out, err = shell.sh(["docker", "exec", container, "nginx", "-t"], timeout=60)
    return rc == 0, ((out or "") + (err or "")).strip()


def reload_container(container):
    rc, out, err = shell.sh(["docker", "exec", container, "nginx", "-s", "reload"], timeout=60)
    return rc == 0, ((out or "") + (err or "")).strip()


def ensure_gateway(plan, image):
    """Создать/пересоздать record-plugin-static. Возвращает имя контейнера."""
    name = plan["container_name"]
    conf_dir = os.path.join(plan["nginx_dir"], "conf.d")
    www_dir = plan["www_dir"]
    os.makedirs(conf_dir, exist_ok=True)
    os.makedirs(www_dir, exist_ok=True)

    data = shell.inspect(name) or {}
    same = (
        data and data.get("Config", {}).get("Image") == image
        and plan["network"] in data.get("NetworkSettings",{}).get("Networks",{})
        and any(m.get("Source") == conf_dir and m.get("Destination") == CONF_ROOT_IN_CONTAINER
                for m in data.get("Mounts") or [])
        and any(m.get("Source") == www_dir and m.get("Destination") == WWW_ROOT_IN_CONTAINER
                for m in data.get("Mounts") or [])
        and (data.get("HostConfig", {}).get("PortBindings") or {}).get("80/tcp") ==
            [{"HostIp": "127.0.0.1", "HostPort": str(plan["gateway_port"])}]
    )
    if same and (data.get("State") or {}).get("Running"):
        ok, out = verify_container(name)
        if ok:
            reload_container(name)
            say("ok", "шлюз %s уже запущен, конфигурация действует" % name)
            return name

    shell.sh(["docker", "rm", "-f", name], timeout=60)
    cmd = ["docker", "run", "-d", "--name", name, "--restart", "unless-stopped",
           "--network", plan["network"],
           "-p", "127.0.0.1:%d:80" % plan["gateway_port"],
           "-v", "%s:%s:rw" % (conf_dir, CONF_ROOT_IN_CONTAINER),
           "-v", "%s:%s:ro" % (www_dir, WWW_ROOT_IN_CONTAINER),
           "-e", "NGINX_ENTRYPOINT_QUIET_LOGS=1",
           image]
    rc, out, err = shell.sh(cmd, timeout=120)
    if rc != 0:
        shell.die("не удалось запустить шлюз %s:\n%s" % (name, (err or out)[-800:]),
                  "Проверьте, что образ %s доступен: docker image inspect %s" % (image, image))
    return name

"""docker compose: стек плагина. Никогда не трогает чужие контейнеры."""

import os
import shutil

import shell
from shell import say, die, tr

COMPOSE_HEAD = """# Сгенерировано установщиком {version}. Правки будут перезаписаны:
#   bash install.sh --repair <answers.env>
#
# Паролей здесь нет: они лежат в {plugin}/secrets (0600) и монтируются файлом.
name: recorder-plugin
services:
"""

CONTROLLER = """  rec-controller:
    image: {image}
    container_name: rec-controller
    restart: unless-stopped
    command: ["gunicorn", "--bind", "0.0.0.0:8765", "--workers", "1", "--threads", "8",
              "--timeout", "180", "app:app"]
    working_dir: /app
    environment:
      PORT: "8765"
      PLUGIN_VERSION: "{version}"
      RECORDER_URLS: "{urls}"
      RECORDER_TOKEN_FILE: /run/secrets/recorder.token
      SYNAPSE_FEDERATION_URL: "{fed}"
      OPENID_VERIFY: "{openid}"
      RECORDER_URL: "{recorder_url}"
      RECORDER_ACCOUNTS: "{accounts}"
      RECORDING_MIN_POWER_LEVEL: "{min_power}"
      DOMAIN: "{domain}"
      INSTALL_LANGUAGE: "{lang}"
      OUTPUT_DIR: "/output"
      PUBLIC_DIR: "/public"
      SYNAPSE_URL: "{synapse_internal}"
      TLS_CA_FILE: "{ca_inside}"
      STATE_FILE: "/state/controller.json"
    volumes:
      - {release_root}/controller/app.py:/app/app.py:ro
{controller_bot_secrets}      - {secrets_root}/recorder.token:/run/secrets/recorder.token:ro
      - {output}:/output
      - {public}:/public
      - {state}:/state{ca_volume}
    ports:
      - "127.0.0.1:{controller_port}:8765"
    networks:
      - {network}
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:' + '8765/health',timeout=3)"]
      interval: 20s
      timeout: 5s
      retries: 5
      start_period: 20s
"""

PORTAL = """  rec-portal:
    image: {image}
    container_name: rec-portal
    restart: unless-stopped
    command: ["gunicorn", "--bind", "0.0.0.0:8899", "--workers", "2", "--threads", "8",
              "--timeout", "180", "index:app"]
    working_dir: /app
    environment:
      PORT: "8899"
      PUBLIC_DIR: "/public"
      SYNAPSE_URL: "{synapse_internal}"
      SYNAPSE_FEDERATION_URL: "{fed}"
      RECORDER_ACCOUNTS: "{accounts}"
      RECORDER_BOT_PASSWORD_FILE: /run/secrets/bot-1.password
      PORTAL_SECRET_FILE: /run/secrets/portal.secret
      DOMAIN: "{domain}"
      INSTALL_LANGUAGE: "{lang}"
      TLS_CA_FILE: "{ca_inside}"
      RECORDINGS_MIN_POWER_LEVEL: "{view_power}"
      PORTAL_COOKIE_PATH: "{cookie_path}"
      PORTAL_COOKIE_SECURE: "{cookie_secure}"
    volumes:
      - {release_root}/portal/index.py:/app/index.py:ro
      - {release_root}/portal/recordings_page.py:/app/recordings_page.py:ro
      - {secrets_root}/bot-1.password:/run/secrets/bot-1.password:ro
      - {secrets_root}/portal.secret:/run/secrets/portal.secret:ro
      - {public}:/public:ro{ca_volume}
    ports:
      - "127.0.0.1:{portal_port}:8899"
    networks:
      - {network}
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:' + '8899/healthz',timeout=3)"]
      interval: 20s
      timeout: 5s
      retries: 5
      start_period: 10s
"""


PUBLISHER = """  rec-publisher:
    image: {image}
    entrypoint: ["python3", "/app/publish.py"]
    container_name: rec-publisher
    restart: unless-stopped
    environment:
      OUTPUT_DIR: "/output"
      PUBLIC_DIR: "/public"
      DOMAIN: "{domain}"
      INSTALL_LANGUAGE: "{lang}"
      POLL_INTERVAL: "5"
      STABLE_SECONDS: "10"
    volumes:
      - {release_root}/publisher/publish.py:/app/publish.py:ro
      - {release_root}/portal/recordings_page.py:/app/recordings_page.py:ro
      - {output}:/output:ro
      - {public}:/public
    networks:
      - {network}
"""

WORKER = """  rec-worker-{index}:
    image: {image}
    container_name: rec-worker-{index}
    restart: unless-stopped
    # Сеть хоста: воркер обязан достучаться до 127.0.0.1:{call_hint} (Element Call)
    # и до LiveKit так, как их видит браузер на этом же сервере.
    entrypoint: ["bash", "/work/runtime.sh"]
    network_mode: host
    stop_grace_period: 90s
    shm_size: "1gb"
    environment:
      WORKER_BIND: "{bind_addr}"
      PORT: "{worker_port}"
      RECORDER_TOKEN_FILE: /run/secrets/recorder.token
      REC_DEVICE_ID: "{device_id}"
      RECORDER_USER: "{user}"
      RECORDER_PASSWORD_FILE: "/run/secrets/bot-{index}.password"
      PROFILE_DIR: "/profile"
      OUTPUT_DIR: "/output"
      DOMAIN: "{domain}"
      SYNAPSE_HOST_URL: "{synapse_host}"
      LK_INTERNAL: "{lk_internal}"
      ELEMENT_CALL_URL: "{call_url}"
      TLS_CA_FILE: "{ca_inside}"
      SPKI_HASH: "{spki}"
      RECORD_SECS: "{duration}"
      RECORD_RESOLUTION: "{resolution}"
      RECORD_FRAMERATE: "{framerate}"
      RECORD_VIDEO_BITRATE: "{video_bitrate}"
      RECORD_AUDIO_BITRATE: "{audio_bitrate}"
      DISPLAY: ":{display}"
      PULSE_SRC: "virtual_speaker.monitor"
      RECORDER_CODE_DIR: "/work"
      NODE_PATH: "/app/node_modules:/node_modules:/usr/local/lib/node_modules"
    volumes:
      - {secrets}/recorder.token:/run/secrets/recorder.token:ro
      - {profile}:/profile
      - {output}:/output
      - {release}/recorder:/work:ro
      - {secrets}/bot-{index}.password:/run/secrets/bot-{index}.password:ro{ca_volume}
    healthcheck:
      test: ["CMD", "node", "-e", "fetch('http://'+process.env.WORKER_BIND+':'+(process.env.PORT||8788)+'/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 60s
"""

COMPOSE_TAIL = """
networks:
  {network}:
    name: {network}
    external: true
"""


def release_dir(plan):
    return os.path.join(plan["state_dir"], "releases", plan["version"])


def stage_sources(a, plan):
    """Код плагина - в отдельный каталог релиза, монтируется в /work.

    Раскладка та же, что проверялась на рабочем сервере: /work снаружи
    /app, чтобы node_modules из образа не перекрывался.
    """
    dest = release_dir(plan)
    files = {
        "controller/app.py": os.path.join(plan["root"], "src", "controller", "app.py"),
        "portal/index.py": os.path.join(plan["root"], "src", "portal", "index.py"),
        "portal/recordings_page.py": os.path.join(plan["root"], "src", "portal", "recordings_page.py"),
        "publisher/publish.py": os.path.join(plan["root"], "src", "publisher", "publish.py"),
        "recorder/server.js": os.path.join(plan["root"], "src", "recorder", "server.js"),
        "recorder/entrypoint.sh": os.path.join(plan["root"], "src", "recorder", "entrypoint.sh"),
        "recorder/package.json": os.path.join(plan["root"], "src", "recorder", "package.json"),
        "recorder/p63-observer.mjs": os.path.join(plan["root"], "vendor", "p63-observer.js"),
    }
    for rel, source in files.items():
        if not os.path.isfile(source):
            die("нет исходника %s (пакет неполный)" % source)
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(source, target)
    # Воркер запускается через runtime.sh: Xvfb + pulse + node server.js.
    shutil.copyfile(os.path.join(plan["root"], "src", "recorder", "runtime.sh"),
                    os.path.join(dest, "recorder", "runtime.sh"))
    return dest


def write_secrets(a, plan):
    os.makedirs(plan["secrets_dir"], mode=0o700, exist_ok=True)
    os.chmod(plan["secrets_dir"], 0o700)
    import secrets
    written = []
    for name in ("recorder.token", "portal.secret"):
        target = os.path.join(plan["secrets_dir"], name)
        if not os.path.exists(target):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
        if not open(target).read().strip():
            die(name + " пуст")
        os.chmod(target, 0o600)
    for index, password in enumerate(plan["passwords"][:plan["workers"]], 1):
        target = os.path.join(plan["secrets_dir"], "bot-%d.password" % index)
        # docker создаёт каталог, если файл источника для bind-mount отсутствует;
        # такой каталог на месте секрета ломает следующий запуск.
        if os.path.isdir(target) and not os.path.islink(target):
            die("Вместо файла пароля найден каталог; сохраните и проверьте его: " + target)
        import tempfile
        # Keep existing bind-mount inodes when the credential is unchanged.
        content = password.encode("utf-8") + b"\n"
        if os.path.isfile(target) and not os.path.islink(target):
            with open(target, "rb") as old:
                if old.read(8193) == content:
                    os.chmod(target, 0o600)
                    written.append(target)
                    continue
        with tempfile.NamedTemporaryFile(dir=plan["secrets_dir"],delete=False) as tmp:
            tmp.write(content)
        os.replace(tmp.name, target)
        written.append(target)
    return written


def render(a, plan, images):
    ca_inside = "/ca/ca.crt" if plan["ca_file"] else ""
    ca_volume = (ca_inside and (",\n      - %s:/ca/ca.crt:ro" % plan["ca_file"]).replace(
        ",\n      - ", ",\n      - ") or "")
    # ca_volume подставляется в конец списка volumes каждого сервиса
    ca_line = "\n      - %s:/ca/ca.crt:ro" % plan["ca_file"] if plan["ca_file"] else ""
    from urllib.parse import urlsplit
    host=urlsplit(plan["recorder_url"]).hostname
    urls=[plan["recorder_url"]]+["http://%s:%d"%(host,plan["worker_port"]+j) for j in range(1,plan["workers"])]
    common = dict(cookie_path=plan["public_path"].rstrip("/")+"/",bind_addr=host,urls=",".join(urls), release_root=release_dir(plan), secrets_root=plan["secrets_dir"], fed=a.s("SYNAPSE_FEDERATION_URL") or plan["synapse_internal"],openid=a.s("OPENID_VERIFY","on"),
        version=plan["version"], plugin=plan["plugin_dir"], network=plan["network"],
        domain=plan["domain"], lang=a.s("INSTALL_LANGUAGE", "ru"),
        recorder_url=plan["recorder_url"], accounts=",".join(plan["users"]),
        min_power=a.s("RECORDING_MIN_POWER_LEVEL", "50"),
        view_power=a.s("RECORDINGS_MIN_POWER_LEVEL", "50"),
        synapse_internal=plan["synapse_internal"], synapse_host=plan["synapse_host"],
        output=plan["output_dir"], public=plan["public_dir"], state=plan["state_dir"],
        controller_port=plan["controller_port"], portal_port=plan["portal_port"],
        ca_inside=ca_inside, ca_volume=ca_line,
        cookie_secure=a.s("PORTAL_COOKIE_SECURE", "true"),
        # Every bot password must be visible to the controller: it logs in as the
        # bot of the picked worker (authorize/pick), not only as bot #1.
        controller_bot_secrets="".join(
            "      - %s/bot-%d.password:/run/secrets/bot-%d.password:ro\n" % (plan["secrets_dir"], n, n)
            for n in range(1, plan["workers"] + 1)),
    )
    parts = [COMPOSE_HEAD.format(**common)]
    if images.get("controller", {}).get("source") != "skip":
        parts.append(CONTROLLER.format(image=images["controller"]["ref"], **common))
        parts.append(PORTAL.format(image=images["portal"]["ref"], **common))
        parts.append(PUBLISHER.format(image=images["publisher"]["ref"], **common))
        for index in range(1, plan["workers"] + 1):
            parts.append(WORKER.format(
                image=images["recorder"]["ref"], index=index,
                user=plan["users"][index - 1].lstrip("@").split(":")[0],
                worker_port=plan["worker_port"]+index-1, device_id=a.s("WORKER_%d_DEVICE_ID"%index,"RECORDER%03d"%index), duration=a.i("RECORD_MAX_SECONDS",14400), display=a.i("X11_DISPLAY_BASE",99)+index-1, profile=plan["profiles"][index-1],
                release=release_dir(plan), secrets=plan["secrets_dir"],
                lk_internal=plan["lk_internal"] or "", call_url=plan["element_call_url"] or "",
                spki=plan["spki"] or "", resolution=a.s("RECORD_RESOLUTION", "1280x720"),
                framerate=a.s("RECORD_FRAMERATE", "25"),
                video_bitrate=a.s("RECORD_VIDEO_BITRATE", "2500k"),
                audio_bitrate=a.s("RECORD_AUDIO_BITRATE", "128k"),
                call_hint=plan["element_call_url"] or "8090", **common))
    parts.append(COMPOSE_TAIL.format(network=plan["network"]))
    return "".join(parts)


def worker_units(plan):
    """Параметры каждого воркера: порт, X-дисплей, профиль, device_id, аккаунт."""
    import answers as _a
    rows = []
    for index in range(1, plan["workers"] + 1):
        rows.append(dict(index=index, port=plan["worker_port"] + index - 1,
                         display=plan.get("display_base", 99) + index - 1,
                         profile=plan["profiles"][index - 1],
                         device_id=plan.get("device_ids", ["RECORDER%03d" % index])[index - 1] if plan.get("device_ids") else "RECORDER%03d" % index,
                         user=plan["users"][index - 1]))
    return rows


def compose_path(plan):
    return os.path.join(plan["state_dir"], "compose.yaml")


def run_compose(plan, *args, timeout=900):
    path = compose_path(plan)
    cmd = ["docker", "compose", "-f", path] + list(args)
    return shell.sh(cmd, timeout=timeout)


def validate(plan, text):
    path = compose_path(plan)
    shell.write_file(path, text, mode=0o600)
    rc, _out, err = run_compose(plan, "config", "--quiet", timeout=60)
    if rc != 0:
        die("сгенерированный compose.yaml не проходит 'docker compose config':\n" + err[-1500:],
            "Это ошибка установщика: пришлите этот вывод вместе с файлом ответов.")
    return path


def up(plan):
    say("step", tr("запуск стека плагина", "starting plugin stack"))
    rc, out, err = run_compose(plan, "up", "-d", "--no-build", "--pull", "never", timeout=900)
    if rc != 0:
        print((out or "")[-2000:])
        die("docker compose up не удался:\n" + (err or "")[-2000:],
            "Контейнеры плагина названы rec-*, чужие не затрагиваются. "
            "Логи: bash install.sh --doctor <answers>")


def down(plan, timeout=180):
    if not os.path.isfile(compose_path(plan)):
        return False
    rc, _out, _err = run_compose(plan, "down", "--remove-orphans", timeout=timeout)
    return rc == 0


def container_state(name):
    data = shell.inspect(name) or {}
    state = data.get("State") or {}
    return (state.get("Status") or "", bool(state.get("Running")),
            (state.get("Health") or {}).get("Status") or "")


def wait_healthy(names, seconds=180):
    """Ждём healthy у перечисленных контейнеров; возвращаем {name: state}."""
    import time
    deadline = time.time() + seconds
    result = {}
    pending = set(names)
    while pending and time.time() < deadline:
        for name in list(pending):
            status, running, health = container_state(name)
            result[name] = (status, health)
            if not running or (health in ("", "unhealthy") and status != "running"):
                pending.discard(name)
            elif health == "healthy" or (health == "" and status == "running"):
                pending.discard(name)
        time.sleep(2)
    for name in pending:
        result[name] = container_state(name)[:2] if False else (
            container_state(name)[0], container_state(name)[2])
    return result


def logs(name, lines=40):
    rc, out, err = shell.sh(["docker", "logs", "--tail", str(lines), name], timeout=30)
    return (out or "") + (err or "")


def prune_plugin_containers(plan):
    """Убрать контейнеры прошлых версий, чтобы не оставалось двух шлюзов."""
    removed = []
    for name in shell.all_containers():
        if name in CONTAINER_NAMES or name.startswith("rec-worker-") or name.startswith("recorder-plugin"):
            shell.sh(["docker", "rm", "-f", name], timeout=60)
            removed.append(name)
    return removed


CONTAINER_NAMES = ("rec-controller", "rec-portal", "rec-publisher", "record-plugin-static")


def write_state(plan, a):
    """runtime.json: что и куда поставлено. Секретов здесь нет."""
    import json
    import time
    state = {
        "version": plan["version"],
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "profile": plan["profile"],
        "domain": plan["domain"],
        "network": plan["network"],
        "gateway_port": plan["gateway_port"],
        "plugin_dir": plan["plugin_dir"],
        "public_dir": plan["public_dir"],
        "profile_dir": plan["profile_dir"],
        "api_prefix": plan["api_prefix"],
        "public_path": plan["public_path"],
        "element": plan["element"],
        "element_root": plan.get("element_root"),
        "synapse": plan["synapse"],
        "images": {role: {"ref": info.get("ref"), "source": info.get("source")}
                   for role, info in (plan.get("images") or {}).items()},
        "answers": os.path.abspath(getattr(a, "source", "") or ""),
    }
    path = os.path.join(plan["state_dir"], "runtime.json")
    shell.write_file(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n", mode=0o600)
    return path

"""Образы плагина: local -> build -> pull, плюс офлайн-архив.

Главный отказ прошлых версий: приватный реестр (ghcr.io/... denied) на сервере
недоступен, а установщик требовал образ и останавливался. Здесь реестр не
подразумевается вообще:

* local  - образ уже есть в docker, берём его (по умолчанию);
* build  - собираем из src/ (Dockerfile в пакете), метка контекста не даёт
           перепутать сборку с чужим образом;
* pull   - только если оператор явно указал ref@sha256;
* archive - каталог с .tar, загружается docker load (сервер без сети).

Ничего не вытягивается молча. Скачивание всегда видно в плане.
"""

import hashlib
import os
import shutil

import shell
from shell import say, die, tr

LABEL = "io.github.matrix-element-call-recorder.context"
ROLES = ("controller", "portal", "publisher", "recorder")


def build_context(plan, role):
    """Каталог сборки: только файлы роли, без ответов и секретов."""
    root = plan["root"]
    source_dir = os.path.join(root, "src", role)
    needed = {
        "controller": ("Dockerfile", "app.py", "requirements.txt"),
        "portal": ("Dockerfile", "index.py", "requirements.txt"),
        "publisher": ("Dockerfile", "publish.py"),
        "recorder": ("Dockerfile", "server.js", "entrypoint.sh", "package.json"),
    }[role]
    target = os.path.join(plan["state_dir"], "build", role)
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target, exist_ok=True)
    digest = hashlib.sha256()
    for name in needed:
        path = os.path.join(source_dir, name)
        if not os.path.isfile(path):
            die("нет %s для роли %s: пакет неполный" % (name, role))
        shutil.copyfile(path, os.path.join(target, name))
        with open(path, "rb") as fh:
            digest.update(fh.read())
    if role == "recorder":
        observer = os.path.join(root, "vendor", "p63-observer.js")
        shutil.copyfile(observer, os.path.join(target, "p63-observer.js"))
        with open(observer, "rb") as fh:
            digest.update(fh.read())
    digest.update(plan["version"].encode())
    return target, digest.hexdigest()


def build(plan, role, ref):
    context, context_hash = build_context(plan, role)
    say("step", tr("сборка образа %s (из src/%s)" % (ref, role),
                   "building image %s (from src/%s)" % (ref, role)))
    cmd = ["docker", "build", "--progress", "plain",
           "--label", "%s=%s" % (LABEL, context_hash),
           "--build-arg", "PLUGIN_VERSION=%s" % plan["version"],
           "--tag", ref, context]
    rc, out, err = shell.sh(cmd, timeout=3600, quiet=False)
    if rc != 0:
        tail = (out or "")[-1500:] + (err or "")[-1500:]
        die("сборка %s не удалась:\n%s" % (ref, tail),
            "Можно не собирать: передайте готовые образы как .tar "
            "(IMAGE_ARCHIVE=/path) или укажите существующие в CONTROLLER_IMAGE и т.д.")
    image = shell.image_id(ref)
    if not image:
        die("сборка %s отчиталась успехом, но образа нет" % ref)
    return image


def pull(plan, role, ref):
    if "@sha256:" not in ref:
        die("IMAGE_SOURCE=pull требует точную ссылку с @sha256, получено %r" % ref,
            "Реестр не угадывается. Используйте IMAGE_SOURCE=local или archive.")
    say("step", tr("скачивание %s" % ref, "pulling %s" % ref))
    rc, out, err = shell.sh(["docker", "pull", ref], timeout=3600)
    if rc != 0:
        die("docker pull %s не удался:\n%s" % (ref, (err or "")[-800:]),
            "Сервер без доступа к реестру? Соберите образы на другой машине "
            "командой 'bash install.sh --save-images <answers>' и перенесите .tar.")
    return shell.image_id(ref)


def load_archive(plan):
    """docker load всех .tar из IMAGE_ARCHIVE. Возвращает число загруженных."""
    folder = plan.get("image_archive") or ""
    if not folder:
        return 0
    if not os.path.isdir(folder):
        die("IMAGE_ARCHIVE указывает на несуществующий каталог: %s" % folder)
    loaded = 0
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".tar"):
            continue
        path = os.path.join(folder, name)
        say("step", tr("загрузка образа из %s" % name, "loading image from %s" % name))
        rc, _out, err = shell.sh(["docker", "load", "-i", path], timeout=3600)
        if rc != 0:
            die("docker load %s не удался:\n%s" % (path, (err or "")[-600:]))
        loaded += 1
    return loaded


def ensure(plan, a, allow_build=True):
    """Приводит plan['images'] к состоянию, в котором образ есть локально."""
    images = plan["images"]
    loaded = load_archive(plan)
    if loaded:
        images = plan["images"] = __import__("plan").resolve_images(a, plan)
    for role,info in images.items():
        if info['source'] not in ('local','skip'): die('Нужен локальный образ '+role+': '+info['ref']+'; задайте имя в answers')
    missing = [role for role in ROLES if images.get(role, {}).get("source") in ("missing", "pull")
               and not shell.image_exists(images[role]["ref"])]
    if missing and images.get("nginx", {}).get("source") == "pull":
        ref = images["nginx"]["ref"]
        say("step", tr("скачивание %s" % ref, "pulling %s" % ref))
        rc, _out, err = shell.sh(["docker", "pull", ref], timeout=900)
        if rc != 0:
            die("нужен образ nginx (%s), а скачать его не удалось:\n%s" % (ref, (err or "")[-500:]),
                "Поставьте nginx-image локально или укажите NGINX_IMAGE=<существующий образ>.")
        images["nginx"] = {"ref": ref, "id": shell.image_id(ref), "source": "local"}

    for role in ROLES:
        info = images.get(role) or {"source": "skip", "ref": "", "id": ""}
        if info["source"] == "skip":
            continue
        if info["source"] == "local" and info.get("id"):
            say("info", "%s: %s (%s)" % (role, info["ref"], info["id"][7:19]))
            continue
        if info["source"] in ("build", "missing") and allow_build:
            ref = info["ref"] or "recorder-plugin/%s:%s" % (role, plan["version"])
            image = build(plan, role, ref)
            images[role] = {"ref": ref, "id": image, "source": "build"}
            continue
        if info["source"] == "pull":
            image = pull(plan, role, info["ref"])
            images[role] = {"ref": info["ref"], "id": image, "source": "pull"}
            continue
        die("образ для %s не найден: %s" % (role, info["ref"]),
            "Три допустимых пути: положить образ локально (docker images), "
            "разрешить сборку (--build-images) или указать IMAGE_ARCHIVE=<каталог с .tar>.")
    return images


def probe(plan, images):
    """Проверка зависимостей внутри образа, в изолированном контейнере."""
    checks = {
        "controller": ["python3", "-c", "import flask,gunicorn,requests;print('ok')"],
        "portal": ["python3", "-c", "import flask,gunicorn,requests;print('ok')"],
        "publisher": ["sh", "-c", "command -v python3 && command -v ffmpeg && command -v ffprobe"],
        "recorder": ["bash", "-c",
                     "for c in node ffmpeg ffprobe Xvfb xdpyinfo pulseaudio pactl; do "
                     "command -v $c >/dev/null || { echo missing:$c; exit 3; }; done; "
                     "node -e 'require(\"puppeteer-core\")' && echo ok"],
    }
    for role, command in checks.items():
        info = images.get(role) or {}
        if info.get("source") == "skip" or not info.get("id"):
            continue
        rc, out, err = shell.sh(
            ["docker", "run", "--rm", "--network=none", "--entrypoint", command[0],
             info["id"]] + command[1:], timeout=120)
        if rc != 0:
            die("проверка зависимостей %s не прошла: %s"
                % (role, (out or err or "").strip()[:200]))
        else:
            say("ok", "зависимости %s на месте" % role)


def save(plan, images, folder):
    """Офлайн-набор: docker save каждого образа отдельным .tar."""
    os.makedirs(folder, exist_ok=True)
    saved = []
    for role in ROLES:
        info = images.get(role) or {}
        if info.get("source") == "skip" or not info.get("id"):
            continue
        target = os.path.join(folder, "%s-%s.tar" % (role, plan["version"]))
        say("step", tr("сохранение %s" % target, "saving %s" % target))
        rc, _out, err = shell.sh(["docker", "save", "-o", target, info["ref"]], timeout=3600)
        if rc != 0:
            die("docker save %s не удался: %s" % (info["ref"], (err or "")[-400:]))
        saved.append(target)
    return saved

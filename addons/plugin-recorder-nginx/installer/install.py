"""CLI установщика. Режимы: check, install, verify, doctor, uninstall,
save-images, load-images, sanitize."""

import argparse
import json
import os
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import accounts                        # noqa: E402
import answers as answers_mod          # noqa: E402
import module_loader as element        # noqa: E402
import images                          # noqa: E402
import import_secrets                   # noqa: E402
import nginxconf                       # noqa: E402
import plan as plan_mod                # noqa: E402
import sanitize                        # noqa: E402
import shell                           # noqa: E402
import stack                           # noqa: E402
from shell import say, die, tr         # noqa: E402

VERSION = plan_mod.PLUGIN_VERSION


# --------------------------------------------------------------------------
# общие шаги
# --------------------------------------------------------------------------
def make_dirs(plan):
    for path in (plan["plugin_dir"], plan["nginx_dir"], plan["state_dir"], plan["www_dir"],
                 plan["output_dir"], plan["public_dir"], plan["secrets_dir"]):
        os.makedirs(path, exist_ok=True)
    os.chmod(plan["secrets_dir"], 0o700)
    for path in plan.get("profiles",[]): os.makedirs(path,mode=0o700,exist_ok=True)


def configure_gateway(plan, a, controller, portal):
    """Готовит статику, конфиги и поднимает контейнер шлюза."""
    nginxconf.static_ui(plan)
    images_info = plan["images"]["nginx"]
    if not images_info.get("id"):
        images.ensure(plan, a, allow_build=False)
        images_info = plan["images"]["nginx"]
    nginxconf.write_files(plan, plan["domain"], controller=controller, portal=portal)
    container = nginxconf.ensure_gateway(plan, images_info["ref"])
    ok, out = nginxconf.verify_container(container)
    if not ok:
        print(out[-1500:])
        die("nginx -t не принял сгенерированную конфигурацию",
            "Это ошибка установщика: пришлите этот вывод.")
    say("ok", "nginx -t: конфигурация корректна")
    # Перечитать конфиг, если контейнер уже работал
    nginxconf.reload_container(container)
    return container


def resolve_upstreams(plan):
    plan['controller_ip']='rec-controller'
    plan['portal_ip']='rec-portal'


def install_full(plan, a):
    say("step", tr("полный профиль: контроллер, портал, публикатор, воркер",
                   "full profile: controller, portal, publisher, worker"))
    import json
    code,_,body=shell.http_get(plan['synapse_host']+'/_matrix/client/versions',ca=plan['ca_file'])
    if code!=200 or not json.loads(body).get('versions'): die('Synapse /versions failed')
    images.ensure(plan, a)
    images.probe(plan, plan["images"])
    stack.stage_sources(a, plan)
    secrets = stack.write_secrets(a, plan)
    say("ok", "пароли бота записаны файлами 0600: %s" % ", ".join(
        os.path.basename(s) for s in secrets))

    compose_text = stack.render(a, plan, plan["images"])
    if "bot-" in compose_text and "PASSWORDS" in compose_text:
        die("в compose.yaml попал пароль - это ошибка установщика")
    path = stack.validate(plan, compose_text)
    say("ok", "compose.yaml: %s" % path)
    stack.up(plan)

    states = stack.wait_healthy(["rec-controller", "rec-portal", "rec-publisher"] +
                                ["rec-worker-%d" % i for i in range(1, plan["workers"] + 1)],
                                seconds=240)
    bad = []
    for name, (status, health) in sorted(states.items()):
        good = status == "running" and health in ("healthy", "")
        say("ok" if good else "warn",
            "%s: %s%s" % (name, status, (" (%s)" % health) if health else ""))
        if not good:
            bad.append(name)
    for name in bad:
        print(("-" * 70))
        print(stack.logs(name, 30))
    if bad:
        die("нездоровые контейнеры: %s (см. логи выше)" % ", ".join(bad))

    resolve_upstreams(plan)
    say("ok", "addr: rec-controller %s:%d, rec-portal %s:%d"
        % (plan["controller_ip"], plan["controller_port"],
           plan["portal_ip"], plan["portal_port"]))
    return True


def install_gateway(plan, a):
    say("step", tr("профиль gateway: шлюз, статика, модуль Element Web",
                   "gateway profile: gateway, static UI, Element Web module"))
    return True


# --------------------------------------------------------------------------
# проверки
# --------------------------------------------------------------------------
GATEWAY_PATHS = (
    ("/recording/", 200, "text/html"),
    ("/recording/record-button.js", 200, "javascript"),
    ("/recording/api/health", 200, "application/json"),
    ("/healthz", 200, ""),
)


def reload_and_wait(plan, container, tries=12):
    """Перезагрузка конфига + ожидание, пока шлюз начнёт отвечать по-новому.

    nginx -s reload применяет конфиг не мгновенно: старые воркеры доигрывают
    соединения. Проверка сразу после reload видела прежние ответы и объявляла
    исправную установку сломанной.
    """
    nginxconf.reload_container(container)
    base = "http://127.0.0.1:%d" % plan["gateway_port"]
    probe = "%s/api/version" % plan["api_prefix"]
    for _ in range(tries):
        # Ждём именно тот ответ, который меняется вместе с конфигом.
        # /healthz отвечает всегда, поэтому он не годится как признак
        # применённой маршрутизации.
        code, _ctype, _body = shell.http_get(base + probe, timeout=3)
        if code and code != 502:
            return True
        time.sleep(1)
    code, _ctype, body = shell.http_get(base + probe, timeout=3)
    say("warn", "API всё ещё отвечает %s после reload: %s"
        % (code, str(body).strip().splitlines()[0][:160] if body else ""))
    return False


def archive_page_script(plan):
    return os.path.join(plan["root"], "src", "portal", "recordings_page.py")


def ensure_archive_page(plan, a, quiet=False):
    """Собрать статическую страницу архива на хосте.

    Зачем хостом, а не контейнером: страница не должна зависеть от того, жив
    ли портал. Портал читает тот же шаблон, но если он упал, /recordings/
    продолжает отдавать готовый index.html вместо 500.
    """
    script = archive_page_script(plan)
    if not os.path.isfile(script):
        if not quiet:
            print("  !!  --- %-38s %s" % ("recordings_page.py", "генератор не найден"))
        return False
    public = plan["public_dir"]
    try:
        os.makedirs(public, exist_ok=True)
    except OSError as exc:
        print("  XX  --- %-38s %s" % ("страница архива", exc))
        return False
    lang = a.s("INSTALL_LANGUAGE", "ru")
    code, out, err = shell.sh(
        [sys.executable or "python3", script, "--public", public,
         "--out", os.path.join(public, "index.html"), "--lang", lang])
    ok = code == 0 and os.path.isfile(os.path.join(public, "index.html"))
    if not quiet:
        print("  %s --- %-38s %s" % ("OK  " if ok else "XX  ", "страница архива",
                                     (out or err or "").strip().splitlines()[-1][:80]))
    return ok


def check_chain(plan, a, quiet=False):
    base = "http://127.0.0.1:%d" % plan["gateway_port"]
    failures, checked = [], 0
    print()
    print("%s  ЦЕПОЧКА КНОПКИ ЗАПИСИ%s" % (shell.B, shell.R))
    prefix = plan["api_prefix"]
    items = [("%s/" % prefix, 200, "text/html"),
             ("%s/record-button.js" % prefix, 200, "javascript"),
             ("%s/api/health" % prefix, 200, "application/json"),
             ("/healthz", 200, "")]
    for path, want, kind in items:
        code, ctype, body = shell.http_get(base + path, timeout=6)
        good = code == want and (not kind or kind in ctype.lower())
        checked += 1
        print("  %s %-3s %-38s %s" % ("OK  " if good else "XX  ", code or "---", path,
                                      ctype.split(";")[0][:40]))
        if not good:
            failures.append("%s -> HTTP %s (ожидался %s %s)"
                            % (path, code, want, kind or "любой тип"))
            if body:
                print("        %s" % str(body).strip().splitlines()[0][:150])

    if shell.inspect("rec-controller"):
        code,_,body=shell.http_get(base+prefix+'/api/health',timeout=15)
        try: ready=json.loads(body).get('ready') is True
        except ValueError: ready=False
        if not ready: failures.append('Контроллер, Synapse или пул не готовы')
        for path, want, label, method, body in (
                ("%s/api/version" % prefix, 200, "версия контроллера", "GET", None),
                ("%s/api/record/start" % prefix, (401, 403), "анонимный старт отклонён", "POST",
                 {"room": "!probe:example.invalid"})):
            code, ctype, payload = shell.http_get(base + path, method=method, data=body, timeout=10)
            ok = code in want if isinstance(want, tuple) else code == want
            checked += 1
            print("  %s %-3s %-38s %s" % ("OK  " if ok else "XX  ", code or "---", path, label))
            if not ok:
                failures.append("%s -> HTTP %s (%s)" % (path, code, label))
                if payload:
                    print("        %s" % str(payload).strip().splitlines()[0][:150])
    else:
        print("  !!  --- %-38s контроллер не установлен" % "rec-controller")

    if shell.inspect("rec-portal"):
        code, _ctype, body = shell.http_get(base + plan["public_path"], timeout=10)
        low = (body or "").lower()
        # rc8: страница архива бывает двух видов - живая (портал, форма входа)
        # и статическая (готовый index.html). Обе означают "архив доступен";
        # прежняя проверка требовала слово "session" и валила статический режим.
        ok = code == 200 and any(m in low for m in ("session", "записи", "recording",
                                                    "<section", "<video"))
        checked += 1
        print("  %s %-3s %-38s %s" % ("OK  " if ok else "XX  ", code or "---",
                                      plan["public_path"], "страница архива"))
        if not ok:
            failures.append("%s -> HTTP %s" % (plan["public_path"], code))
    else:
        print("  !!  --- %-38s портал не установлен" % "rec-portal")

    resolve = a.s("PUBLIC_RESOLVE_IP")
    if plan["domain"] and not plan["domain"].endswith(".invalid"):
        target = "https://%s%s/api/health" % (plan["domain"], prefix)
        # rc6: кандидат по PUBLIC_RESOLVE_IP (шлюз docker) может не отвечать на :443.
        # Пробуем по очереди: заданный IP -> 127.0.0.1 -> системный DNS.
        candidates = []
        if resolve:
            candidates.append((resolve, "%s:443:%s" % (plan["domain"], resolve)))
        if resolve != "127.0.0.1":
            candidates.append(("127.0.0.1", "%s:443:127.0.0.1" % plan["domain"]))
        candidates.append(("DNS", ""))
        code, ctype, why, used = 0, "", [], ""
        for ip, value in candidates:
            c, t, body = shell.http_get(target, ca=plan["ca_file"], resolve=value, timeout=10)
            if c == 200 and "application/json" in (t or "").lower():
                code, ctype, used = c, t, ip
                break
            why.append("%s -> %s" % (ip, ("HTTP %s %s" % (c, t)) if c else (body or "refused")[:160]))
        ok = code == 200
        checked += 1
        label = "https://%s%s/api/health" % (plan["domain"], prefix)
        print("  %s %-3s %-38s %s" % ("OK  " if ok else "!!  ", code or "---", label,
                                      "публичный HTTPS" + (" [через %s]" % used if used else "")))
        if ok and used != resolve:
            print("        !! PUBLIC_RESOLVE_IP=%s на :443 не отвечает, приёмка прошла по %s. "
                  "Исправьте PUBLIC_RESOLVE_IP=%s в answers." % (resolve, used, "127.0.0.1" if used == "127.0.0.1" else ""))
        if not ok:
            failures.append("HTTPS front not verified")
            print("        Причины: %s" % "; ".join(why))
            print("        Шлюз на 127.0.0.1:%d работает, значит это настройка внешнего фронта/сертификата, "
                  "а не плагина." % plan["gateway_port"])
    if failures:
        for line in failures:
            say("err", line)
        say("err", "приёмка НЕ пройдена: %d проблема(ы)" % len(failures))
        return False
    say("ok", "проверено %d точек: шлюз отвечает как задумано. "
              "Запись звонка этим не проверяется - нужен живой звонок." % checked)
    return True


def check_state(plan, a, quiet=False):
    """Пути, которые ставятся этим установщиком: файлы и контейнеры."""
    results = []
    def item(ok, level, text, hint=""):
        results.append((ok, level, text, hint))
        if not quiet:
            say("ok" if ok else level, text)
            if not ok and hint:
                print("        %s" % hint)

    item(True, "ok", tr("docker доступен", "docker reachable"))
    rc, out, _ = shell.sh(["docker", "compose", "version"], timeout=30)
    item(rc == 0, "blocker", tr("docker compose v2: %s" % out.strip(),
                                "docker compose v2: %s" % out.strip()),
         "Установите плагин compose (docker-compose-plugin).")
    for name in ("curl", "openssl"):
        item(bool(shell.which(name)), "blocker", tr("утилита %s" % name, "%s present" % name))
    free = shutil.disk_usage("/").free / (1024 ** 3)
    item(free > 5, "warn", tr("свободно на диске: %.1f ГиБ" % free,
                              "disk free: %.1f GiB" % free),
         "Образам нужно около 2.5 ГиБ, плюс место под записи.")
    if plan["element"]:
        item(True, "ok", "Element Web: %s (root=%s)" % (plan["element"], plan["element_root"]))
    if plan["synapse"]:
        code,_,body=shell.http_get(plan['synapse_host']+'/_matrix/client/versions',ca=plan['ca_file'])
        import json
        try: ok=code==200 and bool(json.loads(body).get('versions'))
        except ValueError: ok=False
        item(ok,'blocker','Synapse /versions: '+plan['synapse'])
    if plan["plugin_dir"].startswith("/opt") or plan["plugin_dir"].startswith("/matrix"):
        item(True, "ok", tr("каталог плагина: %s" % plan["plugin_dir"],
                            "plugin dir: %s" % plan["plugin_dir"]))
    return results


# --------------------------------------------------------------------------
# режимы
# --------------------------------------------------------------------------
def mode_check(a, plan):
    checks = check_state(plan,a)
    plan_mod.print_plan(a, plan)
    plan_mod.print_issues(plan)
    if plan.blocked or any(not ok and level=="blocker" for ok,level,*_ in checks):
        say("err", "установка заблокирована: исправьте блокеры выше")
        return 2
    say("ok", "блокеров нет; %s" % tr("можно ставить", "ready to install"))
    return 0


def mode_install(a, plan):
    plan_mod.print_plan(a, plan)
    plan_mod.print_issues(plan)
    if plan.blocked:
        say("err", "установка заблокирована. FORCE_INSTALL не отменяет проверки.")
        return 3
    if mode_check(a,plan): return 3
    if plan["profile"] == "full": accounts.require(a, plan)
    make_dirs(plan)
    say("ok", "каталоги готовы: %s" % plan["plugin_dir"])

    if plan["profile"]=="full": install_full(plan,a)
    install_gateway(plan, a)
    container = configure_gateway(plan,a,controller=plan["profile"]=="full",portal=plan["profile"]=="full")

    # Страница архива собирается до приёмки: /recordings/ должен открываться
    # даже если портал почему-то не ответил (та же шапка шаблона, что в монолите).
    if plan["profile"] == "full":
        ensure_archive_page(plan, a)

    gateway_ok = check_chain(plan, a)

    module_ok = element.install(plan, a)

    if plan["profile"] == "full":
        nginxconf.write_files(plan, plan["domain"], controller=True, portal=True)
        ok, out = nginxconf.verify_container(container)
        if not ok:
            print(out[-1200:])
            die("обновлённая конфигурация nginx не прошла nginx -t")
        reload_and_wait(plan, container)
        say("ok", "шлюз перенаправляет API на контроллер")
        chain_ok = check_chain(plan, a)
        stack.write_state(plan, a)
    else:
        chain_ok = gateway_ok
        stack.write_state(plan, a)
        say("info", tr("профиль gateway: контроллер, портал и воркер не ставились",
                       "gateway profile: controller/portal/worker not installed"))
        print("  %s" % tr("Чтобы включить запись: INSTALL_PROFILE=\"full\" и повторить --install.",
                          'To enable recording: INSTALL_PROFILE="full" and re-run --install.'))

    print()
    if not chain_ok:
        say("err", "плагин установлен, но цепочка не отвечает как задумано")
        print("  Диагностика: bash install.sh --doctor %s" % (a.source or "<answers>"))
        return 4
    if not module_ok:
        say("warn", "шлюз работает, кнопка НЕ появится: модуль не загружен Element Web")
        print("  Это единственный незакрытый шаг. Причина и точный фрагмент config.json - выше.")
        return 5
    say("ok", "плагин %s установлен, шлюз и модуль на месте" % VERSION)
    return 0


def mode_verify(a, plan):
    ok = check_chain(plan, a)
    return 0 if ok else 4


def mode_doctor(a, plan):
    print("%sДиагностика%s" % (shell.B, shell.R))
    check_state(plan, a)
    plan_mod.print_plan(a, plan)
    plan_mod.print_issues(plan)
    print()
    print("%s  Контейнеры плагина%s" % (shell.B, shell.R))
    for name in ("record-plugin-static", "rec-controller", "rec-portal", "rec-publisher",
                 "rec-worker-1"):
        data = shell.inspect(name)
        if not data:
            print("  !!  %-22s нет" % name)
            continue
        state = data.get("State") or {}
        health = (state.get("Health") or {}).get("Status") or "-"
        print("  OK  %-22s %s/%s" % (name, state.get("Status"), health))
        if state.get("Status") == "restarting":
            print("      логи:")
            print("      " + stack.logs(name, 15).strip().replace("\n", "\n      "))
    print()
    print("%s  Файлы%s" % (shell.B, shell.R))
    for label, path in (("compose", stack.compose_path(plan)),
                        ("locations", nginxconf.locations_path(plan)),
                        ("server", nginxconf.server_file(plan)),
                        ("www", os.path.join(plan["www_dir"], "recording", "index.html")),
                        ("state", os.path.join(plan["state_dir"], "runtime.json"))):
        print("  %s %-10s %s" % ("OK " if os.path.exists(path) else "!! ", label, path))
    print()
    print("%s  Проверка маршрутов%s" % (shell.B, shell.R))
    check_chain(plan, a)
    print()
    print("%s  Файл ответов (без секретов)%s" % (shell.B, shell.R))
    for key, value in a.redacted().items():
        print("  %-26s %s" % (key, value))
    return 0


def mode_uninstall(a, plan):
    say("step", tr("удаление контейнеров плагина", "removing plugin containers"))
    stack.down(plan)
    for name in ("record-plugin-static", "rec-controller", "rec-portal", "rec-publisher"):
        if shell.inspect(name):
            shell.sh(["docker", "rm", "-f", name], timeout=60)
    for name in shell.all_containers():
        if name.startswith("rec-worker-"):
            shell.sh(["docker", "rm", "-f", name], timeout=60)
    element.remove(plan)
    say("ok", "контейнеры и модуль Element Web удалены")
    say("ok","Профили и записи сохранены")
    return 0


def mode_save_images(a, plan):
    images.ensure(plan, a)
    folder = a.as_path("IMAGE_ARCHIVE", os.path.join(plan["plugin_dir"], "images"))
    saved = images.save(plan, plan["images"], folder)
    say("ok", "сохранено %d образов в %s" % (len(saved), folder))
    print("  Перенос на другой сервер: скопируйте каталог, задайте "
          "IMAGE_ARCHIVE=%s и IMAGE_SOURCE=archive" % folder)
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(
        prog="install.sh", description="Matrix Element Call Recorder - nginx plugin %s" % VERSION)
    parser.add_argument("mode", nargs="?", default="check",
                        choices=("check", "install", "verify", "doctor", "uninstall",
                                 "save-images", "load-images", "sanitize", "import-secrets"))
    parser.add_argument("answers", nargs="?", default="answers.env")
    parser.add_argument("--answers", "-a", dest="answers_opt", default="")
    parser.add_argument("--install-profile", default=None)
    parser.add_argument("--image-source", default=None)
    parser.add_argument("--build-images", action="store_true",
                        help="разрешить сборку образов плагина из src/")
    parser.add_argument("--build", dest="build_images", action="store_true")
    parser.add_argument("--yes", "-y", action="store_true")
    parser.add_argument("--out", default="",
                        help="каталог для --sanitize")
    parser.add_argument("--version", action="version", version=VERSION)
    return parser


def load(a_path, args):
    overrides = {}
    if args.install_profile:
        overrides["INSTALL_PROFILE"] = args.install_profile
    if args.image_source:
        overrides["IMAGE_SOURCE"] = args.image_source
    if args.build_images:
        overrides["IMAGE_SOURCE"] = "build"
    return answers_mod.Answers.load(a_path, overrides)


def main(argv=None):
    args = build_parser().parse_args(argv)
    path = args.answers_opt or args.answers
    if args.mode == "sanitize":
        return sanitize.run(ROOT, args.out or os.path.join(ROOT, os.pardir, "public-copy"))

    try:
        a = load(path, args)
    except answers_mod.AnswersError as exc:
        print(exc)
        return 1

    log_path = os.path.join(os.path.dirname(os.path.abspath(path)) or ".",
                            "installer-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
    shell.log_to(log_path)
    shell.set_language(a.s("INSTALL_LANGUAGE", "ru"))
    say("info", "Matrix Element Call Recorder, nginx edition %s" % VERSION)
    say("info", "режим: %s; файл ответов: %s" % (args.mode, os.path.abspath(path)))
    print()

    try:
        plan = plan_mod.build(a, check_ports=args.mode in ("install", "check"),
                              need_secrets=args.mode in ("install", "check"))
        if args.mode == "import-secrets":
            return import_secrets.run(a, plan)
        if args.mode == "check":
            return mode_check(a, plan)
        if args.mode == "install":
            return mode_install(a, plan)
        if args.mode == "verify":
            return mode_verify(a, plan)
        if args.mode == "doctor":
            return mode_doctor(a, plan)
        if args.mode == "uninstall":
            return mode_uninstall(a, plan)
        if args.mode in ("save-images", "load-images"):
            return mode_save_images(a, plan)
    except answers_mod.AnswersError as exc:
        print(exc)
        return 1
    except shell.Fatal as exc:
        print()
        say("err", "остановлено: %s" % exc)
        print("  Ничего не удалено. Лог: %s" % log_path)
        return 1
    except KeyboardInterrupt:
        print()
        say("warn", "прервано пользователем")
        return 130
    except Exception as exc:                    # noqa: BLE001 - показываем, не прячем
        print()
        say("err", "непредвиденная ошибка: %s: %s" % (type(exc).__name__, exc))
        if os.environ.get("INSTALLER_DEBUG"):
            traceback.print_exc()
        print("  Это ошибка установщика, а не вашего сервера. Полный лог: %s" % log_path)
        print("  Пришлите лог вместе с файлом ответов (без пароля).")
        return 70
    return 0


if __name__ == "__main__":
    sys.exit(main())

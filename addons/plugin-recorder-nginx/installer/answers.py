"""Файл ответов: разбор, алиасы старых имён, проверка значений.

Три отказа предыдущих версий были именно в этом месте, поэтому разбор
написан заново и покрыт тестами на реальных битых файлах:

1. inline-комментарий после значения:
       NGINX_MODE="standalone"      # standalone nginx (http)
   Старый разбор брал всё после '=' и получал строку
   '"standalone"                # standalone nginx (http)' - установка
   падала с «NGINX_MODE must be "standalone" or "external"».

2. ${VAR} внутри значения, где VAR определён ВЫШЕ в этом же файле:
       CONTROLLER_HOST=127.0.0.1
       CONTROLLER_URL=http://${CONTROLLER_HOST}:${CONTROLLER_PORT}

3. мусорная строка (вывод docker pull, лог), попавшая в файл ответов.
   Такая строка обязана быть названа целиком, с номером, и установка
   обязана остановиться: угадывать содержимое файла ответов - это и есть
   способ получить неверную установку.

Никаких секретов в аргументах командной строки: только сам файл ответов.
"""

import json
import os
import re

KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


class AnswersError(RuntimeError):
    pass


def _unquote(raw, key, lineno, errors):
    """Значение после '=' с учётом кавычек и inline-комментария."""
    raw = raw.strip()
    if not raw:
        return ""
    quote = raw[0]
    if quote in ("'", '"'):
        out = []
        i = 1
        closed = False
        while i < len(raw):
            ch = raw[i]
            if quote == '"' and ch == "\\" and i + 1 < len(raw):
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == quote:
                closed = True
                i += 1
                break
            out.append(ch)
            i += 1
        tail = raw[i:].strip()
        if not closed:
            errors.append((lineno, "незакрытая кавычка %s в значении %s" % (quote, key)))
        elif tail and not tail.startswith("#"):
            errors.append((lineno, "после закрывающей кавычки в %s идёт мусор: %s"
                           % (key, "[скрыто]" if "PASSWORD" in key else tail[:70])))
        return "".join(out)

    # Без кавычек комментарий начинается с '#' в начале слова:
    # a=b#c - часть значения, a=b #c - комментарий.
    cut = None
    for m in re.finditer(r"#", raw):
        if m.start() == 0 or raw[m.start() - 1].isspace():
            cut = m.start()
            break
    return (raw if cut is None else raw[:cut]).strip()


def _expand(value, known, depth=0):
    """Подстановка ${VAR} / $VAR из уже прочитанных значений."""
    if depth > 8 or "$" not in value:
        return value

    def repl(m):
        name = m.group(1) or m.group(2)
        if name in known:
            return _expand(str(known[name]), known, depth + 1)
        return m.group(0)

    return VAR_RE.sub(repl, value)


def parse_file(path):
    """(values, warnings) или AnswersError с точными номерами строк."""
    if not os.path.isfile(path):
        raise AnswersError("файл ответов не найден: %s" % path)
    values, errors, warnings, seen = {}, [], [], {}
    try:
        fh = open(path, encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise AnswersError("не читается %s: %s" % (path, exc)) from None
    with fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.rstrip("\r\n")
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            m = KEY_RE.match(line)
            if not m:
                errors.append((lineno, text[:140]))
                continue
            key, raw_value = m.group(1), m.group(2)
            value = _unquote(raw_value, key, lineno, errors)
            if key not in ("RECORDER_BOT_PASSWORDS", "RECORDER_BOT_PASSWORDS_JSON"):
                value = _expand(value, values)
            if key in seen:
                warnings.append("%s задан дважды (строки %d и %d), принято значение из строки %d"
                                % (key, seen[key], lineno, lineno))
            seen[key] = lineno
            values[key] = value

    if errors:
        raise AnswersError(_format_errors(path, errors))
    return values, warnings


def _format_errors(path, errors):
    head = ["", "Файл ответов не разобран: %s" % path, ""]
    for lineno, text in errors[:20]:
        head.append("  строка %-4d %s" % (lineno, text))
    if len(errors) > 20:
        head.append("  ... и ещё %d строк" % (len(errors) - 20))
    head += [
        "",
        "  Каждая строка файла ответов - это KEY=VALUE или комментарий (#).",
        "  Похоже, в файл попал вывод команды или строка из лога: так бывает,",
        "  когда вывод установщика перенаправляют в answers.env через > или tee.",
        "  Удалите такие строки или поставьте '#' в начале.",
        "",
        "  Установщик не угадывает содержимое файла ответов:",
        "  неверный файл ответов даёт неверную установку.",
    ]
    return "\n".join(head)


# --------------------------------------------------------------------------
# алиасы: старые имена из прежних версий принимаются без правки answers
# --------------------------------------------------------------------------
ALIASES = {
    "ADDONS_NETWORK_NAME": "DOCKER_ADDONS_NETWORK",
    "CUSTOM_CA_PATH": "TLS_CA_FILE",
    "CUSTOM_CA_CERT": "TLS_CA_FILE",
    "CA_CERT_FILE": "TLS_CA_FILE",
    "RECORDER_HOST_PORT": "WORKER_PORT",
    "REC_CONTROLLER_PORT": "CONTROLLER_PORT",
    "REC_CONTROLLER_URL": "CONTROLLER_URL",
    "REC_HTTP_PORT": "PORTAL_PORT",
    "RECORDER_BOT_USER": "RECORDER_BOT_USERS",
    "RECORDER_BOT_PASSWORD": "RECORDER_BOT_PASSWORDS",
    "RECORDER_PASSWORDS": "RECORDER_BOT_PASSWORDS",
    "ELEMENT_CONTAINER": "ELEMENT_WEB_CONTAINER",
    "SYNAPSE_CONTAINER_NAME": "SYNAPSE_CONTAINER",
    "RECORDING_DIR": "RECORDINGS_DIR",
    "SPKI_HASH": "CHROMIUM_SPKI_HASH",
    "PLUGIN_PATH": "PLUGIN_DIR",
    "REC_DEVICE_ID": "WORKER_1_DEVICE_ID",
}

# значения, которые «заданы», но означают «определи сам»
AUTO_VALUES = {"", "auto", "none", "null", "-"}


def is_auto(value):
    return str(value).strip().lower() in AUTO_VALUES


class Answers(dict):
    """dict с типизированными геттерами; ничего не пишет на диск."""

    def __init__(self, values=None, source=""):
        super().__init__(values or {})
        self.source = source
        self.notes = []

    @staticmethod
    def load(path, overrides=None):
        values, warnings = parse_file(path)
        notes = list(warnings)
        result = {}
        for key, value in values.items():
            target = ALIASES.get(key, key)
            if target != key:
                notes.append("%s -> %s (старое имя, используется %s)" % (key, target, target))
            result[target] = value
        a = Answers(result, path)
        a.notes = notes
        for key, value in (overrides or {}).items():
            if value is not None:
                a[key] = value
        a.check()
        return a

    # --- геттеры ----------------------------------------------------------
    def s(self, key, default=""):
        value = self.get(key, default)
        if value is None:
            return default
        value = str(value)
        return default if is_auto(value) else value.strip()

    def raw(self, key, default=""):
        # KEY="" (пустые кавычки) - то же, что ключ не задан. Раньше такая
        # строка считалась "заданным источником паролей", и установщик
        # останавливался с "Укажите только один источник паролей".
        value = str(self.get(key, default) or "").strip()
        if value in ('""', "''"):
            value = ""
        return value or default

    def i(self, key, default):
        value = self.s(key, "")
        if not value:
            return default
        try:
            return int(value)
        except ValueError:
            raise AnswersError("%s должен быть целым числом, получено %r" % (key, value)) from None

    def b(self, key, default=False):
        value = self.s(key, "")
        if not value:
            return default
        return value.lower() in ("1", "true", "yes", "on", "да")

    def as_path(self, key, default=""):
        value = self.s(key, "")
        return os.path.abspath(os.path.expanduser(value)) if value else default

    def enum(self, key, allowed, default):
        value = self.s(key, "") or default
        value = value.strip().lower()
        if value not in allowed:
            raise AnswersError("%s должен быть одним из %s, получено %r"
                               % (key, "|".join(allowed), value))
        return value

    # --- проверка того, что видно ещё до docker ---------------------------
    def check(self):
        unknown = [k for k in self if k not in SCHEMA and not re.fullmatch(r"WORKER_[1-9]\d*_(PROFILE_DIR|PROFILE_MODE|DEVICE_ID)", k)]
        if unknown:
            self.notes.append("ключи вне схемы (приняты как есть): %s" % ", ".join(sorted(unknown)))
        for key in ("TLS_CA_FILE", "PLUGIN_DIR", "RECORDINGS_DIR", "RECORDER_BOT_PROFILE_DIR"):
            value = self.raw(key)
            if value and not is_auto(value) and not os.path.isabs(value):
                raise AnswersError("%s должен быть абсолютным путём, получено %r" % (key, value))
        if self.raw("TLS_CA_FILE") and not is_auto(self.raw("TLS_CA_FILE")):
            if not os.path.isfile(self.raw("TLS_CA_FILE")):
                raise AnswersError("TLS_CA_FILE указывает на несуществующий файл: %s"
                                   % self.raw("TLS_CA_FILE"))

    # --- секреты ----------------------------------------------------------
    def passwords(self):
        self.password_files = []
        """Пароли бота. Токены не поддерживаются ни в каком виде."""
        for banned in ("RECORDER_BOT_ACCESS_TOKENS", "RECORDER_BOT_ACCESS_TOKENS_JSON",
                       "SYNAPSE_ADMIN_TOKEN_FILE", "RECORDER_TOKEN"):
            if self.raw(banned):
                raise AnswersError(
                    "%s не поддерживается: установщик работает только с паролем бота.\n"
                    "  Уберите ключ из файла ответов и задайте RECORDER_BOT_PASSWORDS.\n"
                    "  Пароль передаётся файлом 0600, а не аргументом команды." % banned)
        raw = self.raw("RECORDER_BOT_PASSWORDS")
        files = self.raw("RECORDER_BOT_PASSWORD_FILES")
        if sum(bool(v) for v in (raw, files, self.raw("RECORDER_BOT_PASSWORDS_JSON"))) > 1:
            names = [n for n, v in (("RECORDER_BOT_PASSWORD_FILES", files),
                                    ("RECORDER_BOT_PASSWORDS_JSON", self.raw("RECORDER_BOT_PASSWORDS_JSON")),
                                    ("RECORDER_BOT_PASSWORDS", raw)) if v]
            raise AnswersError("Задано несколько источников паролей: %s. Оставьте один "
                               "(рекомендуется RECORDER_BOT_PASSWORD_FILES), остальные ключи удалите "
                               "или оставьте пустыми." % ", ".join(names))
        if files:
            import stat
            result = []
            for index, path in enumerate(files.split(","), 1):
                path = path.strip()
                if not os.path.isabs(path):
                    raise AnswersError("Нужен абсолютный путь к файлу пароля #%d" % index)
                if not os.path.isfile(path):
                    plugin_dir = self.s("PLUGIN_DIR", "") or ""
                    inside = bool(plugin_dir and os.path.abspath(path).startswith(
                        os.path.abspath(os.path.join(plugin_dir, "secrets")) + os.sep))
                    msg = "\u0424\u0430\u0439\u043b \u043f\u0430\u0440\u043e\u043b\u044f #{index} \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d: {path}".format(index=index, path=path)
                    if inside:
                        msg += ("\n  \u042d\u0422\u041e \u0416\u0415 \u041a\u0410\u0422\u0410\u041b\u041e\u0413, \u041a\u041e\u0422\u041e\u0420\u042b\u0419 \u0421\u0410\u041c \u041f\u0418\u0428\u0415\u0422 \u0423\u0421\u0422\u0410\u041d\u041e\u0412\u0429\u0418\u041a (<PLUGIN_DIR>/secrets). "
                                "\u0422\u0430\u043a \u043d\u0435 \u0440\u0430\u0431\u043e\u0442\u0430\u0435\u0442: \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u0449\u0438\u043a\u0443 \u043d\u0443\u0436\u0435\u043d \u0418\u0421\u0422\u041e\u0427\u041d\u0418\u041a \u0441\u043d\u0430\u0440\u0443\u0436\u0438.\n"
                                "  1) \u043f\u0430\u0440\u043e\u043b\u0438 \u0443\u0436\u0435 \u0433\u0434\u0435-\u0442\u043e \u0435\u0441\u0442\u044c (\u0441\u0442\u0430\u0440\u044b\u0439 \u0440\u0435\u043a\u043e\u0440\u0434\u0435\u0440, \u043c\u043e\u043d\u043e\u043b\u0438\u0442, Traefik-\u043f\u043b\u0430\u0433\u0438\u043d): "
                                "bash install.sh --import-secrets {src}\n"
                                "  2) \u0438\u043b\u0438 \u0441\u043e\u0437\u0434\u0430\u0439\u0442\u0435 \u0444\u0430\u0439\u043b\u044b \u0441\u0430\u043c\u0438 \u0432 \u043e\u0442\u0434\u0435\u043b\u044c\u043d\u043e\u043c \u043a\u0430\u0442\u0430\u043b\u043e\u0433\u0435 (\u043e\u0434\u043d\u0430 \u0441\u0442\u0440\u043e\u043a\u0430, 0600):\n"
                                "     install -m 700 -d /root/recorder-secrets && install -m 600 /dev/null /root/recorder-secrets/bot-{index}.password && nano /root/recorder-secrets/bot-{index}.password\n"
                                "  \u0438 \u0432 \u0444\u0430\u0439\u043b\u0435 \u043e\u0442\u0432\u0435\u0442\u043e\u0432 \u0443\u0434\u0430\u043b\u0438\u0442\u0435 \u043a\u043b\u044e\u0447 RECORDER_BOT_PASSWORD_FILES (\u043a\u0430\u0442\u0430\u043b\u043e\u0433 /root/recorder-secrets \u043d\u0430\u0445\u043e\u0434\u0438\u0442\u0441\u044f \u0441\u0430\u043c).").format(src=self.source, index=index)
                    else:
                        msg += ("\n  \u042d\u0442\u043e \u0434\u043e\u043b\u0436\u0435\u043d \u0431\u044b\u0442\u044c \u0412\u0410\u0428 \u0444\u0430\u0439\u043b \u0441 \u043f\u0430\u0440\u043e\u043b\u0435\u043c \u0430\u043a\u043a\u0430\u0443\u043d\u0442\u0430 (\u043e\u0434\u043d\u0430 \u0441\u0442\u0440\u043e\u043a\u0430, \u043f\u0440\u0430\u0432\u0430 0600).\n"
                                "  \u0421\u043e\u0437\u0434\u0430\u0439\u0442\u0435: install -m 600 /dev/null {path} && nano {path}\n"
                                "  \u0418\u043b\u0438 \u043d\u0430\u0439\u0434\u0438\u0442\u0435 \u043f\u0430\u0440\u043e\u043b\u0438 \u0432 \u0441\u0442\u0430\u0440\u043e\u0439 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0435: bash install.sh --import-secrets {src}").format(path=path, src=self.source)
                    raise AnswersError(msg)
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as fh:
                        st = os.fstat(fh.fileno())
                        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.geteuid():
                            raise AnswersError("Проверьте владельца и права 0600 файла пароля #%d" % index)
                        data = fh.read(8193)
                    if len(data) > 8192: raise ValueError()
                    value = data.decode("utf8").removesuffix("\n").removesuffix("\r")
                    if not value or any(c in value for c in "\0\r\n"): raise ValueError()
                except (OSError, ValueError):
                    raise AnswersError("Файл пароля #%d отсутствует или не читается как одна строка UTF-8: %s" % (index, path)) from None
                result.append(value)
                self.password_files.append(path)
            return result
        if self.raw("RECORDER_BOT_PASSWORDS_JSON"):
            try:
                import json as _json
                values = _json.loads(self.raw("RECORDER_BOT_PASSWORDS_JSON"))
            except ValueError:
                raise AnswersError("RECORDER_BOT_PASSWORDS_JSON должен быть JSON-массивом строк") from None
            if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
                raise AnswersError("RECORDER_BOT_PASSWORDS_JSON должен содержать непустые строки")
            return [v for v in values if v]
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        users_n = len([u for u in (self.raw("RECORDER_BOT_USERS") or "").split(",") if u.strip()]) or self.i("RECORDER_BOT_COUNT", 1)
        if len(parts) != users_n:
            raise AnswersError(
                "RECORDER_BOT_PASSWORDS: паролей %d, аккаунтов %d. Если в пароле есть запятая - "
                "такой формат не подходит; используйте RECORDER_BOT_PASSWORD_FILES "
                "(по одному файлу 0600 на аккаунт)." % (len(parts), users_n))
        return parts

    def users(self, domain):
        raw = self.raw("RECORDER_BOT_USERS") or self.raw("RECORDER_ACCOUNTS")
        count = self.i("RECORDER_BOT_COUNT", 1)
        names = [u.strip() for u in raw.split(",") if u.strip()]
        if not names:
            names = ["recorder"] if count <= 1 else ["recorder-%d" % (i + 1) for i in range(count)]
        if len(names) == 1 and count > 1:
            base = names[0].lstrip("@").split(":")[0]
            names = ["%s-%d" % (base, i + 1) for i in range(count)]
        out = []
        for name in names:
            out.append(name if name.startswith("@") and ":" in name
                       else "@%s:%s" % (name.lstrip("@").split(":")[0], domain))
        return out

    def redacted(self):
        """Файл ответов без секретов - для отчётов и логов."""
        secret = {"RECORDER_BOT_PASSWORDS", "RECORDER_BOT_PASSWORDS_JSON"}
        return {k: ("***" if k in secret and v else v) for k, v in sorted(self.items())}


SCHEMA = {
    # действие и профиль
    "INSTALL_PROFILE": "gateway|full|auto",
    "INSTALL_LANGUAGE": "ru|en",
    # что где живёт
    "DOMAIN": "публичный домен",
    "PLUGIN_DIR": "каталог плагина (создаётся)",
    "RECORDINGS_DIR": "готовые записи",
    "RECORDER_BOT_PROFILE_DIR": "профиль Chromium бота (E2EE-ключи)",
    "RECORDER_PROFILE_MODE": "existing|new",
    "TLS_CA_FILE": "CA для самоподписанного сертификата",
    "CHROMIUM_SPKI_HASH": "SPKI pin для Chromium",
    # rc8: ключи, которые код уже читал, но схема не знала. Из-за этого
    # установка печатала "ключи вне схемы" и файл ответов выглядел "битым",
    # хотя значения были верные.
    "ELEMENT_MODULES_HOST_DIR": "каталог модулей Element Web на хосте (bind-mount)",
    "ELEMENT_MODULE_PERSIST": "делать модуль постоянным (true|false)",
    "BUTTON_ALWAYS_VISIBLE": "показывать кнопку всем (true|false)",
    "BUTTON_POLL_INTERVAL_MS": "интервал опроса состояния, мс",
    "BUTTON_SHOW_RECORDINGS_LINK": "ссылка «Записи» в кнопке (true|false)",
    # сеть и порты
    "DOCKER_ADDONS_NETWORK": "сеть Element/Synapse",
    "STANDALONE_PORT": "порт шлюза на 127.0.0.1",
    "CONTROLLER_PORT": "порт контроллера",
    "PORTAL_PORT": "порт портала записей",
    "WORKER_PORT": "порт воркера",
    "RECORDER_URL": "как контроллер видит воркер",
    "SYNAPSE_INTERNAL_URL": "как контейнеры видят Synapse",
    "SYNAPSE_HOST_URL": "как воркер видит Synapse",
    "LK_INTERNAL_URL": "как воркер видит LiveKit",
    "ELEMENT_CALL_URL": "как воркер видит Element Call",
    "ELEMENT_WEB_CONTAINER": "контейнер Element Web",
    "ELEMENT_CALL_CONTAINER": "контейнер Element Call",
    "SYNAPSE_CONTAINER": "контейнер Synapse",
    "NGINX_MODE": "standalone|external",
    "NGINX_CONTAINER": "внешний nginx в docker (необязательно)",
    # образы
    "IMAGE_SOURCE": "auto|local|build|pull",
    "NGINX_IMAGE": "образ шлюза",
    "CONTROLLER_IMAGE": "",
    "PORTAL_IMAGE": "",
    "PUBLISHER_IMAGE": "",
    "RECORDER_IMAGE": "",
    "IMAGE_ARCHIVE": "каталог с .tar для docker load",
    # бот
    "RECORDER_BOT_COUNT": "сколько воркеров",
    "RECORDER_BOT_USERS": "аккаунты бота",
    "RECORDER_BOT_PASSWORDS": "пароли (только здесь)",
    "RECORDER_BOT_PASSWORDS_JSON": "",
    "RECORDER_BOT_PASSWORD_FILES": "absolute paths, one per bot",
    "OPENID_VERIFY": "on|off", "X11_DISPLAY_BASE": "first display",
    "RECORDER_ACCOUNT_MODE": "verify|login-only",
    "SYNAPSE_FEDERATION_URL": "OpenID userinfo URL (default = SYNAPSE_INTERNAL_URL)",
    "RECORD_MAX_SECONDS": "max recording length, seconds",
    "TLS_CERT_FILE": "front server certificate (informational)",
    "TLS_KEY_FILE": "front server key (informational)",
    "CONTROLLER_URL": "alias",
    "PUBLIC_RESOLVE_IP": "IP для проверки публичного HTTPS",
    "RECORDER_BOT_PASSWORD_DIR": "каталог с файлами bot-N.password (0600)",
    "RECORDER_LEGACY_ANSWERS": "файл ответов старой установки для --import-secrets",
    # запись
    "RECORD_RESOLUTION": "",
    "RECORD_FRAMERATE": "",
    "RECORD_VIDEO_BITRATE": "",
    "RECORD_AUDIO_BITRATE": "",
    "RECORDING_MIN_POWER_LEVEL": "",
    "RECORDINGS_MIN_POWER_LEVEL": "",
    "RECORDING_API_PREFIX": "",
    "RECORDINGS_PUBLIC_PATH": "",
    # прочее
    "FORCE_INSTALL": "",
    "STRICT_ACCOUNTS": "",
    "PUBLIC_RESOLVE_IP": "",
    "BACKUP_ELEMENT_WEB": "",
    "PRESERVE_DATA_ON_UNINSTALL": "",
    "PORTAL_COOKIE_SECURE": "",
    "ADOPT_EXISTING": "",
}

DEFAULTS = {
    "INSTALL_PROFILE": "auto",
    "INSTALL_LANGUAGE": "ru",
    "NGINX_MODE": "standalone",
    "IMAGE_SOURCE": "auto",
    "RECORDER_PROFILE_MODE": "existing",
    "RECORDER_ACCOUNT_MODE": "verify",
    "RECORDER_BOT_COUNT": "1",
    "STANDALONE_PORT": "18085",
    "CONTROLLER_PORT": "8765",
    "PORTAL_PORT": "8899",
    "WORKER_PORT": "8788",
    "RECORD_RESOLUTION": "1280x720",
    "RECORD_FRAMERATE": "25",
    "RECORD_VIDEO_BITRATE": "2500k",
    "RECORD_AUDIO_BITRATE": "128k",
    "RECORDING_MIN_POWER_LEVEL": "50",
    "RECORDINGS_MIN_POWER_LEVEL": "50",
    "RECORDING_API_PREFIX": "/recording",
    "RECORDINGS_PUBLIC_PATH": "/recordings/",
    "PLUGIN_DIR": "/opt/recorder-plugin",
    "RECORDER_BOT_PASSWORD_DIR": "/root/recorder-secrets",
}

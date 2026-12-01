"""Проверка пароля бота входом в Synapse. Токены не сохраняются.

Зачем это здесь: единственный путь авторизации — пароль из файла ответов.
Ошибку пароля дешевле увидеть на установке, чем на живом звонке, когда
воркер уже поднялся и «запись не начинается».

Правила:
  * пароль берётся из Answers.passwords(), в argv не попадает никогда;
  * тело запроса уходит файлом, ответ разбирается как JSON;
  * полученный access_token немедленно отзывается (logout) и нигде не
    сохраняется — установщик не оставляет после себя действующих ключей;
  * отказ логина — предупреждение с точной причиной; STRICT_ACCOUNTS=true
    превращает его в остановку.
"""

import json
import os
import tempfile

import shell
from shell import say, die, tr


def _login(base, user, password, timeout=20, ca="", device_id=""):
    body = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": user},
        "password": password,
        "initial_device_display_name": "recorder-plugin installer probe",
    }
    # A stable probe device keeps Synapse from creating a new device on every
    # installer run; it is NOT the Chromium worker's device (RECORDERnnn).
    if device_id:
        body["device_id"] = device_id
    code, ctype, payload = shell.http_post_json(
        base.rstrip("/") + "/_matrix/client/v3/login", body, timeout=timeout, ca=ca)
    return code, ctype, payload


def _logout(base, token, timeout=15, ca=""):
    if not token:
        return
    # Header file, not a bearer token in curl argv.
    with tempfile.NamedTemporaryFile("w") as header:
        header.write("Authorization: Bearer " + token + "\n")
        header.flush()
        return shell.http_post_raw(base.rstrip("/") + "/_matrix/client/v3/logout",
                                   header_file=header.name, timeout=timeout, ca=ca)[0] == 200


def classify(code, payload):
    """(ok, kind, message) — kind нужен, чтобы не путать причины."""
    if code == 200:
        return True, "ok", ""
    text = (payload or "")[:400]
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict): data = {}
    errcode = str(data.get("errcode") or "")
    error = str(data.get("error") or "")
    if code in (403, 401) and (errcode in ("M_FORBIDDEN", "") or "password" in error.lower()):
        return False, "credentials", tr(
            "Synapse отклонил вход: неверная пара MXID/пароль либо аккаунта нет",
            "Synapse rejected the login: wrong password, or no such account")
    if code == 429 or errcode == "M_LIMIT_EXCEEDED":
        return False, "ratelimit", tr("Synapse ограничил частоту попыток входа",
                                      "Synapse rate-limited the login attempts")
    if code in (0, 124):
        return False, "transport", tr("Synapse недоступен: %s" % (text or "нет ответа"),
                                      "Synapse unreachable: %s" % (text or "no reply"))
    return False, "other", tr("вход не удался: HTTP %s %s %s" % (code, errcode, error),
                              "login failed: HTTP %s %s %s" % (code, errcode, error))


def check(a, plan):
    """Проверяет все пары аккаунт/пароль. Возвращает (all_ok, [(user, ok, message)])."""
    base = plan.get("synapse_host") or plan.get("synapse_internal") or ""
    if not base:
        say("warn", tr("SYNAPSE_INTERNAL_URL не определён: вход бота не проверен",
                       "SYNAPSE_INTERNAL_URL not resolved: bot login not verified"))
        return False, []
    results = []
    for index, user in enumerate(plan["users"][:plan["workers"]]):
        password = plan["passwords"][index] if index < len(plan["passwords"]) else ""
        if not password:
            results.append((user, False, tr("пароль не задан", "no password given")))
            continue
        code, _ctype, payload = _login(base, user, password, ca=plan.get("ca_file", ""),
                                        device_id="RECORDER_PROBE_%d" % (index + 1))
        ok, kind, message = classify(code, payload)
        token = ""
        if ok:
            try:
                data = json.loads(payload)
                token = data["access_token"]
                if not isinstance(token,str) or not token or "\n" in token or "\r" in token: raise ValueError()
                revoked = _logout(base, token, ca=plan.get("ca_file", ""))
                if data.get("user_id") != user or not revoked: raise ValueError()
            except (TypeError, KeyError, ValueError):
                ok, kind, message = False, "protocol", "Не подтверждены MXID, токен или отзыв временного устройства"
        results.append((user, ok, message))
        if ok:
            say("ok", tr("%s: вход выполнен, временный токен отозван" % user,
                         "%s: login ok, temporary token revoked" % user))
        else:
            say("warn", tr("%s: %s" % (user, message), "%s: %s" % (user, message)))
            if kind == "ratelimit":
                say("warn", "HTTP 429: дождитесь окончания лимита Synapse. Новых попыток нет.")
                break
            if kind == "credentials":
                src = (plan.get("password_files") or [None] * (index + 1))
                src = src[index] if index < len(src) else None
                print("        " + tr(
                    "\u041f\u0430\u0440\u043e\u043b\u044c \u0434\u043b\u044f %s \u043d\u0435 \u043f\u043e\u0434\u0445\u043e\u0434\u0438\u0442. \u0410\u043a\u043a\u0430\u0443\u043d\u0442 \u0434\u043e\u043b\u0436\u0435\u043d \u0441\u0443\u0449\u0435\u0441\u0442\u0432\u043e\u0432\u0430\u0442\u044c \u0432 Synapse \u0437\u0430\u0440\u0430\u043d\u0435\u0435; \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u0449\u0438\u043a \u043d\u0438\u043a\u043e\u0433\u043e \u043d\u0435 \u0440\u0435\u0433\u0438\u0441\u0442\u0440\u0438\u0440\u0443\u0435\u0442." % user,
                    "Password for %s does not match. The account must already exist in Synapse; the installer registers nothing." % user))
                if src:
                    print("        " + tr("\u0418\u0441\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u043d \u0444\u0430\u0439\u043b: %s" % src, "Password file used: %s" % src))
                print("        " + tr(
                    "\u0415\u0441\u043b\u0438 \u0440\u0435\u043a\u043e\u0440\u0434\u0435\u0440 \u0443\u0436\u0435 \u0440\u0430\u0431\u043e\u0442\u0430\u043b \u043d\u0430 \u044d\u0442\u043e\u043c \u0441\u0435\u0440\u0432\u0435\u0440\u0435 \u0432 \u0434\u0440\u0443\u0433\u043e\u0439 \u0443\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0435 (\u043c\u043e\u043d\u043e\u043b\u0438\u0442, Traefik-\u043f\u043b\u0430\u0433\u0438\u043d), \u043f\u0430\u0440\u043e\u043b\u044c \u043c\u043e\u0436\u043d\u043e \u043d\u0430\u0439\u0442\u0438 \u0430\u0432\u0442\u043e\u043c\u0430\u0442\u0438\u0447\u0435\u0441\u043a\u0438:\n"
                    "          bash install.sh --import-secrets %s" % (a.source if a is not None else "<answers>"),
                    "If this bot already records on this server in another stack (monolith, Traefik plugin), the password can be found automatically:\n"
                    "          bash install.sh --import-secrets %s" % (a.source if a is not None else "<answers>")))
            if a is not None and a.b("STRICT_ACCOUNTS", False): break
    return all(r[1] for r in results), results


def require(a, plan):
    ok, results = check(a, plan)
    if ok:
        return True
    if a.b("STRICT_ACCOUNTS", False):
        die(tr("STRICT_ACCOUNTS=true: вход бота не выполнен, установка остановлена",
               "STRICT_ACCOUNTS=true: bot login failed, installation stopped"),
            tr("Шлюз при этом работоспособен. Проверьте соответствие MXID и файла пароля; не отключайте проверку.",
               "The gateway itself works. Remove STRICT_ACCOUNTS or fix the password."))
    say("warn", tr("запись НЕ начнётся, пока пароль бота не станет верным; шлюз при этом работает",
                   "recording will NOT start until the bot password is correct; the gateway still works"))
    return False

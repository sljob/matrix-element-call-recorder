"""Verify the bot password by logging into Synapse. No tokens are stored.

Ported from addons/plugin-recorder-nginx 3.4.1-rc8.

Why: the only authorization path of a worker is the password from a 0600
file. A wrong password is cheaper to discover during installation than in
the middle of a live call.

Rules:
  * the password comes from the password list and never reaches argv;
  * the request body goes through a file, the response is parsed as JSON;
  * the obtained access_token is revoked immediately (logout) and is not
    stored anywhere - the installer leaves no working keys behind;
  * a failed login is a warning with the exact reason; STRICT_ACCOUNTS=true
    turns it into a stop;
  * a stable probe device RECORDER_PROBE_n does not litter Synapse with a
    new device on every installer run.
"""

import json
import time

import shell
from shell import say


def _login(base, user, password, timeout=20, ca="", device_id=""):
    body = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": user},
        "password": password,
        "initial_device_display_name": "element-stack installer probe",
    }
    if device_id:
        body["device_id"] = device_id
    code, _ctype, payload = shell.http_post_json(
        base.rstrip("/") + "/_matrix/client/v3/login", body, timeout=timeout, ca=ca)
    return code, payload


def _logout(base, token, timeout=15, ca=""):
    """Revoke a temporary access token; return True when Synapse accepts it."""
    if not token:
        return False
    code, _ctype, _body = shell.http_get(
        base.rstrip("/") + "/_matrix/client/v3/logout", timeout=timeout, ca=ca,
        method="POST", data={},
        headers={"Authorization": "Bearer " + token})
    return code == 200


def classify(code, payload):
    """(ok, kind, message) - the kind exists to tell the reasons apart."""
    if code == 200:
        return True, "ok", ""
    data = payload if isinstance(payload, dict) else {}
    if isinstance(payload, str) and payload:
        try:
            data = json.loads(payload)
        except ValueError:
            data = {}
    text = json.dumps(data)[:400]
    errcode = str(data.get("errcode") or "")
    error = str(data.get("error") or "")
    if code in (403, 401) and (errcode in ("M_FORBIDDEN", "") or "password" in error.lower()):
        return False, "credentials", \
            "Synapse rejected the login: wrong password, or no such account"
    if code == 429 or errcode == "M_LIMIT_EXCEEDED":
        return False, "ratelimit", "Synapse rate-limited the login attempts"
    if code in (0, 124):
        return False, "transport", "Synapse unreachable: %s" % (text or "no reply")
    return False, "other", "login failed: HTTP %s %s %s" % (code, errcode, error)


def check(synapse_url, users, passwords, ca="", strict=False, quiet=False):
    """Verify every account/password pair. Returns (all_ok, [(user, ok, message)]).

    One retry after retry_after_ms on 429 (not in a loop: Synapse bans by
    rate limit).
    """
    base = (synapse_url or "").rstrip("/")
    if not base:
        say("warn", "SYNAPSE_URL not resolved: bot login not verified")
        return False, []
    results = []
    all_ok = True
    for index, user in enumerate(users):
        password = passwords[index] if index < len(passwords) else ""
        if not password:
            results.append((user, False, "no password given"))
            all_ok = False
            continue
        code, payload = _login(base, user, password, ca=ca,
                               device_id="RECORDER_PROBE_%d" % (index + 1))
        if code == 429:
            data = payload if isinstance(payload, dict) else {}
            try:
                wait = float(data.get("retry_after_ms") or 1500) / 1000.0
            except (TypeError, ValueError):
                wait = 1.5
            time.sleep(max(0.2, min(wait, 5.0)))
            code, payload = _login(base, user, password, ca=ca,
                                   device_id="RECORDER_PROBE_%d" % (index + 1))
        ok, kind, message = classify(code, payload)
        if ok:
            token = ""
            try:
                data = json.loads(payload) if isinstance(payload, str) else payload
                token = data["access_token"]
                if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
                    raise ValueError()
                revoked = _logout(base, token, ca=ca)
                if data.get("user_id") != user or not revoked:
                    raise ValueError()
            except (TypeError, KeyError, ValueError):
                ok, kind, message = False, "protocol", \
                    "MXID, token or revocation of the temporary device not confirmed"
        results.append((user, ok, message))
        if ok:
            if not quiet:
                say("ok", "%s: login ok, temporary token revoked" % user)
        else:
            all_ok = False
            if not quiet:
                say("warn", "%s: %s" % (user, message))
                if kind == "ratelimit":
                    say("warn", "HTTP 429: wait until the Synapse rate limit expires. No further attempts.")
                    break
                if kind == "credentials":
                    print("        " +
                          "Password for %s does not match. The account must already exist in "
                          "Synapse; the installer registers nothing for external passwords." % user)
    return all_ok, results


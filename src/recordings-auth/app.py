#!/usr/bin/env python3
"""
Recordings portal: the recording archive with real Matrix authorization.

Backport 0.2.0-rc1 of the addons/plugin-recorder-nginx 3.4.1-rc8 model.

Two rules that distinguish the portal from static file serving:

  1. The list is filtered per caller. You only see rooms you are a member
     of with a sufficient power level. A URL is not a capability.
  2. Every file request is re-checked. A link copied to a colleague outside
     the room yields 403, not an MP4.

Authentication: the browser presents a ONE-TIME Matrix OpenID token
(X-Recorder-Openid); the portal verifies it through
/_matrix/federation/v1/openid/userinfo and issues a signed HttpOnly,
SameSite=Lax cookie. The user's personal access_token is never requested,
forwarded or stored. Room state is read with the service token of the
recording bot (its password lives in the 0600 file /run/secrets/bot-1.password).

A Synapse server admin sees all recordings - provided the recording bot
itself is a server admin (see README). Otherwise the admin API check returns
403 and everybody sees only their own rooms.

rc8: the live render is wrapped in try/except with a fallback to the
static index.html; the archive page must never answer with a 500.
"""

import html
import json
import os
import re
import secrets
import threading
import urllib.parse

import requests
from flask import Flask, Response, abort, jsonify, request, send_file, session

try:
    import recordings_page
except ImportError:            # direct run from the repository checkout
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "portal"))
    import recordings_page

PUBLIC_DIR = os.environ.get("PUBLIC_DIR", "/public")
SYNAPSE_URL = os.environ.get("SYNAPSE_URL", "").rstrip("/")
SYNAPSE_FEDERATION_URL = os.environ.get("SYNAPSE_FEDERATION_URL", SYNAPSE_URL).rstrip("/")
DOMAIN = os.environ.get("DOMAIN", "")
LANG = os.environ.get("INSTALL_LANGUAGE", "ru")
CA = os.environ.get("TLS_CA_FILE", "")

VIEW_MIN = int(os.environ.get("RECORDINGS_MIN_POWER_LEVEL", "50"))
COOKIE_PATH = os.environ.get("PORTAL_COOKIE_PATH", "/recordings")


def verify():
    """TLS verification setting for requests: use the deployed CA when present."""
    if CA and os.path.isfile(CA):
        return CA
    return True

ACCOUNTS = [a.strip() for a in os.environ.get("RECORDER_ACCOUNTS", "").split(",") if a.strip()]
BOT_PASSWORD_FILE = os.environ.get("RECORDER_BOT_PASSWORD_FILE", "/run/secrets/bot-1.password")

app = Flask(__name__)
_secret_file = os.environ.get("PORTAL_SECRET_FILE", "")
if _secret_file and os.path.isfile(_secret_file):
    with open(_secret_file, "rb") as fh:
        app.secret_key = fh.read().strip() or secrets.token_hex(32)
else:
    app.secret_key = os.environ.get("PORTAL_SECRET_KEY") or secrets.token_hex(32)

app.config.update(
    SESSION_COOKIE_NAME="recordings_session",
    SESSION_COOKIE_PATH=COOKIE_PATH,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("PORTAL_COOKIE_SECURE", "true").lower() != "false",
    PERMANENT_SESSION_LIFETIME=8 * 3600,
)

SESSION = requests.Session()
_service_token = None
_service_lock = threading.Lock()
_room_cache = {}
CACHE_TTL = 30

# English canonical strings; Russian comes from locales/ru.json at runtime.
T = {
    "en": {
        "portal_title": "Conference recordings",
        "portal_denied": "Access denied. Sign in with the same Matrix account as Element.",
        "portal_login": "Sign in via Element",
        "portal_back": "Back to the list",
        "portal_enter": "Sign in",
        "portal_no_token": "Could not read the Element session. Reopen this page from the Recordings link.",
    },
}


def t(key):
    base = T["en"].get(key, key)
    if LANG and LANG != "en":
        table = recordings_page.load_locale(LANG)
        if key in table:
            return table[key]
    return base




def verify_openid(openid_token):
    """Verify the one-time OpenID token through the Synapse Federation API."""
    if not openid_token or not SYNAPSE_FEDERATION_URL:
        return None
    try:
        r = SESSION.get(
            SYNAPSE_FEDERATION_URL + "/_matrix/federation/v1/openid/userinfo",
            params={"access_token": openid_token},
            timeout=5, verify=verify(),
        )
        if r.status_code == 200:
            sub = (r.json() or {}).get("sub") or ""
            if sub.startswith("@") and (not DOMAIN or sub.endswith(":" + DOMAIN)):
                return sub
    except requests.RequestException:
        pass
    return None


def current_user():
    """user_id from the signed session or from the X-Recorder-Openid header."""
    uid = session.get("user")
    if isinstance(uid, str) and uid.startswith("@"):
        return uid
    oid = (request.headers.get("X-Recorder-Openid") or "").strip()
    return verify_openid(oid) if oid else None


def _service_login():
    """Service device token of bot #1. One login per process."""
    global _service_token
    with _service_lock:
        if _service_token:
            return _service_token
        if not ACCOUNTS or not SYNAPSE_URL or not os.path.isfile(BOT_PASSWORD_FILE):
            return None
        try:
            with open(BOT_PASSWORD_FILE, encoding="utf-8") as fh:
                password = fh.read().rstrip("\n")
        except OSError:
            return None
        payload = {"type": "m.login.password",
                   "identifier": {"type": "m.id.user", "user": ACCOUNTS[0]},
                   "password": password,
                   "device_id": "RECORDER_PORTAL_1"}
        try:
            r = SESSION.post(SYNAPSE_URL + "/_matrix/client/v3/login",
                             json=payload, timeout=8, verify=verify())
            if r.status_code == 200:
                _service_token = r.json().get("access_token")
                return _service_token
        except requests.RequestException:
            pass
        return None


def _bot_get(path, timeout=6):
    """GET on Synapse as the bot, re-logging-in on 401."""
    global _service_token
    for attempt in range(2):
        tok = _service_login()
        if not tok:
            return None
        try:
            r = SESSION.get(SYNAPSE_URL + path,
                            headers={"Authorization": "Bearer " + tok},
                            timeout=timeout, verify=verify())
            if r.status_code == 401 and attempt == 0:
                with _service_lock:
                    _service_token = None
                continue
            return r
        except requests.RequestException:
            return None
    return None


def room_access(user_id, room_id):
    """(is_member, power_level) of the user in the room; read by the bot."""
    import time
    now = time.monotonic()
    hit = _room_cache.get(room_id)
    if hit and CACHE_TTL > 0 and hit[1] > now:
        state = hit[0]
    else:
        state = {}
        r = _bot_get("/_matrix/client/v3/rooms/%s/state"
                     % urllib.parse.quote(room_id, safe=""), timeout=6)
        if not r or r.status_code != 200:
            return False, 0
        for ev in r.json():
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "m.room.member":
                state.setdefault("members", {})[ev.get("state_key")] = ev
            elif ev.get("type") == "m.room.power_levels":
                state["pl"] = ev.get("content", {})
        _room_cache[room_id] = (state, now + CACHE_TTL)

    members = state.get("members", {})
    me = members.get(user_id)
    if not me or (me.get("content") or {}).get("membership") != "join":
        return False, 0
    pl = state.get("pl", {})
    users = pl.get("users", {}) or {}
    level = users.get(user_id, pl.get("users_default", 0))
    return True, int(level) if isinstance(level, (int, float)) else 0


def is_server_admin(user_id):
    """A server admin sees all recordings. Standard Synapse admin API;
    if the bot itself is not an admin the call returns 403 and the admin
    privilege stays off (see README on how to enable it)."""
    r = _bot_get("/_synapse/admin/v2/users/%s"
                 % urllib.parse.quote(user_id, safe=""), timeout=5)
    return bool(r and r.status_code == 200 and (r.json() or {}).get("admin"))


def room_name(room_id):
    """Room name through the bot: m.room.name, then canonical_alias."""
    r = _bot_get("/_matrix/client/v3/rooms/%s/state/m.room.name"
                 % urllib.parse.quote(room_id, safe=""), timeout=5)
    if r and r.status_code == 200:
        name = (r.json() or {}).get("name", "").strip()
        if name:
            return name
    r = _bot_get("/_matrix/client/v3/rooms/%s/state/m.room.canonical_alias"
                 % urllib.parse.quote(room_id, safe=""), timeout=5)
    if r and r.status_code == 200:
        alias = (r.json() or {}).get("alias", "").strip()
        if alias:
            return alias
    return room_id


# --------------------------------------------------------------------------
# filtering and rendering
# --------------------------------------------------------------------------
def allowed_entries(user_id, entries):
    """Membership AND power level. Membership alone is not enough: a PL0
    participant sits in the call but need not read the recording back. The
    threshold is RECORDINGS_MIN_POWER_LEVEL, separate from the recording
    start threshold. Recordings without a room are admin-only."""
    admin = is_server_admin(user_id)
    decisions, kept, names = {}, [], {}
    for rec in entries:
        rid = (rec.get("meta") or {}).get("room_id")
        if not rid:
            if admin:
                kept.append(rec)
            continue
        if rid not in decisions:
            decisions[rid] = (True, 999) if admin else room_access(user_id, rid)
            names[rid] = room_name(rid)
        member, pl = decisions[rid]
        if member and (admin or pl >= VIEW_MIN):
            kept.append(rec)
    return kept, names


def _static_page():
    try:
        with open(os.path.join(PUBLIC_DIR, "index.html"), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _simple_error():
    return ("<html><head><meta charset='utf-8'><title>%s</title></head>"
            "<body style='font-family:sans-serif;background:#14161a;color:#e8e8e8;"
            "text-align:center;padding-top:10%%'><h1>%s</h1></body></html>"
            % (html.escape(t("portal_title")), html.escape(t("portal_denied"))))


@app.get("/")
@app.get("/index.html")
def index():
    user = current_user()
    if not user:
        return Response(render_login(), mimetype="text/html; charset=utf-8")

    entries = recordings_page.scan(PUBLIC_DIR)
    entries, names = allowed_entries(user, entries)
    admin = is_server_admin(user)
    try:
        groups = recordings_page.group(PUBLIC_DIR, LANG, room_names=names, entries=entries)
        body = recordings_page.render(
            groups, LANG, user=user,
            role="admin" if admin else "room_admin",
            logout_link="logout" if COOKIE_PATH else "")
    except Exception:  # noqa: BLE001 - the archive page must never fall over
        app.logger.exception("recordings: render failed, serving static page")
        body = _static_page()
        if not body:
            return Response(_simple_error(), status=503,
                            mimetype="text/html; charset=utf-8")
    return Response(body, mimetype="text/html; charset=utf-8")


# --------------------------------------------------------------------------
# session and file routes
# --------------------------------------------------------------------------
@app.before_request
def check_origin():
    if request.method == "POST":
        origin = request.headers.get("Origin", "")
        if origin and urllib.parse.urlsplit(origin).netloc != request.host:
            abort(403)
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(403)


@app.after_request
def private_response(resp):
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/healthz")
def healthz():
    return {"ok": True, "synapse": bool(SYNAPSE_URL), "lang": LANG}


@app.post("/session")
def create_session():
    """Exchange a one-time Matrix OpenID token for a signed HttpOnly cookie."""
    oid = (request.headers.get("X-Recorder-Openid") or "").strip()
    if not oid:
        return jsonify({"ok": False, "error": "no openid token"}), 400
    user = verify_openid(oid)
    if not user:
        return jsonify({"ok": False, "error": "invalid or expired openid token"}), 401

    session.clear()
    session.permanent = True
    session["user"] = user
    return jsonify({"ok": True, "user": user, "path": COOKIE_PATH})


@app.post("/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


_FILE_RULES = (("_web.mp4", "mp4"), ("_audio.mp3", "mp3"), ("_frame.jpg", "jpg"))
_SAFE_FILE = re.compile(r"^rec-[A-Za-z0-9_.\-]+(?:_web\.mp4|_audio\.mp3|_frame\.jpg)$")


@app.get("/<path:filename>")
def serve_file(filename):
    user = current_user()
    if not user:
        abort(401)
    if filename in ("index.html", "index.htm"):
        from flask import redirect
        static = _static_page()
        if static:
            return Response(static, mimetype="text/html; charset=utf-8")
        return redirect("./")
    if not _SAFE_FILE.match(filename) or ".." in filename.split("/"):
        abort(403)
    base = None
    for suffix, _kind in _FILE_RULES:
        if filename.endswith(suffix):
            base = filename[: -len(suffix)]
            break
    if not base:
        abort(403)
    meta = recordings_page.load_meta(PUBLIC_DIR, base)
    room_id = (meta or {}).get("room_id")
    if not is_server_admin(user):
        member, pl = room_access(user, room_id or "")
        if not member or pl < VIEW_MIN:
            app.logger.warning("denied %s for %s (room %s)", filename, user, room_id)
            abort(403)
    full = os.path.realpath(os.path.join(PUBLIC_DIR, filename))
    if os.path.commonpath([full, os.path.realpath(PUBLIC_DIR)]) != os.path.realpath(PUBLIC_DIR) \
            or not os.path.isfile(full):
        abort(404)
    return _serve_media(full, filename)


def _media_mimetype(filename):
    if filename.endswith("_web.mp4"):
        return "video/mp4"
    if filename.endswith("_audio.mp3"):
        return "audio/mpeg"
    return "image/jpeg"


def _stream(path, offset, length):
    """Stream exactly `length` bytes from `offset` without loading the whole
    file into memory (recordings can be far larger than one fragment)."""
    remaining = length
    with open(path, "rb") as fh:
        fh.seek(offset)
        while remaining > 0:
            chunk = fh.read(min(256 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _serve_media(full, filename):
    """Media response with Accept-Ranges and single-range 206 support.

    A fragmented MP4 served without Range support made Chrome's <video>
    cap playback at the first fragment (0:16 of a 219s recording). The
    publisher now remuxes to faststart; this endpoint makes seeking and
    full-duration playback reliable on top of that.
    """
    mimetype = _media_mimetype(filename)
    size = os.path.getsize(full)
    range_header = request.headers.get("Range", "")
    try:
        bounds = recordings_page.parse_range(range_header, size) \
            if range_header else None
    except ValueError:
        return Response(status=416, headers={
            "Accept-Ranges": "bytes",
            "Content-Range": "bytes */%d" % size})
    if bounds is not None:
        start, end = bounds
        length = end - start + 1
        return Response(_stream(full, start, length), status=206,
                        mimetype=mimetype, headers={
                            "Accept-Ranges": "bytes",
                            "Content-Range": "bytes %d-%d/%d"
                                             % (start, end, size),
                            "Content-Length": str(length)})
    response = send_file(full, conditional=True, mimetype=mimetype)
    response.headers["Accept-Ranges"] = "bytes"
    return response


# --------------------------------------------------------------------------
# minimal HTML: no build step, no external resources
# --------------------------------------------------------------------------
CSS = """
body{background:#14161a;color:#e8e8e8;font:15px/1.7 system-ui,sans-serif;
 display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0}
.box{background:#1a1d23;padding:32px;border-radius:12px;max-width:400px;width:90%}
h2{margin:0 0 20px;font-weight:600}
button{width:100%;margin-top:16px;padding:12px;border:none;border-radius:8px;
 background:#0dbd8b;color:#fff;font-size:15px;cursor:pointer}
.err{color:#e06c6c;margin-top:12px;text-align:center;min-height:20px}
.hint{color:#6b7078;font-size:12px;margin-top:16px;text-align:center}
a{color:#7cc4ff}
"""


def render_login():
    """A sign-in page that completes the whole flow by itself.

    Element keeps its token in localStorage on this same origin (the portal
    lives under the same domain), so the page reads it, requests a one-time
    OpenID token from Synapse and hands it to the server, which answers with
    an HttpOnly cookie. No copy-pasting and no token in the address bar.
    """
    home = "https://%s" % DOMAIN if DOMAIN else "/"
    body = """<div class='box'>
  <h2>&#128274; {title}</h2>
  <p class='err' id='msg'>{denied}</p>
  <p id='do' style='display:none'><button id='go' type='button'>{enter}</button></p>
  <p><a href='{home}'>{login}</a></p>
  <p class='hint'>&larr; <a href='{home}' style='color:inherit'>{back}</a></p>
</div>
<script>
(function () {{
  "use strict";
  function token() {{
    try {{
      var v = localStorage.getItem("mx_access_token");
      if (v) return String(v).replace(/^"|"$/g, "");
    }} catch (e) {{}}
    try {{
      var peg = window.mxMatrixClientPeg && window.mxMatrixClientPeg.get();
      if (peg && peg.getAccessToken) return peg.getAccessToken() || "";
    }} catch (e) {{}}
    return "";
  }}
  function say(text) {{
    var el = document.getElementById("msg");
    if (el) el.textContent = text;
  }}
  async function requestOpenId(t) {{
    var hs = "/_matrix/client/v3";
    var headers = {{ Authorization: "Bearer " + t, "Content-Type": "application/json" }};
    var w = await fetch(hs + "/account/whoami", {{ headers: headers }});
    if (!w.ok) throw new Error("Matrix HTTP " + w.status);
    var uid = (await w.json()).user_id;
    var r = await fetch(hs + "/user/" + encodeURIComponent(uid) + "/openid/request_token", {{
      method: "POST", headers: headers, body: "{{}}"
    }});
    if (!r.ok) throw new Error("OpenID HTTP " + r.status);
    return (await r.json()).access_token;
  }}
  async function login() {{
    var t = token();
    if (!t) {{ say({no_token}); return; }}
    try {{
      var oid = await requestOpenId(t);
      var res = await fetch("session", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json", "X-Recorder-Openid": oid }},
        credentials: "same-origin",
        body: "{{}}"
      }});
      var data = await res.json().catch(function () {{ return {{}}; }});
      if (res.ok && data.ok) {{ location.replace("./"); return; }}
      say(data.error || ("HTTP " + res.status));
    }} catch (e) {{ say(String(e && e.message || e)); }}
  }}
  if (token()) {{
    document.getElementById("do").style.display = "";
    document.getElementById("go").addEventListener("click", login);
    login();
  }}
}})();
</script>""".format(
        title=html.escape(t("portal_title")),
        denied=html.escape(t("portal_denied")),
        enter=html.escape(t("portal_enter")),
        login=html.escape(t("portal_login")),
        back=html.escape(t("portal_back")),
        home=html.escape(home),
        no_token=json.dumps(t("portal_no_token")))
    return ("<!doctype html><html lang='%s'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body>%s</body></html>"
            % (LANG, html.escape(t("portal_title")), CSS, body))


@app.errorhandler(401)
def _unauthorized(_error):
    if request.path.startswith("/session") or request.path.startswith("/api"):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    # The sign-in page is an error page for protected resources: it must keep
    # the 401 status instead of masking the denial with HTTP 200.
    return Response(render_login(), status=401, mimetype="text/html; charset=utf-8")


if __name__ == "__main__":
    app.logger.info("recordings portal on %s (min power %d)",
                    PUBLIC_DIR, VIEW_MIN)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "80")), threaded=True)




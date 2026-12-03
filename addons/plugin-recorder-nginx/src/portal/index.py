#!/usr/bin/env python3
"""
Portal: serves the recordings archive with real Matrix authorization.

Two rules that make this different from a static file server:

  1. The index is filtered per caller. You see only rooms you are a member of
     and where you hold enough power. A URL is not a capability.
  2. Every file request is re-authorized. Copying a link to a colleague who is
     not in the room yields 403, not the MP4.

Authorization is delegated to Synapse: the browser sends a one-time Matrix
OpenID token, we verify it via /_matrix/federation/v1/openid/userinfo to learn
the user id, and then read the room state using the recorder bot account.
Server admins see everything.
"""

import datetime
import functools
import html
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.parse

import requests
from flask import Flask, jsonify, request, send_file, Response, abort, session

try:
    import recordings_page
except ImportError:
    recordings_page = None

PORT = int(os.environ.get("PORT", "8899"))
PUBLIC_DIR = os.environ.get("PUBLIC_DIR", "/public")
SYNAPSE_URL = os.environ.get("SYNAPSE_URL", "").rstrip("/")
SYNAPSE_FEDERATION_URL = os.environ.get("SYNAPSE_FEDERATION_URL", SYNAPSE_URL).rstrip("/")
DOMAIN = os.environ.get("DOMAIN", "")
LANG = os.environ.get("INSTALL_LANGUAGE", "ru")
CA = os.environ.get("TLS_CA_FILE", "")
CACHE_TTL = 0

VIEW_MIN = int(os.environ.get("RECORDINGS_MIN_POWER_LEVEL", "50"))
COOKIE_PATH = os.environ.get("PORTAL_COOKIE_PATH", "/recordings/")

ACCOUNTS = [a.strip() for a in os.environ.get("RECORDER_ACCOUNTS", "").split(",") if a.strip()]
BOT_PASSWORD_FILE = os.environ.get("RECORDER_BOT_PASSWORD_FILE", "/run/secrets/bot-1.password")

app = Flask(__name__)
_secret_file = os.environ.get("PORTAL_SECRET_FILE", "")
if _secret_file and os.path.isfile(_secret_file):
    app.secret_key = open(_secret_file, "rb").read().strip()
else:
    app.secret_key = os.environ.get("PORTAL_SECRET_KEY") or secrets.token_hex(32)

app.config.update(
    SESSION_COOKIE_NAME="recorder_portal_session",
    SESSION_COOKIE_PATH=COOKIE_PATH,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("PORTAL_COOKIE_SECURE", "true").lower() != "false",
    PERMANENT_SESSION_LIFETIME=7 * 24 * 3600,
)

SESSION = requests.Session()
_service_token = None
_service_lock = threading.Lock()
_room_cache = {}
_name_cache = {}

T = {
    "ru": {
        "title": "Записи конференций",
        "empty": "Записей пока нет.",
        "denied": "Нет доступа. Войдите тем же аккаунтом Matrix, что и в Element.",
        "login": "Войти через Element",
        "room": "Комната",
        "size": "Размер",
        "date": "Дата",
        "duration_hint": "Скачать",
        "back": "Назад к списку",
        "enter": "Войти",
        "no_token": "Не удалось прочитать сессию Element. Откройте страницу ещё раз из кнопки «Записи».",
    },
    "en": {
        "title": "Conference recordings",
        "empty": "No recordings yet.",
        "denied": "Access denied. Sign in with the same Matrix account as Element.",
        "login": "Sign in via Element",
        "room": "Room",
        "size": "Size",
        "date": "Date",
        "duration_hint": "Download",
        "back": "Back to list",
        "enter": "Sign in",
        "no_token": "Could not read the Element session. Reopen this page from the Recordings link.",
    },
}


# rc7: strings for the grouped recordings page (template taken from the
# monolithic installer's rec-publish.py, layout aligned with the Cloud portal).
T["ru"].update({
    "total": "всего записей:",
    "recs": "запис(ей)",
    "audio": "звук",
    "no_audio": "ЗВУКА НЕТ",
    "dl_video": "скачать видео",
    "dl_audio": "только звук",
    "dl_frame": "скачать кадр",
    "logout": "выйти",
    "admin": "\U0001F451 Серверный админ",
    "room_admin": "\U0001F465 Админ комнаты",
    "orphan": "Записи без привязки к комнате",
})
T["en"].update({
    "total": "recordings:",
    "recs": "recording(s)",
    "audio": "audio",
    "no_audio": "NO AUDIO",
    "dl_video": "download video",
    "dl_audio": "audio only",
    "dl_frame": "download frame",
    "logout": "sign out",
    "admin": "\U0001F451 Server admin",
    "room_admin": "\U0001F465 Room admin",
    "orphan": "Recordings without a room",
})


def t(key):
    return T.get(LANG, T["ru"]).get(key, key)


def verify():
    return CA if CA and os.path.isfile(CA) else True


def _service_login():
    """Токен сервисного устройства бота #1. Один login на процесс."""
    global _service_token
    with _service_lock:
        if _service_token:
            return _service_token
        if not ACCOUNTS or not SYNAPSE_URL or not os.path.isfile(BOT_PASSWORD_FILE):
            return None
        password = open(BOT_PASSWORD_FILE, encoding="utf-8").read().rstrip("\n")
        payload = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": ACCOUNTS[0]},
            "password": password,
            "device_id": "RECORDER_PORTAL_1",
        }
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
    """GET-запрос в Synapse от имени бота с перелогином при 401."""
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

def verify_openid(openid_token):
    """Проверяем одноразовый OpenID-токен через Federation API Synapse."""
    if not openid_token or not SYNAPSE_FEDERATION_URL:
        return None
    try:
        r = SESSION.get(
            SYNAPSE_FEDERATION_URL + "/_matrix/federation/v1/openid/userinfo",
            params={"access_token": openid_token},
            timeout=5, verify=verify(),
        )
        if r.status_code == 200:
            sub = r.json().get("sub") or ""
            if sub.startswith("@") and (not DOMAIN or sub.endswith(":" + DOMAIN)):
                return sub
    except requests.RequestException:
        pass
    return None


def current_user():
    """Возвращает user_id из подписанной сессии или из заголовка X-Recorder-Openid."""
    uid = session.get("user")
    if isinstance(uid, str) and uid.startswith("@"):
        return uid
    oid = (request.headers.get("X-Recorder-Openid") or "").strip()
    return verify_openid(oid) if oid else None

def room_access(user_id, room_id):
    """Return (is_member, power_level) for this user in this room."""
    now = time.monotonic()
    hit = _room_cache.get(room_id)
    if hit and hit[1] > now:
        state = hit[0]
    else:
        state = {}
        r = _bot_get("/_matrix/client/v3/rooms/%s/state"
                     % urllib.parse.quote(room_id, safe=""), timeout=6)
        if not r or r.status_code != 200:
            return False, 0
        for ev in r.json():
            if ev.get("type") == "m.room.member":
                state.setdefault("members", {})[ev.get("state_key")] = ev
            elif ev.get("type") == "m.room.power_levels":
                state["pl"] = ev.get("content", {})
        if CACHE_TTL > 0:
            _room_cache[room_id] = (state, now + CACHE_TTL)

    members = state.get("members", {})
    me = members.get(user_id)
    if not me or me.get("content", {}).get("membership") != "join":
        return False, 0
    pl = state.get("pl", {})
    users = pl.get("users", {}) or {}
    level = users.get(user_id, pl.get("users_default", 0))
    return True, int(level) if isinstance(level, (int, float)) else 0


def is_server_admin(user_id):
    """Server admins see every recording. Uses the standard Synapse admin API."""
    r = _bot_get("/_synapse/admin/v2/users/%s"
                 % urllib.parse.quote(user_id, safe=""), timeout=5)
    return bool(r and r.status_code == 200 and r.json().get("admin"))


# --------------------------------------------------------------------------
# archive index
# --------------------------------------------------------------------------

SAFE = re.compile(r"^[A-Za-z0-9_.\-/]+$")


def scan_public():
    """Walk the public dir and build entries keyed by room directory."""
    out = []
    if not os.path.isdir(PUBLIC_DIR):
        return out
    for root, _dirs, files in os.walk(PUBLIC_DIR):
        for f in sorted(files):
            if not f.lower().endswith((".mp4", ".mp3", ".jpg")):
                continue
            p = os.path.join(root, f)
            rel = os.path.relpath(p, PUBLIC_DIR).replace(os.sep, "/")
            if not SAFE.match(rel):
                continue
            room_dir = rel.split("/")[0] if "/" in rel else ""
            out.append({
                "rel": rel,
                "name": f,
                "room_dir": room_dir,
                "bytes": os.path.getsize(p),
                "mtime": int(os.path.getmtime(p)),
            })
    out.sort(key=lambda e: e["mtime"], reverse=True)
    return out


def room_id_from_dir(room_dir):
    """Output dirs are 'roomid_domain' (sanitized). Rebuild a plausible id."""
    if not room_dir:
        return ""
    if room_dir.startswith("!"):
        return room_dir
    meta = os.path.join(PUBLIC_DIR, room_dir, "room.json")
    try:
        if os.path.commonpath([os.path.realpath(meta), os.path.realpath(PUBLIC_DIR)]) != os.path.realpath(PUBLIC_DIR):
            return ""
        with open(meta, encoding="utf-8") as fh:
            rid = json.load(fh).get("room_id", "")
        if rid.startswith("!") and ":" in rid:
            return rid
    except (OSError, ValueError, AttributeError):
        pass
    # Legacy dirs remain supported, but ambiguous IDs require a reviewed room.json.
    parts = room_dir.split("_", 1)
    if len(parts) == 2 and parts[1]:
        return "!%s:%s" % (parts[0], parts[1])
    return "!" + room_dir


def allowed_entries(user_id, entries):
    """Filter entries by room membership AND room power level.

    Membership alone is not enough: a PL0 member can sit in the call but must
    not necessarily read the recording back. This is the same rule the
    reference monolithic portal applies (`power >= 50`), except the threshold
    comes from RECORDINGS_MIN_POWER_LEVEL instead of being hardcoded, and it is
    independent from the level that may start a recording.
    """
    admin = is_server_admin(user_id)
    decisions = {}
    kept = []
    for e in entries:
        rid = room_id_from_dir(e["room_dir"])
        if rid not in decisions:
            decisions[rid] = (True, 999) if admin else room_access(user_id, rid)
        member, pl = decisions[rid]
        if member and (admin or pl >= VIEW_MIN):
            kept.append(e)
    return kept

@app.get("/")
@app.get("/index.html")
def index():
    user = current_user()

    if not user:
        return Response(render_login(), mimetype="text/html; charset=utf-8")

    entries = allowed_entries(user, scan_public())
    try:
        body = render_index(entries, user)
    except Exception:  # noqa: BLE001 - страница архива не имеет права падать
        app.logger.exception("recordings: render failed, serving static page")
        body = _static_page()
        if not body:
            return Response(_simple_error(), status=503,
                            mimetype="text/html; charset=utf-8")
    return Response(body, mimetype="text/html; charset=utf-8")

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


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
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/healthz")
def healthz():
    return {"ok": True, "synapse": bool(SYNAPSE_URL), "lang": LANG}

@app.post("/session")
def create_session():
    """Exchange a one-time Matrix OpenID token for a signed HttpOnly session cookie."""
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


@app.get("/api/list")
def api_list():
    user = current_user()
    if not user:
        return {"ok": False, "error": "unauthorized"}, 401
    entries = allowed_entries(user, scan_public())
    return {"ok": True, "user": user, "recordings": entries}

@app.get("/files/<path:rel>")
def file(rel):
    user = current_user()
    if not user:
        abort(401)
    if not SAFE.fullmatch(rel) or ".." in rel.split("/"):
        abort(400)
    if not rel.lower().endswith((".mp4", ".mp3", ".jpg")):
        abort(404)

    room_dir = rel.split("/")[0] if "/" in rel else ""
    rid = room_id_from_dir(room_dir)
    if not is_server_admin(user):
        member, pl = room_access(user, rid)
        if not member:
            app.logger.warning("denied %s for %s (room %s): not a member", rel, user, rid)
            abort(403)
        # Symmetric with allowed_entries(): a copied link must not be a
        # capability. Without this, the index hides a recording and the direct
        # URL still hands it out.
        if pl < VIEW_MIN:
            app.logger.warning("denied %s for %s (room %s): power %d < %d",
                               rel, user, rid, pl, VIEW_MIN)
            abort(403)

    full = os.path.realpath(os.path.join(PUBLIC_DIR, rel))
    if os.path.commonpath([full, os.path.realpath(PUBLIC_DIR)]) != os.path.realpath(PUBLIC_DIR) or not os.path.isfile(full):
        abort(404)
    return send_file(full, conditional=True)

# --------------------------------------------------------------------------
# minimal HTML (no build step, no external assets)
# --------------------------------------------------------------------------

CSS = """
:root{--bg:#0e1116;--fg:#e6edf3;--dim:#8b949e;--acc:#2f81f7;--card:#161b22;--line:#21262d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
 font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-start;
 justify-content:space-between;padding:20px 20px 16px;border-bottom:1px solid var(--line)}
h1{margin:0;font-size:19px;font-weight:600}
.sub{color:var(--dim);font-size:13px}
.who{color:var(--dim);font-size:13px;text-align:right}
.who a{color:var(--acc);text-decoration:none}
main{max-width:860px;margin:0 auto;padding:8px 20px 40px}
.room{margin:26px 0 0}
.room h2{margin:0 0 2px;font-size:16px;font-weight:600}
.room-meta{color:var(--dim);font-size:12px;margin:0 0 14px}
.rec{padding:14px 0 18px;border-bottom:1px solid var(--line)}
.rec h3{margin:0 0 4px;font-size:14px;font-weight:600;color:#c9d1d9}
.meta{color:var(--dim);font-size:12px;margin:0 0 8px}
.ok{color:#5ec27a}.no{color:#e06c6c}
video{width:100%;border-radius:8px;background:#000;display:block}
.poster{max-width:320px;border-radius:8px;display:block}
.links{margin:10px 0 0;font-size:13px}
.links a{color:var(--acc);text-decoration:none}
.links a:hover{text-decoration:underline}
.empty{color:var(--dim);padding:40px 0;text-align:center}
.login{max-width:460px;margin:60px auto;padding:24px;background:var(--card);
 border:1px solid var(--line);border-radius:10px}
.login a{color:var(--acc)}
code{background:#21262d;padding:2px 6px;border-radius:4px;font-size:12px}
"""


def page(title, body):
    return ("<!doctype html><html lang='%s'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body>%s</body></html>"
            % (LANG, html.escape(title), CSS, body))


def render_login():
    """Login page that finishes the job by itself.

    Element stores the access token in localStorage on this same origin (the
    portal is served under the same domain), so the page reads it and hands it
    to the server, which replies with an HttpOnly cookie. No copy-paste and no
    token in the address bar.
    """
    home = "https://%s" % DOMAIN if DOMAIN else "/"
    body = """<header><h1>{title}</h1></header>
<main><div class='login'>
  <p id='msg'>{denied}</p>
  <p id='do' style='display:none'><button id='go' type='button'
     style='background:var(--acc);color:#fff;border:0;padding:9px 16px;
            border-radius:6px;font-size:14px;cursor:pointer'>{enter}</button></p>
  <p><a href='{home}'>{signin}</a></p>
  <p style='color:var(--dim);font-size:13px'>&larr;
     <a href='{home}' style='color:inherit'>{back}</a></p>
</div></main>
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
</script>""".format(title=html.escape(t("title")),
                     denied=html.escape(t("denied")),
                     enter=html.escape(t("enter")),
                     signin=html.escape(t("login")),
                     back=html.escape(t("back")),
                     home=html.escape(home),
                     no_token=json.dumps(t("no_token")))
    return page(t("title"), body)


# --------------------------------------------------------------------------
# recordings page: one card per recording, grouped by room
#
# The layout is the one from the monolithic installer (rec-publish.py): a
# poster frame, a "mm:ss · WxH · MB · audio codec" line, an inline player and
# "download video / audio only" links. Grouping by room follows the Cloud
# portal, so the same archive looks the same on both editions.
# --------------------------------------------------------------------------

_FNAME_TS = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T_](\d{2})[-:](\d{2})[-:](\d{2})")


def load_meta():
    """index.json written by the publisher: relative path -> probe metadata."""
    out = {}
    try:
        with open(os.path.join(PUBLIC_DIR, "index.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return out
    for e in data if isinstance(data, list) else []:
        rel = (e or {}).get("file") or ""
        if rel:
            out[rel] = e
    return out


def recording_when(base, mtime):
    m = _FNAME_TS.search(base)
    if m:
        try:
            return datetime.datetime(*[int(x) for x in m.groups()]).strftime("%d.%m.%Y %H:%M:%S")
        except ValueError:
            pass
    return datetime.datetime.fromtimestamp(mtime).strftime("%d.%m.%Y %H:%M:%S")


def human_duration(seconds):
    if not seconds:
        return ""
    seconds = int(round(float(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return "%d:%02d:%02d" % (hours, minutes, secs) if hours else "%d:%02d" % (minutes, secs)

def room_display_name(rid):
    """m.room.name, then m.room.canonical_alias. Never fatal: a room with no
    name is shown by its id, which is what the archive has anyway."""
    if not rid or not SYNAPSE_URL:
        return ""
    now = time.monotonic()
    hit = _name_cache.get(rid)
    if hit and hit[1] > now:
        return hit[0]
    name = ""
    for event, key in (("m.room.name", "name"), ("m.room.canonical_alias", "alias")):
        r = _bot_get("/_matrix/client/v3/rooms/%s/state/%s"
                     % (urllib.parse.quote(rid, safe=""), event), timeout=4)
        if not r:
            break
        if r.status_code == 200:
            name = (r.json() or {}).get(key) or ""
            if name:
                break
    _name_cache[rid] = (name, now + 300)
    return name

def group_recordings(entries):
    """Files -> one dict per recording: mp4, mp3 and jpg share a base name.

    Rows are keyed by (room_dir, base): a poster belonging to a recording must
    not show up as a separate card, which is exactly what a flat file listing
    did before.
    """
    groups = {}
    for e in entries:
        base, ext = os.path.splitext(e["name"])
        rec = groups.get((e["room_dir"], base))
        if rec is None:
            rec = groups[(e["room_dir"], base)] = {
                "room_dir": e["room_dir"], "base": base, "mtime": 0,
                "mp4": None, "mp3": None, "jpg": None}
        rec["mtime"] = max(rec["mtime"], e["mtime"])
        ext = ext.lower()
        if ext == ".mp4":
            rec["mp4"] = e
        elif ext == ".mp3":
            rec["mp3"] = e
        elif ext == ".jpg":
            rec["jpg"] = e
    return sorted(groups.values(), key=lambda r: r["mtime"], reverse=True)


def file_url(rel):
    return "files/" + urllib.parse.quote(rel)


def render_card(rec, meta):
    main = rec["mp4"] or rec["mp3"] or rec["jpg"]
    bits = []
    if meta:
        duration = human_duration(meta.get("duration"))
        if duration:
            bits.append(duration)
        if meta.get("width") and meta.get("height"):
            bits.append("%sx%s" % (meta["width"], meta["height"]))
    bits.append(human(main["bytes"]))
    if meta:
        codec = meta.get("audio_codec")
        if codec:
            bits.append("<span class='ok'>%s %s</span>"
                        % (html.escape(t("audio")), html.escape(str(codec))))
        elif meta.get("has_audio") is False:
            bits.append("<span class='no'>%s</span>" % html.escape(t("no_audio")))

    player = ""
    if rec["mp4"]:
        poster = (" poster='%s'" % file_url(rec["jpg"]["rel"])) if rec["jpg"] else ""
        player = ("<video controls preload='metadata'%s>"
                  "<source src='%s' type='video/mp4'></video>"
                  % (poster, file_url(rec["mp4"]["rel"])))
    elif rec["jpg"]:
        player = "<img class='poster' src='%s' alt=''>" % file_url(rec["jpg"]["rel"])

    links = []
    if rec["mp4"]:
        links.append("<a href='%s' download>%s</a>"
                     % (file_url(rec["mp4"]["rel"]), html.escape(t("dl_video"))))
    if rec["mp3"]:
        links.append("<a href='%s' download>%s</a>"
                     % (file_url(rec["mp3"]["rel"]), html.escape(t("dl_audio"))))
    if not links and rec["jpg"]:
        links.append("<a href='%s' download>%s</a>"
                     % (file_url(rec["jpg"]["rel"]), html.escape(t("dl_frame"))))

    return ("<div class='rec'><h3>%s</h3><p class='meta'>%s</p>%s<p class='links'>%s</p></div>"
            % (html.escape(recording_when(rec["base"], rec["mtime"])),
               " &middot; ".join(bits), player, " &middot; ".join(links)))


def _simple_error():
    """Ответ без шаблона: используется, только если нет даже статической
    страницы. Короткий и честный, без стека в браузере."""
    return ("<!doctype html><meta charset='utf-8'><title>%s</title>"
            "<body style=\"background:#0d1117;color:#e6edf3;font:15px sans-serif;padding:40px\">"
            "<h1>%s</h1><p>%s</p></body>"
            % (html.escape(t("title")), html.escape(t("title")),
               html.escape(t("empty"))))


def _legacy_index(entries, user):
    """Запасная разметка на случай, если recordings_page недоступен."""
    metas = load_meta()
    cards = []
    for rec in group_recordings(entries):
        main = rec["mp4"] or rec["mp3"] or rec["jpg"]
        cards.append(render_card(rec, metas.get(main["rel"])))
    head = ("<header><div><h1>%s</h1><div class='sub'>%s %d</div></div></header>"
            % (html.escape(t("title")), html.escape(t("total")), len(cards)))
    body = "%s<main>%s</main>" % (head, "".join(cards) or
                                  "<div class='empty'>%s</div>" % html.escape(t("empty")))
    return page(t("title"), body)


def _static_page():
    """Опубликованная страница как последний рубеж.

    Если рендер падает, отдать готовый index.html лучше, чем 500: архив
    остаётся читаемым, а ошибка уходит в лог, а не в браузер.
    """
    path = os.path.join(PUBLIC_DIR, "index.html")
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def render_index(entries, user):
    """Группировка и разметка — из шаблона монолитной сборки.

    Авторизация остаётся здесь: `entries` уже отфильтрованы по членству и
    power level, поэтому шаблон получает только то, что вызывающему можно
    видеть. Разметка вынесена в recordings_page.py, чтобы та же страница
    могла быть собрана статически (инсталлятор, восстановление).
    """
    recorded = group_recordings(entries)
    metas = load_meta()

    rooms, orphan = {}, []
    for rec in recorded:
        rid = room_id_from_dir(rec["room_dir"]) if rec["room_dir"] else ""
        if rid and ":" in rid:
            rooms.setdefault(rid, []).append(rec)
        else:
            orphan.append(rec)

    def item(rec):
        main = rec["mp4"] or rec["mp3"] or rec["jpg"]
        meta = metas.get(main["rel"]) or {}
        return {
            "base": rec["base"],
            "when": recording_when(rec["base"], rec["mtime"]),
            "mtime": rec["mtime"],
            "bytes": main["bytes"],
            "duration": human_duration(meta.get("duration")),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "audio_codec": meta.get("audio_codec"),
            "has_audio": meta.get("has_audio"),
            "mp4": rec["mp4"]["rel"] if rec["mp4"] else "",
            "mp3": rec["mp3"]["rel"] if rec["mp3"] else "",
            "jpg": rec["jpg"]["rel"] if rec["jpg"] else "",
        }

    groups = []
    for rid in sorted(rooms, key=lambda x: (room_display_name(x) or x).lower()):
        groups.append({
            "room_id": rid,
            "room_dir": rooms[rid][0]["room_dir"] if rooms[rid] else "",
            "room_name": room_display_name(rid),
            "recordings": sorted([item(r) for r in rooms[rid]],
                                 key=lambda r: r["mtime"], reverse=True),
        })
    if orphan:
        groups.append({"room_id": "", "room_dir": "", "room_name": "", "orphan": True,
                       "recordings": sorted([item(r) for r in orphan],
                                            key=lambda r: r["mtime"], reverse=True)})

    role = t("admin") if is_server_admin(user) else t("room_admin")
    if recordings_page is None:
        return _legacy_index(entries, user)
    return recordings_page.render(groups, lang=LANG, user=user, role=role,
                                  prefix="", logout_link="logout")


if __name__ == "__main__":
    app.logger.info("portal: public=%s synapse=%s lang=%s", PUBLIC_DIR, SYNAPSE_URL, LANG)
    app.run(host="0.0.0.0", port=PORT, threaded=True)

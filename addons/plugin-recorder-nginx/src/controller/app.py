#!/usr/bin/env python3
"""
Recording controller for the overlay plugin.

Improvements over the reference controller:

  _reconcile() is a NOOP here, on purpose.
  The reference implementation polls LiveKit Egress to decide whether a
  recording is still running. Overlay installs must not assume Egress exists
  (many Element Call deployments run LiveKit without egress at all, and the
  plugin never calls LiveKit). Worker state is therefore derived from the
  workers themselves: /status is the single source of truth, and a recording
  is only reported "stopped" once the worker has finalized the file.

  This removes a whole class of "button stuck on Stop" bugs where Egress
  and the recorder disagreed.

Job state is kept in memory plus a JSON file, so a controller restart does not
lose track of an in-flight recording.
"""

import json
import os
import threading
import time

import requests
from flask import Flask, jsonify, request

PLUGIN_VERSION = os.environ.get("PLUGIN_VERSION", "3.4.1-rc8")
PORT = int(os.environ.get("PORT", "8765"))


def _worker_urls():
    """RECORDER_URLS (comma list) wins; RECORDER_URL is the single-worker form.

    Both are read lazily and never raise: a missing worker URL must degrade the
    report, not crash the process (a crashed controller is a 502 for the whole
    button, which is exactly the failure mode this plugin exists to avoid).
    """
    raw = []
    for key in ("RECORDER_URLS", "RECORDER_URL"):
        value = os.environ.get(key, "") or ""
        raw.extend(part.strip() for part in value.split(",") if part.strip())
    seen, urls = set(), []
    for url in raw:
        url = url.rstrip("/")
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


RECORDER_URLS = _worker_urls()
TOKEN = open(os.environ["RECORDER_TOKEN_FILE"]).read().strip() if os.getenv("RECORDER_TOKEN_FILE") else os.getenv("RECORDER_TOKEN", "")
ACCOUNTS = [a.strip() for a in os.environ.get("RECORDER_ACCOUNTS", "").split(",") if a.strip()]
MIN_POWER = int(os.environ.get("RECORDING_MIN_POWER_LEVEL", "50"))
DOMAIN = os.environ.get("DOMAIN", "")
LANG = os.environ.get("INSTALL_LANGUAGE", "ru")
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/output")
PUBLIC_DIR = os.environ.get("PUBLIC_DIR", "/public")
CA = os.environ.get("TLS_CA_FILE", "")
# Read by whoami() and room_power(). The compose template always passes it;
# without this line the lookup raises NameError and /start answers 500.
SYNAPSE_URL = os.environ.get("SYNAPSE_URL", "").rstrip("/")
ADOPT = os.environ.get("ADOPT_MODE", "false").lower() == "true"
ADOPT_URL = os.environ.get("ADOPT_CONTROLLER_URL", "")
ADOPT_PORTAL = os.environ.get("ADOPT_PORTAL_URL", "")
STATE_FILE = os.environ.get("STATE_FILE", "/tmp/controller-state.json")

SESSION = requests.Session()

app = Flask(__name__)
_lock = threading.Lock()
_jobs = {}          # room_id -> job dict
_worker_busy = {}   # base url -> room_id
_reserved = {}          # base url -> (room_id, reserved_at)
ACTIVE_STATES = ("recording", "stopping", "processing")
RESERVE_TTL = 900       # backstop, seconds
RESERVE_GRACE = 120     # keep a reservation this long after the job ended


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def verify_tls():
    if CA and os.path.isfile(CA):
        return CA
    return True


# --------------------------------------------------------------------------
# caller authorization
# --------------------------------------------------------------------------




@app.get('/api/config')
def config():
    return jsonify(bots=ACCOUNTS,minPowerLevel=MIN_POWER,lang=LANG,auth_mode='openid')


service_token = {}
_service_lock = threading.Lock()


def _service_login(index):
    """Токен сервисного устройства бота #(index+1). Один login на процесс для
    каждого бота; при 429 ждём Retry-After/retry_after_ms и повторяем ОДИН раз
    (не циклом: Synapse за это банит по rate limit)."""
    with _service_lock:
        cached = service_token.get(index)
        if cached:
            return cached
        password = open("/run/secrets/bot-%d.password" % (index + 1)).read().rstrip("\n")
        payload = {"type": "m.login.password",
                   "identifier": {"type": "m.id.user", "user": ACCOUNTS[index]},
                   "password": password,
                   "device_id": "RECORDER_AUTH_%d" % (index + 1)}
        login = SESSION.post(SYNAPSE_URL + "/_matrix/client/v3/login", json=payload,
                             timeout=8, verify=verify_tls())
        if login.status_code == 429:
            try:
                body = login.json()
            except ValueError:
                body = {}
            wait = (body or {}).get("retry_after_ms")
            try:
                wait = int(wait) / 1000.0 if wait is not None else float(login.headers.get("Retry-After") or 1.5)
            except ValueError:
                wait = 1.5
            time.sleep(max(0.2, min(wait, 5.0)))
            login = SESSION.post(SYNAPSE_URL + "/_matrix/client/v3/login", json=payload,
                                 timeout=8, verify=verify_tls())
        login.raise_for_status()
        service_token[index] = login.json()["access_token"]
        return service_token[index]


def _invalidate(index, token):
    with _service_lock:
        if service_token.get(index) == token:
            service_token.pop(index, None)


def identify():
    """OpenID proof (X-Recorder-Openid) -> Matrix user id, or (None, http code)."""
    proof = request.headers.get("X-Recorder-Openid", "")
    if not proof or os.getenv("OPENID_VERIFY", "on") != "on":
        return None, 401
    try:
        fed = os.getenv("SYNAPSE_FEDERATION_URL", SYNAPSE_URL).rstrip("/")
        r = SESSION.get(fed + "/_matrix/federation/v1/openid/userinfo",
                        params={"access_token": proof}, timeout=5,
                        verify=verify_tls(), allow_redirects=False)
    except (OSError, ValueError, requests.RequestException) as exc:
        app.logger.warning("openid verify failed: %s", exc)
        return None, 503
    if r.status_code in (401, 403):
        return None, 401
    if r.status_code != 200:
        return None, 503
    try:
        uid = (r.json() or {}).get("sub")
    except ValueError:
        uid = None
    if not isinstance(uid, str) or not uid.startswith("@"):
        return None, 401
    return uid, 200


def authorize(room, account_index=0):
    """OpenID-личность пользователя + проверка прав в комнате.

    Проверка прав идёт от имени бота, которому досталась запись (account_index),
    а не всегда от бота #1. Join в комнату делает только этот бот: иначе бот #1
    оказывается участником всех записываемых комнат и получает их E2EE-ключи,
    а при параллельной записи его leave/invite ломает вторую комнату."""
    from urllib.parse import quote
    uid, code = identify()
    if not uid:
        return None, code
    try:
        for attempt in range(2):
            token = _service_login(account_index)
            res = SESSION.post(SYNAPSE_URL + "/_matrix/client/v3/join/" + quote(room, safe=""),
                               headers={"Authorization": "Bearer " + token}, json={},
                               timeout=8, verify=verify_tls())
            if res.status_code == 401:
                _invalidate(account_index, token)
                if attempt == 0:
                    continue
                return None, 503
            if res.status_code == 403:
                # комната invite-only и бота не пригласили: прав не проверить
                return (uid, (False, 0)), 200
            if res.status_code not in (200, 201):
                return None, 503
            verdict = room_power(token, room, uid)
            if verdict is None:
                return None, 503
            return (uid, verdict), 200
    except (OSError, ValueError, IndexError, KeyError, requests.RequestException) as exc:
        app.logger.warning("authorize failed: %s", exc)
    return None, 503



def room_power(token, room_id, user_id):
    """
    Return (is_member, power_level) or None when it cannot be determined.

    This is the check that actually protects /start. The button computes a
    power level locally for a nicer error message, but that number comes from
    the browser and is trivially forged -- it must never be the only gate.
    None means "could not verify", which callers must treat as a refusal.
    """
    import urllib.parse
    quoted = urllib.parse.quote(room_id, safe="")
    try:
        state = SESSION.get(
            "%s/_matrix/client/v3/rooms/%s/state/m.room.power_levels"
            % (SYNAPSE_URL, quoted),
            headers={"Authorization": "Bearer " + token}, timeout=6,
            verify=verify_tls())
        if state.status_code == 404:
            return (False, 0)
        if state.status_code != 200:
            return None
        levels = state.json() or {}

        member = SESSION.get(
            "%s/_matrix/client/v3/rooms/%s/state/m.room.member/%s"
            % (SYNAPSE_URL, quoted, urllib.parse.quote(user_id, safe="")),
            headers={"Authorization": "Bearer " + token}, timeout=6,
            verify=verify_tls())
        if member.status_code != 200:
            return (False, 0)
        if (member.json() or {}).get("membership") != "join":
            return (False, 0)

        users = levels.get("users") or {}
        pl = users.get(user_id)
        if not isinstance(pl, (int, float)):
            pl = levels.get("users_default", 0)
        return (True, int(pl))
    except (requests.RequestException, ValueError) as exc:
        app.logger.warning("power level check failed: %s", exc)
        return None


def worker_health(url, timeout=3):
    try:
        r = SESSION.get(url + "/health", timeout=timeout, verify=verify_tls())
        if r.status_code == 200:
            return r.json()
    except requests.RequestException:
        pass
    return None


def worker_status(url, timeout=3):
    try:
        r = SESSION.get(url + "/status", timeout=timeout, verify=verify_tls(),
                        headers={"X-Recorder-Token": TOKEN})
        if r.status_code == 200:
            return r.json()
    except requests.RequestException:
        pass
    return None


def worker_post(url, path, payload=None, timeout=8):
    try:
        r = SESSION.post(url + path, json=payload or {}, timeout=timeout,
                         verify=verify_tls(), headers={"X-Recorder-Token": TOKEN})
        return r.status_code, (r.json() if r.content else {})
    except requests.RequestException as exc:
        return 0, {"error": str(exc)}


def pick_worker(room_id):
    """Return (url, health) for an idle worker and RESERVE it for this room.

    Worker /health flips to busy=true only after the browser has actually
    joined the call, which takes seconds. Checking that flag alone lets two
    concurrent starts pick the same worker, so the choice is made transactional
    here: _reserved[url] = (room_id, ts) is written while start() holds _lock,
    and a worker already held by another room is skipped. Stale reservations
    are dropped once their job leaves the active states; RESERVE_TTL is only a
    backstop against a reservation whose job never got persisted.
    """
    now = time.time()

    # 1. drop reservations of jobs that are no longer running
    for url in list(_reserved):
        rid, ts = _reserved[url]
        job = _jobs.get(rid) or {}
        if job.get("state") not in ACTIVE_STATES and now - ts > RESERVE_GRACE:
            _reserved.pop(url, None)
    for url, rid in list(_worker_busy.items()):
        if (_jobs.get(rid) or {}).get("state") not in ACTIVE_STATES:
            _worker_busy.pop(url, None)

    # 2. pick a worker that is neither busy nor reserved by another room
    free = []
    for url in RECORDER_URLS:
        h = worker_health(url)
        if not h:
            continue
        rid = _worker_busy.get(url)
        if rid and rid != room_id:
            continue
        held = _reserved.get(url)
        if held and held[0] != room_id and now - held[1] <= RESERVE_TTL:
            continue
        if h.get("busy") is not False:
            continue
        free.append((url, h))
    if not free:
        return None, None

    # a worker whose profile already has storageState is faster on first frame
    free.sort(key=lambda item: (not item[1].get("profile", {}).get("exists", False), item[0]))
    url = free[0][0]
    _reserved[url] = (room_id, now)
    app.logger.info("pick_worker: room=%s -> %s (reserved)", room_id, url)
    return free[0]


def release_worker(url, room_id):
    """Drop the reservation made by pick_worker() when start() gives up.

    Kept on purpose for "not a room member": the button invites exactly the
    bot named in that 403 and retries, and the retry must land on the same
    worker. Every other refusal frees the worker at once instead of holding it
    for RESERVE_GRACE.
    """
    with _lock:
        held = _reserved.get(url)
        if held and held[0] == room_id:
            _reserved.pop(url, None)


def persist():
    try:
        tmp = STATE_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(_jobs, fh)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def load_state():
    global _jobs
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as fh:
                _jobs = json.load(fh)
        except (OSError, json.JSONDecodeError):
            _jobs = {}


def _reconcile():
    """Intentionally a NOOP.

    Kept as a named hook so nobody 'fixes' the missing LiveKit Egress sync by
    adding one back: this plugin never talks to LiveKit Egress, and worker
    /status already carries the truth. See module docstring.
    """
    return None


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@app.get("/health")
@app.get("/api/health")
def health():
    """Liveness for the proxy plus a truthful picture of the workers.

    Always 200 while the process is up, even when every worker is down: the
    button and the installer distinguish "controller missing" (502/504) from
    "controller up, recorder not" (200 + worker_unavailable=true).
    """
    if request.path=='/health': return jsonify(ok=True)
    workers, reasons = [], []
    for url in RECORDER_URLS:
        h = worker_health(url)
        if not h:
            reasons.append("worker %s: no answer on /health" % url)
        authorized_status = worker_status(url) if h else None
        workers.append({"url": url, "ok": bool(h and authorized_status),
                        "busy": (h or {}).get("busy"),
                        "profile": (h or {}).get("profile", {}).get("exists")})
    if not RECORDER_URLS:
        reasons.append("RECORDER_URLS/RECORDER_URL is empty; start/stop will fail")
    elif not any(w["ok"] for w in workers):
        reasons.append("no worker reachable from the controller network")
    try:
        r=SESSION.get(SYNAPSE_URL+'/_matrix/client/versions',timeout=3,verify=verify_tls()); online=r.ok and bool(r.json().get('versions'))
    except (requests.RequestException,ValueError): online=False
    return jsonify({
        'auth_mode':'openid','synapse_online':online,'ready':online and bool(TOKEN) and os.getenv('OPENID_VERIFY','on')=='on' and bool(workers) and all(w['ok'] for w in workers),
        "ok": True,
        "service": "rec-controller",
        "version": PLUGIN_VERSION,
        "mode": "adopt" if ADOPT else "overlay",
        "domain": DOMAIN,
        "lang": LANG,
        "min_power_level": MIN_POWER,
        "worker_unavailable": not any(w["ok"] for w in workers),
        "workers": workers,
        "diagnostics": reasons,
        "active_jobs": sum(1 for j in _jobs.values() if j.get("state") == "recording"),
        "synapse_configured": bool(SYNAPSE_URL),
    })


@app.get("/api/version")
def version():
    return jsonify({"service": "rec-controller", "version": PLUGIN_VERSION,
                    "api": ["/api/health", "/api/version",
                            "/api/record/start", "/api/record/stop",
                            "/api/record/status"]})


@app.get("/api/record/status")
def status():
    """Always answer with a state for the room the caller asked about.

    The 3.1.x version returned {"rows": [...], "active": [...]} whenever the
    room had no job yet. That body has no `state` key, so the button read it as
    `undefined` and showed "Некорректный ответ сервера записи
    (status=undefined)" in every room where nothing had been recorded -- which
    on a fresh install is every room. A status endpoint that cannot say "idle"
    is not a status endpoint.
    """
    room_id = (request.args.get("room") or request.args.get("roomId")
               or request.args.get("room_id") or "")
    _reconcile()
    if ADOPT:
        return jsonify({"ok": True, "state": "unknown", "status": "unknown",
                        "mode": "adopt", "room": room_id})
    if not room_id:
        # List form: kept for tooling, but it carries a state too so that a
        # caller which forgets the room cannot break its own UI.
        return jsonify({
            "ok": True,
            "state": "idle",
            "status": "idle",
            "room": "",
            "rows": list(_jobs.values()),
            "active": [j for j in _jobs.values() if j.get("state") == "recording"],
        })
    with _lock:
        body = dict(poll_job(room_id))
    body["ok"] = True
    body["room"] = room_id
    body.setdefault("state", "idle")
    body["status"] = body["state"]
    return jsonify(body)


def poll_job(room_id):
    job = _jobs.get(room_id)
    if not job:
        return {"state": "idle", "room": room_id}
    if job.get("state") in ("published", "error"):
        return job
    url = job.get("worker")
    st = worker_status(url) if url else None
    import hashlib
    directory = "room-" + hashlib.sha256(room_id.encode()).hexdigest()
    media = os.path.join(PUBLIC_DIR, directory, os.path.basename(job.get("file") or ""))
    if job.get("file") and os.path.isfile(media):
        job["state"] = "published"
    elif st and st.get("room") == room_id and st.get("file") == job.get("file"):
        job["state"] = {"recording": "recording", "stopping": "stopping",
                        "finalized": "processing", "error": "error"}.get(st.get("state"), job["state"])
        job["elapsed"] = st.get("elapsed")
        if st.get("error"): job["error"] = st["error"]
    elif job.get('file') and os.path.isfile(os.path.join(OUTPUT_DIR,directory,os.path.basename(job['file'])+'.ready')):
        job['state']='processing'
    elif st and (st.get('room'), st.get('file')) != (room_id, job.get('file')):
        job['state']='error'
        job['error']='worker no longer owns this job; no finalized file'
    # A timeout is not evidence of termination. Preserve ownership; polling
    # resumes automatically and a second start cannot double-record the room.
    persist()
    return job


@app.post("/api/record/start")
def start():
    data = request.get_json(silent=True) or {}
    room_id = data.get("roomId") or data.get("room_id") or data.get("room")
    if not room_id:
        return jsonify({"ok": False, "error": "roomId required"}), 400

    # Identity first: an unauthenticated caller learns nothing about the pool.
    caller, code = identify()
    if not caller:
        return jsonify(ok=False, error='openid identity required'), code

    with _lock:
        if room_id in _jobs:
            poll_job(room_id)
        existing = _jobs.get(room_id)
        if existing and existing.get("state") in ("recording", "stopping", "processing"):
            return jsonify({"ok": True, "state": existing["state"], "note": "already active"}), 200

        url, h = pick_worker(room_id)
        if not url:
            free = [u for u in RECORDER_URLS if (worker_health(u) or {}).get("busy") is False]
            busy = [u for u in RECORDER_URLS if (worker_health(u) or {}).get("busy")]
            return jsonify({
                "ok": False,
                "error": "no idle recorder",
                "workers_busy": busy,
                "workers_free": free,
            }), 503

    # Права проверяет бот выбранного воркера (его позиция в RECORDER_URLS), а не
    # всегда бот #1: иначе бот #1 входит во все комнаты и держит их E2EE-ключи.
    account_index = RECORDER_URLS.index(url) if url in RECORDER_URLS else 0
    auth, code = authorize(room_id, account_index)
    if not auth:
        release_worker(url, room_id)
        return jsonify(ok=False, error='invalid identity or cannot verify room permissions'), code
    user_id, verdict = auth
    is_member, power = verdict
    if not is_member:
        return jsonify({"ok": False, "error": "not a room member",
                        "invite": ACCOUNTS[account_index],
                        "hint": "invite this recorder account into the room"}), 403
    if power < MIN_POWER:
        release_worker(url, room_id)
        return jsonify({"ok": False, "error": "power level too low",
                        "required": MIN_POWER, "actual": power}), 403

    with _lock:
        existing = _jobs.get(room_id)
        if existing and existing.get("state") in ("recording", "stopping", "processing"):
            return jsonify({"ok": True, "state": existing["state"], "note": "already active"}), 200
        code, body = worker_post(url, "/start", {
            "roomId": room_id,
            "roomName": data.get("roomName", ""),
            "lang": LANG,
        })
        if code not in (200, 202):
            held = _reserved.get(url)
            if held and held[0] == room_id:
                _reserved.pop(url, None)
            return jsonify({"ok": False, "error": "worker rejected start",
                            "worker": url, "detail": body}), 502

        _worker_busy[url] = room_id
        _jobs[room_id] = {
            "room": room_id,
            "roomName": data.get("roomName", ""),
            "worker": url,
            "file": body.get("file"),
            "state": "recording",
            "startedAt": int(time.time()),
            "startedBy": user_id,
        }
        persist()
        app.logger.info("recording started room=%s worker=%s", room_id, url)
        return jsonify({"ok": True, "state": "recording", "worker": url,
                        "file": body.get("file")}), 202


@app.post("/api/record/stop")
def stop():
    data = request.get_json(silent=True) or {}
    room_id = data.get("roomId") or data.get("room_id") or data.get("room")
    if not room_id:
        return jsonify({"ok": False, "error": "roomId required"}), 400

    caller, code = identify()
    if not caller:
        return jsonify(ok=False, error='openid identity required'), code
    with _lock:
        job = _jobs.get(room_id)
        owner = RECORDER_URLS.index(job.get("worker")) if job and job.get("worker") in RECORDER_URLS else 0
    auth, code = authorize(room_id, owner)
    if not auth:
        return jsonify(ok=False, error='invalid identity or cannot verify room permissions'), code
    user_id, verdict = auth
    is_member, power = verdict
    if not is_member:
        return jsonify({"ok": False, "error": "not a room member"}), 403

    with _lock:
        job = _jobs.get(room_id)
        if not job:
            return jsonify({"ok": False, "error": "no active recording for this room"}), 404
        # Whoever started it may stop it; anyone else needs the same power
        # level that start requires. Knowing the room id is not enough.
        if job.get("startedBy") not in (user_id, "") and power < MIN_POWER:
            return jsonify({"ok": False, "error": "power level too low"}), 403
        url = job.get("worker")
        if job.get('state') not in ('recording','stopping'): return jsonify(ok=False,error='job not active'),409
        code, body = worker_post(url, "/stop", {'roomId':room_id,'file':job.get('file')})
        if code not in (200, 202):
            return jsonify({"ok": False, "error": "worker rejected stop",
                            "detail": body}), 502
        job["state"] = "stopping"
        persist()
        app.logger.info("recording stopping room=%s worker=%s", room_id, url)
        return jsonify({"ok": True, "state": "stopping"}), 202


load_state()

if __name__ == "__main__":
    app.logger.info("controller: %d workers, min power %d, mode %s",
                    len(RECORDER_URLS), MIN_POWER, "adopt" if ADOPT else "overlay")
    if ADOPT:
        app.logger.info("adopt mode: forwarding is done by the proxy container, "
                        "this instance only serves /health")
    app.run(host="0.0.0.0", port=PORT, threaded=True)

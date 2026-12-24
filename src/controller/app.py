#!/usr/bin/env python3
"""
Recording controller for the monolithic Element stack.

Backport 0.2.0-rc1 of addons/plugin-recorder-nginx 3.4.1-rc8. Changes
against the previous monolith version:

  * Authentication is a one-time Matrix OpenID token sent in the
    X-Recorder-Openid header and verified through
    /_matrix/federation/v1/openid/userinfo. The user access_token never
    reaches the recording service in any form.
  * Room permissions are checked with the service token of the bot
    bound to the selected worker (its password comes from /run/secrets/bot-N.password).
    Only that bot joins the room; otherwise bot #1 would join every room
    and hold its E2EE keys.
  * Worker selection is reserved atomically (_reserved): a worker /health
    reports busy=true only after Puppeteer actually joined the call, and
    without reservation two rooms could get the same worker (rc7/rc8 fix).
  * _reconcile() is a NOOP: LiveKit Egress is not used, the state is
    derived from the workers' own /health.
  * Job state is kept in memory plus a JSON file: a controller restart
    does not lose recordings.
"""

import json
import os
import threading
import time

import requests
from flask import Flask, jsonify, request

PLUGIN_VERSION = os.environ.get("PLUGIN_VERSION", "0.2.0-rc1")
PORT = int(os.environ.get("PORT", "8765"))


def _worker_urls():
    """RECORDER_URLS (comma-separated list) wins; RECORDER_URL is one worker."""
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
TOKEN = ""
if os.environ.get("RECORDER_TOKEN_FILE"):
    try:
        with open(os.environ["RECORDER_TOKEN_FILE"]) as fh:
            TOKEN = fh.read().strip()
    except OSError:
        TOKEN = ""
TOKEN = TOKEN or os.getenv("RECORDER_TOKEN", os.getenv("RECORDER_API_TOKEN", ""))
ACCOUNTS = [a.strip() for a in os.environ.get("RECORDER_ACCOUNTS", "").split(",") if a.strip()]
MIN_POWER = int(os.environ.get("RECORDING_MIN_POWER_LEVEL", "50"))
DOMAIN = os.environ.get("DOMAIN", "")
LANG = os.environ.get("INSTALL_LANGUAGE", "ru")
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/out")
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
SYNAPSE_URL = os.environ.get("SYNAPSE_URL", "").rstrip("/")
SYNAPSE_FEDERATION_URL = os.environ.get("SYNAPSE_FEDERATION_URL", SYNAPSE_URL).rstrip("/")
CA = os.environ.get("TLS_CA_FILE", "")

SESSION = requests.Session()
app = Flask(__name__)
_lock = threading.Lock()
_jobs = {}              # room_id -> job dict
_worker_busy = {}       # worker url -> room_id
_reserved = {}         # worker url -> (room_id, reserved_at)
ACTIVE_STATES = ("recording", "stopping", "processing")
RESERVE_TTL = 900       # safety net, seconds
RESERVE_GRACE = 120     # how long a reservation outlives its job


def verify_tls():
    if CA and os.path.isfile(CA):
        return CA
    return True


# --------------------------------------------------------------------------
# caller identity: one-time OpenID token
# --------------------------------------------------------------------------
def identify():
    """OpenID proof (X-Recorder-Openid) -> Matrix user id, or (None, http code)."""
    proof = request.headers.get("X-Recorder-Openid", "")
    if not proof or os.getenv("OPENID_VERIFY", "on") != "on":
        return None, 401
    try:
        r = SESSION.get(SYNAPSE_FEDERATION_URL + "/_matrix/federation/v1/openid/userinfo",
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



# --------------------------------------------------------------------------
# service bot login: the password comes from a 0600 file only
# --------------------------------------------------------------------------
service_token = {}
_service_lock = threading.Lock()


def _bot_password(index):
    path = os.environ.get("RECORDER_BOT_PASSWORD_DIR", "/run/secrets")
    candidate = os.path.join(path, "bot-%d.password" % (index + 1))
    try:
        with open(candidate, encoding="utf-8") as fh:
            value = fh.read().rstrip("\r\n")
        if value:
            return value
    except OSError:
        pass
    return ""


def _service_login(index):
    """Service device token of bot #(index+1). One login per process for
    each bot; on 429 wait Retry-After/retry_after_ms and retry exactly ONCE
    (not in a loop: Synapse rate-limits repeated attempts)."""
    with _service_lock:
        cached = service_token.get(index)
        if cached:
            return cached
        if index >= len(ACCOUNTS) or not SYNAPSE_URL:
            return None
        password = _bot_password(index)
        if not password:
            return None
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


def authorize(room, account_index=0):
    """OpenID identity of the user plus room permission check.

    The permission check runs as the bot that got the recording job
    (account_index), not always bot #1. Only that bot joins the room:
    otherwise bot #1 becomes a member of every recorded room, obtains
    their E2EE keys, and its leave/invite during parallel recordings
    breaks the other room.
    """
    from urllib.parse import quote
    uid, code = identify()
    if not uid:
        return None, code
    try:
        for attempt in range(2):
            token = _service_login(account_index)
            if not token:
                return None, 503
            res = SESSION.post(SYNAPSE_URL + "/_matrix/client/v3/join/" + quote(room, safe=""),
                               headers={"Authorization": "Bearer " + token}, json={},
                               timeout=8, verify=verify_tls())
            if res.status_code == 401:
                _invalidate(account_index, token)
                if attempt == 0:
                    continue
                return None, 503
            if res.status_code == 403:
                # invite-only room and the bot was not invited: permissions unverifiable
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
    """(is_member, power_level) or None when it cannot be verified.

    This check is what protects /start. The button computes the power level
    locally for a nicer message, but that number comes from the browser and
    is trivially forged - it can never be the only barrier.
    None means "could not verify" and is treated as a denial.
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



# --------------------------------------------------------------------------
# workers: /health -> {status, active:[{room,...}]}; start/stop under token
# --------------------------------------------------------------------------
def worker_health(url, timeout=3):
    """Monolith worker: busy=true only while active is not empty."""
    try:
        r = SESSION.get(url + "/health", timeout=timeout, verify=verify_tls())
        if r.status_code == 200:
            data = r.json()
            active = data.get("active") or []
            return {"busy": bool(active),
                    "active_rooms": [j.get("room") for j in active if j.get("room")]}
    except requests.RequestException:
        pass
    return None


def worker_status(url, room_id, timeout=3):
    """POST /status {room} -> {room, recording} on a monolith worker."""
    try:
        r = SESSION.post(url + "/status", json={"room": room_id}, timeout=timeout,
                        verify=verify_tls(), headers=_worker_headers())
        if r.status_code == 200:
            return r.json()
    except requests.RequestException:
        pass
    return None


def _worker_headers():
    headers = {}
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
        headers["X-Recorder-Token"] = TOKEN
    return headers


def worker_post(url, path, payload=None, timeout=8):
    try:
        r = SESSION.post(url + path, json=payload or {}, timeout=timeout,
                         verify=verify_tls(), headers=_worker_headers())
        return r.status_code, (r.json() if r.content else {})
    except requests.RequestException as exc:
        return 0, {"error": str(exc)}


def pick_worker(room_id):
    """(url, health) of a free worker; the worker is RESERVED for this room.

    A worker /health reports busy=true only once Puppeteer actually joined
    the call - seconds later. Checking one flag let two concurrent starts
    pick the same worker, so selection is transactional here:
    _reserved[url] = (room_id, ts) is written while start() holds _lock, and
    a worker reserved for another room is skipped. Stale reservations are
    dropped once the job leaves the active states; RESERVE_TTL is a safety net.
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

    # 2. pick a worker with no busy flag and no foreign reservation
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

    url = free[0][0]
    _reserved[url] = (room_id, now)
    app.logger.info("pick_worker: room=%s -> %s (reserved)", room_id, url)
    return free[0]


def release_worker(url, room_id):
    """Release the pick_worker() reservation when start() gives up.

    For "bot not in the room" the reservation is kept ON PURPOSE: the button
    invites exactly the bot named by the 403 and the retry must land on
    the same worker. Any other failure releases the worker immediately,
    not on the grace timer.
    """
    with _lock:
        held = _reserved.get(url)
        if held and held[0] == room_id:
            _reserved.pop(url, None)


def worker_lost(url, room_id):
    """True when the worker answers /health but no longer runs this room.

    A crashed observer (exit=1) makes the worker drop the job from its
    active list immediately. A worker that does not answer at all returns
    False: a transient network blip must not clear a live job.
    """
    h = worker_health(url) if url else None
    if h is None:
        return False
    return room_id not in (h.get("active_rooms") or [])


def _reconcile_stale(job, url, room_id):
    """Clear an active job the worker no longer runs (observer exit=1).

    Live Ubuntu trace: the observer crashed, the worker dropped the job,
    but the controller kept state 'recording'/'processing' forever - the
    button showed a stuck 'Recording in progress' and stop() answered
    409 Conflict. Reconciliation clears the active state immediately;
    the publisher may still flip the job to 'finished' once the file
    appears in public. Callers hold _lock.
    """
    job["state"] = "stopped"
    job.setdefault("endedAt", int(time.time()))
    held = _reserved.get(url)
    if held and held[0] == room_id:
        _reserved.pop(url, None)
    if _worker_busy.get(url) == room_id:
        _worker_busy.pop(url, None)
    _write_meta(job)
    persist()
    app.logger.info("reconciled stale recording room=%s worker=%s", room_id, url)
    return {"ok": True, "state": "stopped", "status": "stopped",
            "file": job.get("file"), "note": "reconciled stale job"}


# --------------------------------------------------------------------------
# job state
# --------------------------------------------------------------------------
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


def _published(job):
    """The published file is visible to the controller: OUTPUT_DIR mounts public."""
    base = os.path.basename((job.get("file") or "").replace(".mp4", ""))
    if not base:
        return False
    return os.path.isfile(os.path.join(OUTPUT_DIR, base + "_web.mp4"))


def _write_meta(job):
    """Recording metadata into public: room_id, timestamps, initiator."""
    base = os.path.basename((job.get("file") or "").replace(".mp4", ""))
    if not base:
        return
    try:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        data = {"room_id": job.get("room"),
                "started_at": job.get("startedAt"),
                "ended_at": job.get("endedAt"),
                "started_by": job.get("startedBy")}
        tmp = os.path.join(OUTPUT_DIR, base + ".meta.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(OUTPUT_DIR, base + ".meta"))
    except OSError:
        pass


def _reconcile():
    """Intentionally a NOOP: LiveKit Egress is not used, the workers' /health
    already carries the truth. The hook is kept so that "no Egress
    synchronization" is not "fixed" back."""
    return None


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------
@app.get("/health")
@app.get("/api/health")
def health():
    """Liveness for Traefik plus an honest picture of the workers.

    Always 200 while the process lives, even when every worker is down: the
    button and acceptance distinguish "no controller" (502) from "controller
    alive, no recorder" (200 + worker_unavailable=true).
    """
    if request.path == "/health":
        return jsonify({"ok": True, "status": "ok"})
    workers, reasons = [], []
    for url in RECORDER_URLS:
        h = worker_health(url)
        if not h:
            reasons.append("worker %s: no answer on /health" % url)
        workers.append({"url": url, "ok": bool(h), "busy": (h or {}).get("busy"),
                        "active_rooms": (h or {}).get("active_rooms", [])})
    if not RECORDER_URLS:
        reasons.append("RECORDER_URLS/RECORDER_URL is empty; start/stop will fail")
    elif not any(w["ok"] for w in workers):
        reasons.append("no worker reachable from the controller network")
    try:
        r = SESSION.get(SYNAPSE_URL + "/_matrix/client/versions", timeout=3, verify=verify_tls())
        online = r.ok and bool(r.json().get("versions"))
    except (requests.RequestException, ValueError):
        online = False
    return jsonify({
        "auth_mode": "openid",
        "ok": True,
        "status": "ok",
        "ready": online and bool(TOKEN)
        and os.getenv("OPENID_VERIFY", "on") == "on"
        and bool(workers) and all(w["ok"] for w in workers),
        "synapse_online": online,
        "service": "recording-controller",
        "version": PLUGIN_VERSION,
        "domain": DOMAIN,
        "lang": LANG,
        "min_power_level": MIN_POWER,
        "worker_unavailable": not any(w["ok"] for w in workers),
        "workers": workers,
        "diagnostics": reasons,
        "active_jobs": sum(1 for j in _jobs.values() if j.get("state") in ACTIVE_STATES),
    })


@app.get("/api/version")
def version():
    return jsonify({"service": "recording-controller", "version": PLUGIN_VERSION,
                    "api": ["/api/health", "/api/version", "/api/config",
                            "/api/record/start", "/api/record/stop",
                            "/api/record/status"]})


@app.get("/api/config")
def config():
    return jsonify(bots=ACCOUNTS, minPowerLevel=MIN_POWER, lang=LANG,
                   auth_mode="openid")


def poll_job(room_id):
    """Current job state. The worker has answered, the publisher not yet:
    finished is assigned once the file appears in public."""
    job = _jobs.get(room_id)
    if not job:
        return {"state": "idle", "room": room_id}
    if job.get("state") in ("finished", "error"):
        return job
    if job.get("state") == "stopped":
        # A reconciled job may still be published a moment later by the
        # publisher: flip to finished once the file is visible in public.
        if _published(job):
            job["state"] = "finished"
            job.setdefault("endedAt", int(time.time()))
            _write_meta(job)
            persist()
        return job
    url = job.get("worker")
    if job.get("state") in ("recording", "stopping") and url:
        h = worker_health(url)
        if h is None:
            pass                            # worker unreachable: keep ownership
        elif room_id in (h.get("active_rooms") or []):
            pass                            # still recording / stopping
        elif _published(job):
            job["state"] = "finished"
            job.setdefault("endedAt", int(time.time()))
            _write_meta(job)
        else:
            # STALE-JOB RECONCILIATION: the worker no longer runs the job
            # (observer exit=1, crash or natural end) and nothing was
            # published. Clear the active state immediately - the status
            # reports recording: false and stop() can no longer answer
            # 409 forever - while the publisher may still finish the file.
            _reconcile_stale(job, url, room_id)
    elif job.get("state") == "processing":
        if _published(job):
            job["state"] = "finished"
    # A worker timeout is not proof of the end: ownership is preserved,
    # polling resumes on its own and a second start cannot double-record.
    persist()
    return job


_LEGACY_STATUS = {"recording": "active", "stopping": "active", "processing": "active",
                  "finished": "finished", "published": "finished",
                  "idle": "inactive", "error": "stopped", "stopped": "stopped"}


@app.get("/api/record/status")
def status():
    """Always answers with the state of the room that was asked about.

    Returns both state and status: the module reads status, the legacy button
    expected status from {active,inactive,finished,stopped}.
    """
    room_id = (request.args.get("room") or request.args.get("roomId")
               or request.args.get("room_id") or "")
    _reconcile()
    if not room_id:
        return jsonify({
            "ok": True, "state": "idle", "status": "inactive", "room": "",
            "recording": False,
            "rows": list(_jobs.values()),
            "active": [j for j in _jobs.values() if j.get("state") in ACTIVE_STATES],
        })
    with _lock:
        body = dict(poll_job(room_id))
    body["ok"] = True
    body["room"] = room_id
    state = body.setdefault("state", "idle")
    body.setdefault("status", _LEGACY_STATUS.get(state, "inactive"))
    body["recording"] = state in ("recording", "stopping")
    return jsonify(body)


@app.post("/api/record/start")
def start():
    data = request.get_json(silent=True) or {}
    room_id = data.get("roomId") or data.get("room_id") or data.get("room")
    if not room_id:
        return jsonify({"ok": False, "error": "roomId required"}), 400

    # Identity first: an unauthenticated caller learns nothing about the pool.
    caller, code = identify()
    if not caller:
        return jsonify(ok=False, error="openid identity required"), code

    with _lock:
        if room_id in _jobs:
            poll_job(room_id)
        existing = _jobs.get(room_id)
        if existing and existing.get("state") in ACTIVE_STATES:
            return jsonify({"ok": True, "state": existing["state"],
                            "status": _LEGACY_STATUS.get(existing["state"], "active"),
                            "note": "already active"}), 200

        url, _h = pick_worker(room_id)
        if not url:
            return jsonify({
                "ok": False, "error": "no idle recorder",
                "error_text": "all recorders are busy, try again later",
                "workers_busy": [u for u in RECORDER_URLS if (worker_health(u) or {}).get("busy")],
            }), 503

    # Permissions are checked by the bot of the selected worker (its position
    # in RECORDER_URLS), not always bot #1.
    account_index = RECORDER_URLS.index(url) if url in RECORDER_URLS else 0
    auth, code = authorize(room_id, account_index)
    if not auth:
        release_worker(url, room_id)
        return jsonify(ok=False, error="invalid identity or cannot verify room permissions"), code
    user_id, verdict = auth
    is_member, power = verdict
    if not is_member:
        # The reservation is NOT released: the button invites exactly this bot
        # and the retry must land on the same worker.
        return jsonify({"ok": False, "error": "not a room member",
                        "invite": ACCOUNTS[account_index],
                        "hint": "invite this recorder account into the room"}), 403
    if power < MIN_POWER:
        release_worker(url, room_id)
        return jsonify({"ok": False, "error": "power level too low",
                        "error_text": "You do not have permission to control recordings",
                        "required": MIN_POWER, "actual": power}), 403

    with _lock:
        existing = _jobs.get(room_id)
        if existing and existing.get("state") in ACTIVE_STATES:
            return jsonify({"ok": True, "state": existing["state"],
                            "status": _LEGACY_STATUS.get(existing["state"], "active"),
                            "note": "already active"}), 200
        code, body = worker_post(url, "/start", {"room": room_id})
        if code not in (200, 202):
            held = _reserved.get(url)
            if held and held[0] == room_id:
                _reserved.pop(url, None)
            return jsonify({"ok": False, "error": "worker rejected start",
                            "worker": url, "detail": body}), 502

        _worker_busy[url] = room_id
        _jobs[room_id] = {
            "room": room_id,
            "worker": url,
            "file": body.get("file"),
            "state": "recording",
            "startedAt": int(time.time()),
            "startedBy": user_id,
        }
        _write_meta(_jobs[room_id])
        persist()
        app.logger.info("recording started room=%s worker=%s", room_id, url)
        return jsonify({"ok": True, "state": "recording", "status": "active",
                        "worker": url, "file": body.get("file")}), 202


@app.post("/api/record/stop")
def stop():
    data = request.get_json(silent=True) or {}
    room_id = data.get("roomId") or data.get("room_id") or data.get("room")
    if not room_id:
        return jsonify({"ok": False, "error": "roomId required"}), 400

    caller, code = identify()
    if not caller:
        return jsonify(ok=False, error="openid identity required"), code
    with _lock:
        job = _jobs.get(room_id)
        owner = RECORDER_URLS.index(job.get("worker")) \
            if job and job.get("worker") in RECORDER_URLS else 0
    auth, code = authorize(room_id, owner)
    if not auth:
        return jsonify(ok=False, error="invalid identity or cannot verify room permissions"), code
    user_id, verdict = auth
    is_member, power = verdict
    if not is_member:
        return jsonify({"ok": False, "error": "not a room member"}), 403

    with _lock:
        job = _jobs.get(room_id)
        if not job:
            return jsonify({"ok": False, "error": "no active recording for this room"}), 404
        # The starter may stop it; anyone else needs the same power level
        # as required to start. Knowing the room id is not enough.
        if job.get("startedBy") not in (user_id, "") and power < MIN_POWER:
            return jsonify({"ok": False, "error": "power level too low",
                            "error_text": "You do not have permission to control recordings"}), 403
        url = job.get("worker")
        # STALE-JOB RECONCILIATION: if the worker no longer runs the job
        # (observer exit=1 / crash), or the job was already reconciled by
        # poll_job(), answer 200 'stopped' instead of 409/502 - the Stop
        # button must never stay stuck on "Recording in progress".
        if (job.get("state") in ("stopped", "processing")
                or worker_lost(url, room_id)):
            return jsonify(_reconcile_stale(job, url, room_id)), 200
        if job.get("state") not in ("recording", "stopping"):
            return jsonify(ok=False, error="job not active"), 409
        code, body = worker_post(url, "/stop", {"room": room_id})
        if code == 404:
            # The worker already lost the job (observer crash): the same
            # reconciliation instead of a 502 that leaves the button stuck.
            return jsonify(_reconcile_stale(job, url, room_id)), 200
        if code not in (200, 202):
            return jsonify({"ok": False, "error": "worker rejected stop",
                            "detail": body}), 502
        job["state"] = "stopping"
        job.setdefault("endedAt", int(time.time()))
        _write_meta(job)
        persist()
        app.logger.info("recording stopping room=%s worker=%s", room_id, url)
        return jsonify({"ok": True, "state": "stopping", "status": "active",
                        "file": job.get("file"),
                        "durationSeconds": body.get("durationSeconds")}), 202


@app.before_request
def _protect_controller():
    # The legacy route allowed bypassing recordings-auth.
    if request.path == "/files" or request.path.startswith("/files/"):
        from flask import abort
        abort(403)


# JSON errors: the button parses JSON and must never see werkzeug HTML.
import json as _json
from werkzeug.exceptions import HTTPException as _ControllerHTTPException


@app.errorhandler(_ControllerHTTPException)
def _controller_http_error(error):
    response = error.get_response()
    code = response.status_code
    messages = {
        400: "Bad request",
        401: "Session is invalid. Sign in to Element again",
        403: "You do not have permission to control recordings",
        404: "API resource not found",
        405: "Request method is not supported",
        503: "Could not verify permissions. Matrix is temporarily unavailable",
    }
    response.set_data(_json.dumps({
        "error": messages.get(code, error.name), "status": code,
    }, ensure_ascii=False))
    response.content_type = "application/json; charset=utf-8"
    response.headers["Cache-Control"] = "no-store"
    return response


load_state()

if __name__ == "__main__":
    app.logger.info("controller: %d workers, min power %d, auth=openid",
                    len(RECORDER_URLS), MIN_POWER)
    app.run(host="0.0.0.0", port=PORT, threaded=True)




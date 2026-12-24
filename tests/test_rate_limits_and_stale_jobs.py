"""Live Ubuntu stop-trace.log fixes: Synapse 429 on login + stuck Stop button.

Bug 1: every recording start (p63-observer.js) AND every stop (server.js
hangup cleanup) performed a fresh POST /_matrix/client/v3/login as
@recorder/@recpool_*, hit Synapse's default rc_login limit and died with
'ERROR Login failed: 429' (observer exit=1). Fixed on both sides:
  a) homeserver.yaml now ships generous rc_login/rc_message/rc_joins;
  b) the recorder retries the login with exponential backoff on 429 and
     reuses the token cached in /tmp/.matrix-token.json (validated via
     /account/whoami, refreshed on 401/403).

Bug 2: when the observer exited unexpectedly (exit=1) the controller kept
the room in an active state forever: status reported 'Recording in
progress' and stop answered 409 Conflict. Fixed: the controller/pool
reconcile the stale job as soon as the worker's /health shows the room
is no longer actively recording.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import answers as answers_mod
from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]
OBSERVER = ROOT / "src" / "recorder" / "p63-observer.js"
SERVER = ROOT / "src" / "recorder" / "server.js"
HAS_NODE = shutil.which("node") is not None


@pytest.fixture()
def install_engine():
    return load_module("install_engine_rates", "installer/install.py")


@pytest.fixture()
def pool_router():
    env = {
        "RECORDER_API_TOKEN": "tok",
        "POOL_WORKERS": json.dumps([
            {"name": "rec-worker-1", "url": "http://rec-worker-1:8788",
             "user_id": "@recbot1:example.org"},
            {"name": "rec-worker-2", "url": "http://rec-worker-2:8788",
             "user_id": "@recbot2:example.org"},
        ]),
    }
    return load_module("pool_router_under_test", "src/pool/pool-router.py", env)


def make_answers(install_engine, **overrides):
    values = dict(answers_mod.DEFAULTS)
    values.update(install_engine.OFFICIAL_IMAGE_DEFAULTS)
    values.update({"DOMAIN": "example.org", "SERVER_IP": "192.0.2.10",
                   "LIVEKIT_KEY": "k" * 40, "LIVEKIT_SECRET": "s" * 40,
                   "POSTGRES_PASSWORD": "pg", "INSTALL_LANGUAGE": "en"})
    values.update(overrides)
    return answers_mod.Answers(values)


# ------------------------------------------------ homeserver.yaml rate limits

def test_homeserver_has_generous_login_limits(install_engine, tmp_path,
                                              monkeypatch):
    """rc_login must allow the start+stop login burst of rapid test
    recordings; the Synapse defaults (burst 3) answered HTTP 429."""
    monkeypatch.setattr(install_engine.os, "chown",
                        lambda *a, **k: None, raising=False)
    install_engine.write_synapse_config(
        tmp_path, make_answers(install_engine), "example.org",
        {"registration": "r", "macaroon": "m", "form": "f",
         "recorder_api": "a"})
    cfg = json.loads((tmp_path / "data" / "synapse" /
                      "homeserver.yaml").read_text(encoding="utf-8"))
    rc_login = cfg["rc_login"]
    for key in ("address", "account"):
        assert rc_login[key]["per_second"] >= 5, \
            "rc_login." + key + " must allow >= 5 logins/s"
        assert rc_login[key]["burst_count"] >= 30
    assert rc_login["failed_attempts"]["burst_count"] >= 10
    assert cfg["rc_message"]["per_second"] >= 5, \
        "the bot's state events must not hit rc_message 429 either"
    for key in ("local", "remote"):
        assert key in cfg["rc_joins"], "rc_joins." + key + " is missing"


# ------------------------------------------- recorder: 429 retry + token cache

def test_observer_retries_429_and_caches_token():
    src = OBSERVER.read_text(encoding="utf-8")
    assert "/tmp/.matrix-token.json" in src, \
        "the observer must cache the Matrix token per worker container"
    assert "/_matrix/client/v3/account/whoami" in src, \
        "a cached token must be validated before reuse (fresh login on 401)"
    assert "retry_after_ms" in src, "429 bodies carry Synapse retry_after_ms"
    assert re.search(r"attempt\s*<=\s*5", src), \
        "login must retry several times on 429"
    assert "Math.pow" in src, "retry delay must grow exponentially"
    assert "Login failed: 429" in src


def test_server_hangup_login_retries_429_and_reuses_token():
    src = SERVER.read_text(encoding="utf-8")
    assert "/tmp/.matrix-token.json" in src, \
        "the stop path must reuse the observer's cached token"
    assert "/_matrix/client/v3/account/whoami" in src
    assert "retry_after_ms" in src
    assert re.search(r"attempt\s*<=\s*5", src)
    assert "Math.pow" in src


@pytest.mark.skipif(not HAS_NODE, reason="Node.js is not installed")
def test_observer_login_retry_and_cache_under_node():
    """Functional check of the extracted login helpers: two 429s are
    retried, the token is cached and the next login reuses it without a
    new /login POST."""
    src = OBSERVER.read_text(encoding="utf-8")
    parts = []
    for pattern in (r"function readCachedToken\(\) \{.*?\n\}",
                    r"function writeCachedToken\([^)]*\) \{.*?\n\}",
                    r"async function tokenStillValid\([^)]*\) \{.*?\n\}",
                    r"async function rawLogin\(\) \{.*?\n\}",
                    r"async function loginWithRetry\(\) \{.*?\n\}"):
        match = re.search(pattern, src, re.S)
        assert match, "login helper missing in p63-observer.js: " + pattern
        parts.append(match.group(0))
    script = (
        "let calls = 0;\n"
        "const responses = [\n"
        "  {status: 429, data: {errcode: 'M_LIMIT_EXCEEDED', retry_after_ms: 1}, headers: {}},\n"
        "  {status: 429, data: {retry_after_ms: 1}, headers: {}},\n"
        "  {status: 200, data: {access_token: 'TOK', user_id: '@rec:example.org', device_id: 'D1'}, headers: {}},\n"
        "];\n"
        "globalThis.fetch = async () => responses[Math.min(calls++, responses.length - 1)];\n"
        "const AbortSignal = {timeout: () => undefined};\n"
        "let stored = null;\n"
        "const fs = {\n"
        "  readFileSync: () => stored,\n"
        "  writeFileSync: (p, data) => { stored = data; },\n"
        "};\n"
        "const SYN = 'http://synapse:8008';\n"
        "const REC_USER = 'recorder';\n"
        "const REC_PASS = 'secret';\n"
        "const TOKEN_CACHE = '/tmp/.matrix-token.json';\n"
        "const console = {log: () => {}, error: () => {}};\n"
        "const sleep = () => Promise.resolve();\n"
        "const process = {env: {REC_DEVICE_ID: 'RECORDER001'}};\n"
        + "\n".join(parts) + "\n"
        "(async () => {\n"
        "  const first = await loginWithRetry();\n"
        "  const loginsAfterFirst = calls;\n"
        "  const second = await loginWithRetry();\n"
        "  process.stdout.write(JSON.stringify({\n"
        "    token: first.access_token, retries: loginsAfterFirst === 3,\n"
        "    reused: second.access_token === 'TOK' && calls === loginsAfterFirst + 1,\n"
        "    cached: JSON.parse(stored).token === 'TOK'\n"
        "  }));\n"
        "})().catch(e => { process.stdout.write('ERR ' + e.message); });\n"
    )
    result = subprocess.run(["node", "-e", script],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["token"] == "TOK"
    assert data["retries"], "two 429s must be retried, not fatal"
    assert data["reused"], "the second login must reuse the cached token"
    assert data["cached"], "the token must be written to the cache file"


# -------------------------------- controller: stale-job reconciliation

@pytest.fixture()
def stale_job(controller_app):
    room = "!live:example.org"
    controller_app._jobs.clear()
    controller_app._jobs[room] = {
        "room": room, "worker": "http://rec-worker-1:8788",
        "file": "/out/rec-1.mp4", "state": "recording",
        "startedAt": 1, "startedBy": "@boss:example.org"}
    controller_app._worker_busy.clear()
    controller_app._worker_busy["http://rec-worker-1:8788"] = room
    controller_app._reserved.clear()
    controller_app._reserved["http://rec-worker-1:8788"] = (room, 1)
    yield controller_app, room
    controller_app._jobs.clear()
    controller_app._worker_busy.clear()
    controller_app._reserved.clear()


def _auth_stubs(controller_app, monkeypatch):
    monkeypatch.setattr(controller_app, "identify",
                        lambda: ("@boss:example.org", 200))
    monkeypatch.setattr(controller_app, "authorize",
                        lambda room_id, index=0:
                        (("@boss:example.org", (True, 100)), 200))


def test_status_clears_stale_job_when_observer_exited(stale_job, monkeypatch):
    """observer exit=1: the worker dropped the job, the controller must not
    keep the room in an active state forever."""
    controller_app, room = stale_job
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: {"busy": False, "active_rooms": []})
    monkeypatch.setattr(controller_app, "_published", lambda job: False)
    with controller_app.app.test_client() as client:
        body = client.get("/api/record/status?room=" + room).get_json()
    assert body["state"] == "stopped"
    assert body["recording"] is False
    assert controller_app._jobs[room]["state"] == "stopped"
    assert controller_app._worker_busy.get("http://rec-worker-1:8788") is None
    assert "http://rec-worker-1:8788" not in controller_app._reserved


def test_status_keeps_live_job_while_worker_reports_it(stale_job, monkeypatch):
    controller_app, room = stale_job
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: {"busy": True, "active_rooms": [room]})
    with controller_app.app.test_client() as client:
        body = client.get("/api/record/status?room=" + room).get_json()
    assert body["state"] == "recording"
    assert body["recording"] is True


def test_status_keeps_job_when_worker_unreachable(stale_job, monkeypatch):
    """A worker timeout is not proof the recording ended: ownership is
    preserved so a concurrent start cannot double-record."""
    controller_app, room = stale_job
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: None)
    with controller_app.app.test_client() as client:
        body = client.get("/api/record/status?room=" + room).get_json()
    assert body["state"] == "recording"


def test_status_flips_reconciled_job_to_finished(stale_job, monkeypatch):
    """After reconciliation the publisher may still deliver the file: the
    reconciled 'stopped' job must flip to 'finished' once it is public."""
    controller_app, room = stale_job
    controller_app._jobs[room]["state"] = "stopped"
    monkeypatch.setattr(controller_app, "_published", lambda job: True)
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: {"busy": False, "active_rooms": []})
    with controller_app.app.test_client() as client:
        body = client.get("/api/record/status?room=" + room).get_json()
    assert body["state"] == "finished"


def test_stop_reconciles_when_worker_already_lost_the_job(stale_job,
                                                          monkeypatch):
    """The exact live bug: Stop returned 409/502 while the observer was
    already dead. It must reconcile and answer 200."""
    controller_app, room = stale_job
    _auth_stubs(controller_app, monkeypatch)
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: {"busy": False, "active_rooms": []})
    monkeypatch.setattr(controller_app, "worker_post",
                        lambda url, path, payload=None, timeout=8:
                        (0, {"error": "must not be called"}))
    with controller_app.app.test_client() as client:
        result = client.post("/api/record/stop", json={"room": room})
    body = result.get_json()
    assert result.status_code == 200
    assert body["state"] == "stopped"
    assert "reconciled" in body.get("note", "")
    assert controller_app._jobs[room]["state"] == "stopped"


def test_stop_reconciles_when_worker_answers_404(stale_job, monkeypatch):
    """The worker answered 'no recording for this room' (the observer
    crashed after the health probe): reconcile instead of 502."""
    controller_app, room = stale_job
    _auth_stubs(controller_app, monkeypatch)
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: {"busy": True, "active_rooms": [room]})
    monkeypatch.setattr(controller_app, "worker_post",
                        lambda url, path, payload=None, timeout=8:
                        (404, {"error": "no recording for this room"}))
    with controller_app.app.test_client() as client:
        result = client.post("/api/record/stop", json={"room": room})
    body = result.get_json()
    assert result.status_code == 200
    assert body["state"] == "stopped"
    assert "reconciled" in body.get("note", "")


def test_stop_still_stops_a_live_job(stale_job, monkeypatch):
    """The reconciliation must not swallow a genuine stop of a live job."""
    controller_app, room = stale_job
    _auth_stubs(controller_app, monkeypatch)
    monkeypatch.setattr(controller_app, "worker_health",
                        lambda url, timeout=3: {"busy": True, "active_rooms": [room]})
    monkeypatch.setattr(controller_app, "worker_post",
                        lambda url, path, payload=None, timeout=8:
                        (200, {"closed": True, "durationSeconds": 12}))
    with controller_app.app.test_client() as client:
        result = client.post("/api/record/stop", json={"room": room})
    body = result.get_json()
    assert result.status_code == 202
    assert body["state"] == "stopping"
    assert controller_app._jobs[room]["state"] == "stopping"


def test_reconciled_room_accepts_a_new_start(stale_job):
    """A reconciled room must not block start with 'already active'."""
    controller_app, room = stale_job
    controller_app._jobs[room]["state"] = "stopped"
    assert controller_app._jobs[room]["state"] not in controller_app.ACTIVE_STATES


# ------------------------------------------------ pool-router: dead observers

def test_live_active_drops_dead_observer_entries(pool_router):
    data = {"active": [{"room": "!a:example.org", "observerAlive": False},
                       {"room": "!b:example.org", "observerAlive": True},
                       {"room": "!c:example.org"}]}
    assert [j["room"] for j in pool_router.live_active(data)] == \
        ["!b:example.org", "!c:example.org"]


def test_room_owner_ignores_crashed_observer(pool_router):
    states = [
        ({"name": "rec-worker-1", "url": "http://rec-worker-1:8788"},
         {"status": "ok", "active": [{"room": "!a:example.org",
                                      "observerAlive": False}]}),
        ({"name": "rec-worker-2", "url": "http://rec-worker-2:8788"},
         {"status": "ok", "active": [{"room": "!a:example.org",
                                      "observerAlive": True}]}),
    ]
    owners = pool_router.room_owner(states, "!a:example.org")
    assert [w["name"] for w in owners] == ["rec-worker-2"], \
        "a dead observer must not count as an active owner"
    assert pool_router.room_owner(states, "!missing:example.org") == []


def test_reconcile_reservations_drops_dead_observer_reservation(pool_router):
    """A reservation for a room whose observer died is stale."""
    pool_router._reserved.clear()
    pool_router._reserved["http://rec-worker-1:8788"] = ("!a:example.org", 0)
    states = [({"name": "rec-worker-1", "url": "http://rec-worker-1:8788"},
               {"status": "ok", "active": [{"room": "!a:example.org",
                                            "observerAlive": False}]})]
    pool_router.reconcile_reservations(states, now=10_000)
    assert "http://rec-worker-1:8788" not in pool_router._reserved
    pool_router._reserved.clear()



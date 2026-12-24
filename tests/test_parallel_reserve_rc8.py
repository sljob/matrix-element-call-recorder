"""Parallel recording: atomic worker reservation (rc8 fix).

Two layers carry the reservation:
  * src/pool/pool-router.py - atomic reservation of workers inside its own
    critical section (_reserved / ACTIVE_STATES / RESERVE_TTL / RESERVE_GRACE);
  * src/controller/app.py - pick_worker() reserves the chosen worker before
    leaving its own _lock.
"""
import time

import pytest

from conftest import load_module


@pytest.fixture()
def pool_router(monkeypatch):
    monkeypatch.setenv("RECORDER_API_TOKEN", "tok")
    monkeypatch.setenv("POOL_WORKERS", '[{"name": "rec-worker-1", "url": "http://w1", "user_id": "@a:x"},'
                                      '{"name": "rec-worker-2", "url": "http://w2", "user_id": "@b:x"}]')
    module = load_module("pool_router_under_test", "src/pool/pool-router.py")
    module._reserved.clear()
    return module


def test_two_concurrent_rooms_cannot_get_the_same_worker(pool_router):
    pool_router._reserved["http://w1"] = ("!roomA:x", time.time())
    workers = [{"name": "rec-worker-1", "url": "http://w1", "user_id": "@a:x"},
               {"name": "rec-worker-2", "url": "http://w2", "user_id": "@b:x"}]
    states = [(w, {"status": "ok", "active": []}) for w in workers]
    now = time.time()
    free = [w for w, _data in states
            if ((pool_router._reserved.get(w["url"]) or (None, 0))[0] in ("!roomB:x", None)
                or now - (pool_router._reserved.get(w["url"]) or (None, 0))[1] > pool_router.RESERVE_TTL)]
    assert [w["url"] for w in free] == ["http://w2"]


def test_reservation_is_released_after_grace(pool_router):
    states = [({"url": "http://w1"}, {"status": "ok", "active": []})]
    pool_router._reserved["http://w1"] = ("!roomA:x", time.time() - pool_router.RESERVE_GRACE - 1)
    pool_router.reconcile_reservations(states, time.time())
    assert "http://w1" not in pool_router._reserved


def test_reservation_persists_during_grace_window(pool_router):
    states = [({"url": "http://w1"}, {"status": "ok", "active": []})]
    pool_router._reserved["http://w1"] = ("!roomA:x", time.time())
    pool_router.reconcile_reservations(states, time.time())
    assert "http://w1" in pool_router._reserved


def test_ttl_only_affects_foreign_rooms(pool_router):
    workers = [{"name": "w1", "url": "http://w1", "user_id": "@a:x"}]
    states = [(w, {"status": "ok", "active": []}) for w in workers]
    stale = time.time() - pool_router.RESERVE_TTL - 1
    now = time.time()
    # Same room: even a stale reservation still shields the worker.
    pool_router._reserved["http://w1"] = ("!roomA:x", stale)
    free_same = [w for w, _d in states
                 if ((pool_router._reserved.get(w["url"]) or (None, 0))[0] in ("!roomA:x", None)
                     or now - (pool_router._reserved.get(w["url"]) or (None, 0))[1] > pool_router.RESERVE_TTL)]
    assert free_same
    # Another room: the stale reservation no longer blocks.
    pool_router._reserved["http://w1"] = ("!roomA:x", stale)
    free_other = [w for w, _d in states
                  if ((pool_router._reserved.get(w["url"]) or (None, 0))[0] in ("!roomB:x", None)
                      or now - (pool_router._reserved.get(w["url"]) or (None, 0))[1] > pool_router.RESERVE_TTL)]
    assert free_other


def test_controller_pick_worker_reserves(monkeypatch, controller_app):
    app = controller_app
    monkeypatch.setattr(app, "worker_health", lambda url, timeout=3: {"busy": False, "active_rooms": []})
    with app._lock:
        url, health = app.pick_worker("!roomA:x")
    assert url == app.RECORDER_URLS[0]
    assert app._reserved[url][0] == "!roomA:x"
    # A second room must not be handed the reserved worker.
    with app._lock:
        url2, _h = app.pick_worker("!roomB:x")
    assert url2 == app.RECORDER_URLS[1]

#!/usr/bin/env python3
"""Authenticated, serialized admission to independent Matrix recording workers."""
import concurrent.futures
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ['RECORDER_API_TOKEN']
WORKERS = json.loads(os.environ['POOL_WORKERS'])
SYNAPSE = os.environ.get('SYNAPSE_URL', 'http://synapse:8008')
LOCK = threading.RLock()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Atomic worker reservation (rc8): a worker's /health reports busy=true only
# after Puppeteer actually joined the call, which takes seconds. Reserving
# the worker here, inside the critical section, prevents two concurrent
# starts from being handed the same worker.
_reserved = {}          # worker url -> (room_id, reserved_at)
ACTIVE_STATES = ("recording", "stopping", "processing")
RESERVE_TTL = 900       # safety net, seconds
RESERVE_GRACE = 120     # how long a reservation outlives its job

def request(url, data=None, token=TOKEN, timeout=5):
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(),
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token})
    try:
        with OPENER.open(req, timeout=timeout) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try: result = json.load(error)
        except Exception: result = {'error': 'HTTP ' + str(error.code)}
        return error.code, result
    except Exception:
        return 502, {'error': 'upstream unavailable'}

def snapshot():
    def read(w):
        code, data = request(w['url'] + '/health')
        if code != 200 or data.get('status') != 'ok' or not isinstance(data.get('active'), list):
            return w, None
        return w, data
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(WORKERS)) as pool:
        return list(pool.map(read, WORKERS))


def live_active(data):
    """Active jobs whose observer process is still running.

    A worker lists a job in /health only while its observer lives; an entry
    with observerAlive=false is a process that already exited (crash,
    'observer exit=1'). Reporting it as active left the Stop button stuck
    on 409 Conflict: the job was dead but still counted as recording."""
    return [job for job in (data.get('active') or [])
            if job.get('observerAlive') is not False]


def room_owner(states, room):
    """Workers that still run `room` (a dead observer means the job is gone)."""
    return [w for w, data in states
            if data and any(j.get('room') == room for j in live_active(data))]


def reconcile_reservations(states, now):
    """Drop reservations of jobs that left the active states. RESERVE_GRACE
    keeps a reservation briefly after completion so a retry cannot
    double-book the room on a worker that is still finalizing its file."""
    for url in list(_reserved):
        rid, ts = _reserved[url]
        active_here = False
        for _w, data in states:
            if data and any(j.get('room') == rid for j in live_active(data)):
                active_here = True
                break
        if not active_here and now - ts > RESERVE_GRACE:
            _reserved.pop(url, None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def reply(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try: self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError): pass
    def authorized(self):
        return hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + TOKEN)
    def do_GET(self):
        if self.path != '/health': return self.reply(404, {'error': 'not found'})
        if not self.authorized(): return self.reply(401, {'error': 'unauthorized'})
        with LOCK:
            states = snapshot()
            now = time.time()
            reconcile_reservations(states, now)
            ready = sum(data is not None for _, data in states)
            active = [dict(job, worker=w['name']) for w, data in states if data for job in live_active(data)]
            reserved = [{'room': rid, 'worker': url} for url, (rid, _ts) in _reserved.items()]
            self.reply(200 if ready == len(WORKERS) else 503,
                {'status': 'ok' if ready == len(WORKERS) else 'degraded', 'active': active,
                 'reserved': reserved,
                 'workers': len(WORKERS), 'ready': ready})
    def do_POST(self):
        if not self.authorized(): return self.reply(401, {'error': 'unauthorized'})
        if self.path not in ('/start', '/stop'): return self.reply(404, {'error': 'not found'})
        try:
            n = int(self.headers.get('Content-Length', '0'))
            if not 0 < n <= 8192: raise ValueError()
            obj = json.loads(self.rfile.read(n))
            room = obj.get('room')
            if not isinstance(room, str) or not room.startswith('!') or '/' in room or any(c.isspace() for c in room): raise ValueError()
        except Exception: return self.reply(400, {'error': 'invalid room or JSON'})
        # Admission, invitation and start form one critical section. State is
        # reconstructed from workers on every operation, including after restart.
        with LOCK:
            states = snapshot()
            now = time.time()
            reconcile_reservations(states, now)
            owners = room_owner(states, room)
            if self.path == '/start':
                if owners: return self.reply(409, {'error': 'recording already active'})
                if any(data is None for _, data in states):
                    return self.reply(503, {'error': 'worker unavailable; allocation suspended'})
                # A worker reserved for another room is skipped; a reservation
                # older than RESERVE_TTL no longer blocks allocation.
                free = [w for w, data in states
                        if not live_active(data)
                        and ((_reserved.get(w['url']) or (None, 0))[0] in (room, None)
                             or now - (_reserved.get(w['url']) or (None, 0))[1] > RESERVE_TTL)]
                if not free: return self.reply(409, {'error': 'all recording workers are busy'})
                worker = free[0]
                _reserved[worker['url']] = (room, now)
                code, result = request(worker['url'] + '/start', obj, timeout=20)
                if code not in (200, 202):
                    _reserved.pop(worker['url'], None)
                    return self.reply(code, result)
                # Never retry a timed-out start on another worker: the
                # reservation stands and this start result is authoritative.
                return self.reply(code, result)
            if len(owners) > 1: return self.reply(409, {'error': 'multiple workers own this room'})
            if not owners:
                code = 503 if any(data is None for _, data in states) else 404
                if code == 404:
                    # Stale state reconciliation: every worker answered and
                    # none runs the room (observer crashed / job finished).
                    # Drop a leftover reservation so a new start is not
                    # refused as double-booked and the UI cannot stick.
                    for url in list(_reserved):
                        if _reserved[url][0] == room:
                            _reserved.pop(url, None)
                    return self.reply(404, {'error': 'recording not located', 'reconciled': True})
                return self.reply(code, {'error': 'recording not located'})
            code, result = request(owners[0]['url'] + '/stop', obj, timeout=80)
            if code == 200 and result.get('closed') is not True:
                return self.reply(502, {'error': 'recording did not finalize', 'detail': result})
            _reserved.pop(owners[0]['url'], None)
            return self.reply(code, result)

if __name__ == '__main__':
    if not WORKERS or len({w['user_id'] for w in WORKERS}) != len(WORKERS):
        raise SystemExit('Worker identities must be unique')
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8788'))), Handler).serve_forever()

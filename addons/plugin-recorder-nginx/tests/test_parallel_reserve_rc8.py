"""rc8: параллельные записи в разных комнатах - поведение, а не наличие строк.

Условия стенда воспроизведены буквально: /health воркера ещё несколько секунд
после /start отвечает busy=false (браузер только входит в звонок), а проверка
прав идёт вне блокировки и занимает время. В rc7 при этом две комнаты получали
одного и того же воркера.
"""
import concurrent.futures
import importlib.util
import pathlib
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]


def controller(tmp_path, workers=("w1", "w2", "w3")):
    spec = importlib.util.spec_from_file_location(
        "rc8_controller", ROOT / "src/controller/app.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.STATE_FILE = str(tmp_path / "state")
    m._jobs = {}
    m._reserved = {}
    m._worker_busy = {}
    m.RECORDER_URLS = list(workers)
    m.ACCOUNTS = ["@bot%d:example" % (i + 1) for i in range(len(workers))]
    m.identify = lambda: ("@user:example", 200)
    m.worker_health = lambda url, timeout=3: {"busy": False, "profile": {"exists": True}}
    m.worker_status = lambda url, timeout=3: None
    return m


def post(m, action, room):
    with m.app.test_client() as client:
        r = client.post("/api/record/" + action, json={"roomId": room})
        return r.status_code, r.get_json()


def test_three_rooms_started_at_once_get_three_different_workers(tmp_path):
    m = controller(tmp_path)
    started = []
    guard = threading.Lock()
    barrier = threading.Barrier(3)

    def authorize(room, idx=0):
        time.sleep(0.2)                      # проверка прав вне блокировки
        return (("@user:example", (True, 100)), 200)

    def worker_post(url, path, payload):
        with guard:
            started.append((url, payload["roomId"]))
        return 202, {"file": payload["roomId"] + ".mp4"}

    m.authorize = authorize
    m.worker_post = worker_post

    def go(room):
        barrier.wait(timeout=5)
        return post(m, "start", room)

    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        results = list(pool.map(go, ["!a:x", "!b:x", "!c:x"]))

    assert [code for code, _ in results] == [202, 202, 202], results
    assert sorted(url for url, _ in started) == ["w1", "w2", "w3"], started
    assert len({body["worker"] for _, body in results}) == 3

    code, body = post(m, "start", "!d:x")    # четвёртая комната: воркеров нет
    assert code == 503 and body["error"] == "no idle recorder"


def test_sequential_starts_while_health_still_says_idle(tmp_path):
    m = controller(tmp_path, workers=("w1", "w2"))
    m.authorize = lambda room, idx=0: (("@user:example", (True, 100)), 200)
    m.worker_post = lambda url, path, payload: (202, {"file": payload["roomId"] + ".mp4"})
    first = post(m, "start", "!a:x")[1]["worker"]
    second = post(m, "start", "!b:x")[1]["worker"]
    assert {first, second} == {"w1", "w2"}
    code, body = post(m, "start", "!a:x")    # повторный старт той же комнаты
    assert code == 200 and body["note"] == "already active"


def test_refused_start_frees_the_worker_at_once(tmp_path):
    m = controller(tmp_path, workers=("w1",))
    m.worker_post = lambda url, path, payload: (202, {"file": "f.mp4"})
    m.authorize = lambda room, idx=0: (("@user:example", (True, 0)), 200)
    code, body = post(m, "start", "!low:x")
    assert code == 403 and body["error"] == "power level too low"
    assert m._reserved == {}
    m.authorize = lambda room, idx=0: (("@user:example", (True, 100)), 200)
    assert post(m, "start", "!ok:x")[0] == 202


def test_worker_reject_frees_the_worker(tmp_path):
    m = controller(tmp_path, workers=("w1",))
    m.authorize = lambda room, idx=0: (("@user:example", (True, 100)), 200)
    m.worker_post = lambda url, path, payload: (500, {"error": "boom"})
    assert post(m, "start", "!a:x")[0] == 502
    assert m._reserved == {}


def test_invite_retry_keeps_the_same_bot(tmp_path):
    m = controller(tmp_path)
    m.worker_post = lambda url, path, payload: (202, {"file": "f.mp4"})
    m.authorize = lambda room, idx=0: (("@user:example", (False, 0)), 200)
    code, body = post(m, "start", "!a:x")
    assert code == 403 and body["invite"] == "@bot1:example"
    # пока бота приглашают, другая комната не должна забрать этого воркера
    m.authorize = lambda room, idx=0: (("@user:example", (True, 100)), 200)
    assert post(m, "start", "!b:x")[1]["worker"] == "w2"
    assert post(m, "start", "!a:x")[1]["worker"] == "w1"

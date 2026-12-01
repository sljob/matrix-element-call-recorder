"""Regression tests for the parallel-recording fixes (3.4.1-rc4).

Each test maps to a defect found on the stand or in code review of rc3:
  * controller mounted only bot-1.password but logs in as the picked bot;
  * 403 "not a room member" carried no account to invite -> the button invited
    ALL bots into every room;
  * observer wrote p56-*.png / last-recording.txt / p56-result.json into the
    shared /output root -> parallel workers overwrote each other's evidence;
  * publisher walked non-room entries.
"""
import importlib.util
import pathlib
import re

import yaml

import answers
import plan
import stack

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _controller(tmp_path):
    file = ROOT / "src/controller/app.py"
    spec = importlib.util.spec_from_file_location("rc4_controller", file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.STATE_FILE = str(tmp_path / "state")
    m._jobs = {}
    m.RECORDER_URLS = ["w1", "w2", "w3"]
    m.ACCOUNTS = ["@a:example", "@b:example", "@c:example"]
    return m


def test_controller_mounts_every_bot_password(stack_fake, write_answers, tmp_path):
    a = answers.Answers.load(write_answers(
        f"DOMAIN=test.example\nPLUGIN_DIR={tmp_path}/p\nINSTALL_PROFILE=full\nRECORDER_PROFILE_MODE=new\n"
        "RECORDER_BOT_USERS=a,b,c\nRECORDER_BOT_COUNT=3\nRECORDER_BOT_PASSWORDS=s1,s2,s3\n"))
    p = plan.build(a, False)
    assert not p.blocked, p.blocked
    services = yaml.safe_load(stack.render(a, p, p["images"]))["services"]
    mounts = [v for v in services["rec-controller"]["volumes"] if "/bot-" in v]
    assert sorted(re.search(r"bot-(\d)\.password:/", v).group(1) for v in mounts) == ["1", "2", "3"]


def test_403_names_exactly_one_bot_to_invite(tmp_path, monkeypatch):
    m = _controller(tmp_path)
    m.identify = lambda: ("@caller:example", 200)
    m.authorize = lambda room, idx=0: (("@caller:example", (False, 0)), 200)
    m.worker_health = lambda url: {"busy": False}
    with m.app.test_client() as c:
        r = c.post("/api/record/start", json={"roomId": "!r:example"})
    assert r.status_code == 403, r.get_json()
    body = r.get_json()
    invite = body.get("invite")
    assert isinstance(invite, str) and invite.startswith("@") and invite.endswith(":example")
    assert invite in m.ACCOUNTS
    # exactly ONE account, never a list of all bots
    assert not isinstance(invite, list) and "," not in invite


def test_unauthenticated_start_is_401_before_pool(tmp_path):
    m = _controller(tmp_path)
    m.OPENID_VERIFY = "on"
    m.worker_health = lambda url: {"busy": False}
    with m.app.test_client() as c:
        r = c.post("/api/record/start", json={"roomId": "!r:example"})
    assert r.status_code == 401


def test_button_js_invites_single_bot_on_403():
    js = (ROOT / "src/ui/record-button.js").read_text(encoding="utf-8")
    assert "data.invite.startsWith('@')" in js
    assert "inviteOneBot(accessToken(), state.roomId, data.invite)" in js
    idx = (ROOT / "index.js").read_text(encoding="utf-8")
    assert "d.invite" in idx and "inviteBot(token, roomId, bot)" in idx
    # no loop inviting all bots
    for src in (js, idx):
        assert not re.search(r"bots\.(map|forEach)\(\s*async", src)


def test_observer_debug_files_are_per_recording():
    src = (ROOT / "vendor/p63-observer.js").read_text(encoding="utf-8")
    assert "const DBG = OUT_FILE ? path.dirname(OUT_FILE) : OUT;" in src
    for name in ("p56-01-call.png", "p56-02-before-rec.png", "last-recording.txt", "p56-result.json"):
        assert ("${DBG}/" + name) in src or ("DBG + '/" + name + "'") in src, name
        assert ("${OUT}/" + name) not in src, name
    assert "'/out/stop-trace.log'" not in src
    assert "DBG + '/stop-trace.log'" in src
    assert "import path from 'node:path';" in src


def test_publisher_skips_debug_dirs():
    src = (ROOT / "src/publisher/publish.py").read_text(encoding="utf-8")
    assert 'if room.startswith(\'.\') or room == \'_debug\':' in src

"""Fix 1: the recorder worker logs in with the password from the 0600 secret
file, not the 'PLACEHOLDER' fallback.

Live Ubuntu --install failed in p63-observer.js with
    Matrix HTTP 403: Invalid username or password
because REC_PASS was removed from the compose env in favour of
/run/secrets/bot-N.password (REC_PASS_FILE) and the observer kept reading the
old RECORDER_PASSWORD_FILE name / fell back to 'PLACEHOLDER'.

Pinned here:
  * p63-observer.js resolves REC_PASS -> REC_PASS_FILE -> RECORDER_PASSWORD_FILE
    (trimmed, never 'PLACEHOLDER');
  * server.js accepts REC_PASS_FILE as well (legacy alias kept);
  * build_compose() sets REC_PASS_FILE=/run/secrets/bot-N.password on every
    rec-worker-N service and never the plain password;
  * src/recorder/package.json carries "type": "module".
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
PKG = ROOT / "src" / "recorder" / "package.json"

HAS_NODE = shutil.which("node") is not None


@pytest.fixture()
def install_engine():
    return load_module("install_engine_p63", "installer/install.py")


def make_answers(install_engine, **overrides):
    values = dict(answers_mod.DEFAULTS)
    values.update(install_engine.OFFICIAL_IMAGE_DEFAULTS)
    values.update({
        "DOMAIN": "example.org",
        "SERVER_IP": "192.0.2.10",
        "LIVEKIT_KEY": "key",
        "LIVEKIT_SECRET": "secret",
        "POSTGRES_PASSWORD": "pg",
        "INSTALL_LANGUAGE": "en",
    })
    values.update(overrides)
    return answers_mod.Answers(values)


# --------------------------------------------------------------- static pins

def test_observer_reads_rec_pass_file_with_legacy_fallback():
    src = OBSERVER.read_text(encoding="utf-8")
    assert "process.env.REC_PASS_FILE || process.env.RECORDER_PASSWORD_FILE" in src, \
        "p63-observer.js must read REC_PASS_FILE (the env build_compose sets) " \
        "with RECORDER_PASSWORD_FILE as the legacy fallback"
    assert "PLACEHOLDER" not in src, \
        "the 'PLACEHOLDER' password fallback caused Matrix HTTP 403"
    # The env var still wins over the secret file.
    assert "if (process.env.REC_PASS) {" in src
    # The file content is trimmed (write_secret appends a newline).
    assert re.search(r"readFileSync\(passwordFile, 'utf8'\)\.trim\(\)", src)


def test_server_accepts_rec_pass_file_too():
    """The shim spawns the observer with its own env, so it must resolve the
    same env names the compose file provides."""
    src = SERVER.read_text(encoding="utf-8")
    assert "process.env.REC_PASS_FILE || process.env.RECORDER_PASSWORD_FILE" in src


def test_recorder_package_json_is_an_esm_package():
    pkg = json.loads(PKG.read_text(encoding="utf-8"))
    assert pkg["type"] == "module", "silences Node MODULE_TYPELESS_PACKAGE_JSON"
    main = ROOT / "src" / "recorder" / str(pkg.get("main", ""))
    assert main.is_file(), '"main" must point at a file inside src/recorder/'


# ---------------------------------------------------------- compose pinning

def test_compose_sets_rec_pass_file_on_every_worker(install_engine, tmp_path):
    a = make_answers(install_engine)
    compose = install_engine.build_compose(
        tmp_path, a, "example.org", 2,
        {"rec": 8788, "ec": 8090, "pub": 8899, "syn": 18008, "lk": 17880},
        [{"user": "recorder"}, {"user": "recpool2"}],
        {"recorder_api": "tok"})
    for i in (1, 2):
        env = compose["services"]["rec-worker-%d" % i]["environment"]
        assert env["REC_PASS_FILE"] == "/run/secrets/bot-%d.password" % i, \
            "rec-worker-%d must mount its own 0600 secret file" % i
        assert "RECORDER_PASSWORD_FILE" not in env
        assert "REC_PASS" not in env, "the plain password never travels as env"


# ------------------------------------------- functional check (needs Node.js)

def _observer_readpassword():
    return re.search(r"function readPassword\(\) \{.*?\n\}",
                     OBSERVER.read_text(encoding="utf-8"), re.S)


@pytest.mark.skipif(not HAS_NODE, reason="Node.js is not installed")
@pytest.mark.parametrize("env,file_body,missing,expected", [
    # REC_PASS env wins (trimmed).
    ({"REC_PASS": "  from-env \n"}, None, False, "from-env"),
    # The env var beats the secret file.
    ({"REC_PASS": "a", "REC_PASS_FILE": "/run/secrets/bot-1.password"},
     "bot-secret\n", False, "a"),
    # REC_PASS_FILE: the name build_compose() sets; content is trimmed.
    ({"REC_PASS_FILE": "/run/secrets/bot-1.password"},
     "  bot-secret\n", False, "bot-secret"),
    # The legacy RECORDER_PASSWORD_FILE alias keeps old deployments working.
    ({"RECORDER_PASSWORD_FILE": "/run/secrets/bot-1.password"},
     "legacy-secret\n", False, "legacy-secret"),
    # Neither present: empty, never the old 'PLACEHOLDER'.
    ({}, None, False, ""),
    # An unreadable file must not crash the worker.
    ({"REC_PASS_FILE": "/gone"}, None, True, ""),
])
def test_readpassword_resolution(env, file_body, missing, expected):
    func = _observer_readpassword()
    assert func, "readPassword() must stay a top-level function in p63-observer.js"
    if missing:
        fs_stub = ("const fs = { readFileSync: function () {"
                   "throw Object.assign(new Error('gone'), {code: 'ENOENT'}); } };")
    else:
        fs_stub = ("const fs = { readFileSync: function () {"
                   "return " + json.dumps(file_body) + "; } };")
    script = (
        "const out = (function () {\n"
        "  const process = { env: " + json.dumps(env) + " };\n"
        "  " + fs_stub + "\n"
        "  const console = { error: function () {} };\n"
        + func.group(0) + "\n"
        "  return readPassword();\n"
        "})();\n"
        "process.stdout.write(out);\n"
    )
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected

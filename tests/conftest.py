import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

for rel in ("installer", "src/portal", "src/recordings-auth", "src/controller"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)


def load_module(name, relpath, env=None):
    """Import a source file under a unique module name."""
    for key, value in (env or {}).items():
        os.environ[key] = value
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def controller_app(monkeypatch):
    env = {
        "RECORDER_URLS": "http://rec-worker-1:8788,http://rec-worker-2:8788",
        "RECORDER_ACCOUNTS": "@recbot1:example.org,@recbot2:example.org",
        "RECORDER_TOKEN": "tok",
        "SYNAPSE_URL": "http://synapse:8008",
        "OPENID_VERIFY": "on",
        "STATE_FILE": "/tmp/rec-state-test.json",
        "OUTPUT_DIR": "/tmp/rec-out-test",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    module = load_module("controller_app_under_test", "src/controller/app.py")
    return module


@pytest.fixture()
def portal_app(monkeypatch, tmp_path):
    env = {
        "PUBLIC_DIR": str(tmp_path / "public"),
        "SYNAPSE_URL": "http://synapse:8008",
        "SYNAPSE_FEDERATION_URL": "http://synapse:8008",
        "DOMAIN": "example.org",
        "INSTALL_LANGUAGE": "en",
        "RECORDER_ACCOUNTS": "@recbot1:example.org",
        "PORTAL_COOKIE_SECURE": "false",
        # The real deployment keeps the cookie scoped to /recordings (the
        # public URL prefix); tests use the root path so the test client
        # round-trips the cookie.
        "PORTAL_COOKIE_PATH": "/",
        "RECORDINGS_LOCALE_DIR": str(tmp_path / "locales"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    module = load_module("portal_app_under_test", "src/recordings-auth/app.py")
    return module

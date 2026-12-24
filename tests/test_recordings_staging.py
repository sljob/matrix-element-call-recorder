"""The `recordings` image must contain recordings_page.py.

Live Ubuntu --install crashed the recordings container with
    ModuleNotFoundError: No module named 'recordings_page'
because src/recordings-auth/app.py imports recordings_page, but the module
lived only in src/portal/, outside the src/recordings-auth build context,
and the Dockerfile never copied it into /app.
"""
import re
import types
from pathlib import Path

import pytest

import answers as answers_mod
from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def install_engine():
    return load_module("install_engine_staging", "installer/install.py")


def make_answers(install_engine):
    values = dict(answers_mod.DEFAULTS)
    values.update(install_engine.OFFICIAL_IMAGE_DEFAULTS)
    values.update({
        "DOMAIN": "example.org",
        "SERVER_IP": "192.0.2.10",
        "LIVEKIT_KEY": "k" * 40,
        "LIVEKIT_SECRET": "s" * 40,
        "POSTGRES_PASSWORD": "pg",
        "INSTALL_LANGUAGE": "en",
    })
    return answers_mod.Answers(values)


def run_deploy(install_engine, tmp_path, monkeypatch):
    """deploy() with all Docker/system side effects mocked out.
    Returns (root, captured jwrite calls)."""
    prepared_tls = {"TLS_CERT_FILE": b"-----BEGIN CERTIFICATE-----\nleaf\n",
                    "TLS_KEY_FILE": b"-----BEGIN PRIVATE KEY-----\nkey\n",
                    "CA_CERT_FILE": b"-----BEGIN CERTIFICATE-----\nca\n"}
    certs = {key: tmp_path / (key.lower() + ".pem")
             for key in ("TLS_CERT_FILE", "TLS_KEY_FILE", "CA_CERT_FILE")}
    for key, path in certs.items():
        path.write_bytes(prepared_tls[key])

    commands = []
    captured = []
    monkeypatch.setattr(install_engine, "run",
                        lambda cmd, **kwargs: commands.append(cmd))
    monkeypatch.setattr(install_engine, "output", lambda cmd: "999")
    monkeypatch.setattr(install_engine, "wait_for", lambda *args, **kwargs: None)
    monkeypatch.setattr(install_engine, "register_users",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(install_engine, "write",
                        lambda path, text, mode=0o600: None)
    real_jwrite = install_engine.jwrite

    def capture_jwrite(path, data, mode=0o600):
        if str(path).endswith("compose.json"):
            captured.append(data)
        return real_jwrite(path, data, mode)

    monkeypatch.setattr(install_engine, "jwrite", capture_jwrite)
    monkeypatch.setattr(install_engine.os, "chown",
                        lambda *args, **kwargs: None, raising=False)
    monkeypatch.setattr(
        install_engine.subprocess, "run",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=0))

    root = tmp_path / "install"
    install_engine.deploy(
        root, make_answers(install_engine), "example.org", 2,
        {"rec": 8788, "ec": 8090, "pub": 8899, "syn": 18008, "lk": 17880},
        certs, prepared_tls)
    build_cmds = [cmd for cmd in commands
                  if cmd[:2] == ["docker", "compose"] and "build" in cmd]
    assert build_cmds, "deploy() never invoked docker compose build"
    return root, captured


def test_deploy_stages_recordings_page_into_recordings_context(
        install_engine, tmp_path, monkeypatch):
    root, _captured = run_deploy(install_engine, tmp_path, monkeypatch)
    staged = root / "src" / "recordings-auth" / "recordings_page.py"
    assert staged.is_file(), \
        ("build context src/recordings-auth lacks recordings_page.py; the "
         "recordings container dies with ModuleNotFoundError")
    original = (install_engine.SOURCE_ROOT / "src" / "portal" / "recordings_page.py")
    assert staged.read_bytes() == original.read_bytes(), \
        "the staged module must be the portal renderer, byte for byte"


def test_deploy_stages_recordings_page_for_publisher_too(
        install_engine, tmp_path, monkeypatch):
    root, _captured = run_deploy(install_engine, tmp_path, monkeypatch)
    staged = root / "src" / "publisher" / "recordings_page.py"
    assert staged.is_file()
    assert staged.read_bytes() == \
        (install_engine.SOURCE_ROOT / "src" / "portal" / "recordings_page.py").read_bytes()


def test_recordings_dockerfile_copies_recordings_page():
    """/app must receive recordings_page.py next to app.py."""
    dockerfile = (ROOT / "src" / "recordings-auth" / "Dockerfile").read_text(
        encoding="utf-8")
    copy = re.search(r"(?im)^COPY\s+(?:\[)?[^\n]*recordings_page\.py[^\n]*$",
                     dockerfile)
    assert copy, "src/recordings-auth/Dockerfile must COPY recordings_page.py"
    assert "/app" in copy.group(0), \
        "recordings_page.py must land inside /app, where app.py imports it"


def test_recordings_compose_service_builds_from_the_staged_context(
        install_engine, tmp_path, monkeypatch):
    """The compose service must build from src/recordings-auth, so the
    staged file is part of the build context docker actually sees."""
    root, captured = run_deploy(install_engine, tmp_path, monkeypatch)
    assert captured, "deploy() never wrote compose.json"
    service = captured[0]["services"]["recordings"]
    context = service["build"]["context"].replace("\\", "/")
    assert context.endswith("src/recordings-auth"), context
    staged = root / "src" / "recordings-auth" / "recordings_page.py"
    assert staged.is_file()

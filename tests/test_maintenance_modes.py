"""Fix 6 (+ fix 1 regression): local maintenance after a standalone bootstrap.

--install copies install.sh, installer/, locales/, tools/, VERSION and
answers.example into <INSTALL_DIR>/ so the maintenance modes
(--verify/--doctor/--uninstall/--save-images/--import-secrets) work without
the repository; install.sh discovers <INSTALL_DIR>/installer/install.py when
the engine is not next to the script. copy_source() itself must accept str
roots (the live `TypeError: unsupported operand type(s) for /: 'str' and
'str'`) and copy directories recursively. The element-modules tree is chmod
0755/0644 so a restrictive umask (027/077) cannot 403 the module.
"""
import os
import types
from pathlib import Path

import pytest

import answers as answers_mod
from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def install_engine():
    return load_module("install_engine_maint", "installer/install.py")


def test_copy_source_accepts_a_string_root(install_engine, tmp_path):
    """The live failure: TypeError: unsupported operand type(s) for /:
    'str' and 'str' in copy_source()."""
    dst = install_engine.copy_source("VERSION", str(tmp_path))
    assert Path(dst).is_file()
    assert (tmp_path / "VERSION").read_text(encoding="utf-8") == \
        (install_engine.SOURCE_ROOT / "VERSION").read_text(encoding="utf-8")


def test_copy_source_copies_directories_recursively(
        install_engine, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tools" / "sub").mkdir(parents=True)
    (repo / "tools" / "a.py").write_text("A", encoding="utf-8")
    (repo / "tools" / "sub" / "b.sh").write_text("B", encoding="utf-8")
    (repo / "tools" / "__pycache__").mkdir()
    (repo / "tools" / "__pycache__" / "junk.pyc").write_bytes(b"J")
    monkeypatch.setattr(install_engine, "SOURCE_ROOT", repo)
    dst = install_engine.copy_source("tools", str(tmp_path / "install"))
    assert (Path(dst) / "a.py").is_file()
    assert (Path(dst) / "sub" / "b.sh").is_file()
    assert not (Path(dst) / "__pycache__").exists(), \
        "no bytecode junk inside a maintenance copy"


def _run_deploy(install_engine, tmp_path, monkeypatch):
    """deploy() with every external effect mocked out (staging-test pattern)."""
    prepared_tls = {"TLS_CERT_FILE": b"-----BEGIN CERTIFICATE-----\nleaf\n",
                    "TLS_KEY_FILE": b"-----BEGIN PRIVATE KEY-----\nkey\n",
                    "CA_CERT_FILE": b"-----BEGIN CERTIFICATE-----\nca\n"}
    certs = {key: tmp_path / (key.lower() + ".pem")
             for key in ("TLS_CERT_FILE", "TLS_KEY_FILE", "CA_CERT_FILE")}
    for key, path in certs.items():
        path.write_bytes(prepared_tls[key])
    commands = []
    monkeypatch.setattr(install_engine, "run",
                        lambda cmd, **kwargs: commands.append(cmd))
    monkeypatch.setattr(install_engine, "output", lambda cmd: "999")
    monkeypatch.setattr(install_engine, "wait_for", lambda *a, **k: None)
    monkeypatch.setattr(install_engine, "register_users", lambda *a, **k: None)
    monkeypatch.setattr(install_engine, "write",
                        lambda path, text, mode=0o600: None)
    monkeypatch.setattr(install_engine.os, "chown",
                        lambda *a, **k: None, raising=False)
    monkeypatch.setattr(install_engine.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=0))
    values = dict(answers_mod.DEFAULTS)
    values.update(install_engine.OFFICIAL_IMAGE_DEFAULTS)
    values.update({"DOMAIN": "example.org", "SERVER_IP": "192.0.2.10",
                   "LIVEKIT_KEY": "k" * 40, "LIVEKIT_SECRET": "s" * 40,
                   "POSTGRES_PASSWORD": "pg", "INSTALL_LANGUAGE": "en"})
    root = tmp_path / "install"
    install_engine.deploy(root, answers_mod.Answers(values), "example.org", 2,
                          {"rec": 8788, "ec": 8090, "pub": 8899,
                           "syn": 18008, "lk": 17880},
                          certs, prepared_tls)
    assert any(cmd[:2] == ["docker", "compose"] and "build" in cmd
               for cmd in commands), "deploy() never invoked docker compose build"
    return root


def test_deploy_copies_the_maintenance_fileset(
        install_engine, tmp_path, monkeypatch):
    root = _run_deploy(install_engine, tmp_path, monkeypatch)
    for rel in ("install.sh", "VERSION", "answers.example",
                "installer/install.py", "installer/answers.py",
                "installer/sources.json",
                "locales/ru.json", "locales/en.json",
                "tools/update-source-manifest.py", "tools/validate-sources.py"):
        assert (root / rel).is_file(), "maintenance copy missing: " + rel


def test_install_sh_discovers_the_engine_when_not_co_located():
    src = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'ENGINE="$HERE/installer/install.py"' in src, \
        "the co-located engine is always tried first"
    assert "sed -n 's/^INSTALL_DIR=//p'" in src, \
        "INSTALL_DIR is read from the answers file"
    assert "/opt/element-stack/installer/install.py" in src, \
        "the documented default location is the final fallback"


def test_stage_element_module_chmods_dirs_and_files(install_engine, tmp_path):
    """403 on /modules/recorder/index.js under umask 027/077: the module tree
    must end up 0755/0644 no matter which umask the installer runs under."""
    root = tmp_path / "install"
    install_engine.stage_element_module(
        root, answers_mod.Answers({"DOMAIN": "example.org"}))
    assert (root / "element-modules" / "recorder" / "index.js").is_file()
    if os.name == "posix":  # mode bits are a production (Linux) contract
        assert (root / "element-modules").stat().st_mode & 0o777 == 0o755
        assert (root / "element-modules" / "recorder").stat().st_mode & 0o777 == 0o755
        assert (root / "element-modules" / "recorder" / "locales").stat().st_mode & 0o777 == 0o755
        js = root / "element-modules" / "recorder" / "index.js"
        assert js.stat().st_mode & 0o777 == 0o644

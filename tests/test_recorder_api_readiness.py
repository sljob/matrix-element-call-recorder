"""Fix 4: --install must not give up with 'Readiness timeout: Recorder API'.

The old probe polled the loopback recorder port with a 5s HTTP timeout and
timed out while Traefik was still starting. Readiness is now checked the way
users reach the stack: https://<DOMAIN>/recording/api/health via curl
--resolve <DOMAIN>:443:127.0.0.1 --cacert <INSTALL_DIR>/certs/ca.crt (the
staged copy of prepared_tls['CA_CERT_FILE']), inside a 90 second window.
"""
import types
from pathlib import Path

import pytest

from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def install_engine():
    return load_module("install_engine_ready", "installer/install.py")


def test_https_ok_pins_domain_to_loopback_and_uses_the_site_ca(
        install_engine, tmp_path, monkeypatch):
    captured = []

    def fake_run(cmd, **kwargs):
        captured.append(cmd)
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(install_engine.subprocess, "run", fake_run)
    assert install_engine.https_ok(tmp_path, "example.org",
                                   "/recording/api/health", 15)
    cmd = [str(part) for part in captured[0]]
    joined = " ".join(cmd)
    assert "--resolve" in cmd and "example.org:443:127.0.0.1" in cmd
    cacert = cmd[cmd.index("--cacert") + 1].replace("\\", "/")
    assert cacert.endswith("certs/ca.crt"), \
        "the probe must verify the site CA staged by write_configs()"
    assert "--max-time" in cmd and cmd[cmd.index("--max-time") + 1] == "15"
    assert "https://example.org/recording/api/health" in joined


def test_deploy_probes_the_public_health_route_with_a_90s_window():
    src = (ROOT / "installer" / "install.py").read_text(encoding="utf-8")
    start = src.index('wait_for("Recorder API"')
    probe = src[start:start + 400]
    assert "/recording/api/health" in probe, \
        "readiness must be probed through the public HTTPS route"
    assert "https_ok" in probe, \
        "the probe must go through https_ok (--resolve + --cacert)"
    assert "90)" in probe, "the readiness window must be 90 seconds"
    assert "127.0.0.1" not in probe, \
        "the plain loopback probe that timed out too early is gone"

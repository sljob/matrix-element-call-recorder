"""--check must validate TLS certificates, not only --install.

Live finding: --check accepted a self-signed / hostname-mismatched
certificate because normalize_tls() ran only in --install. These tests pin
the wiring: the --check path invokes the OpenSSL-based normalization (which
verifies chain, hostname, expiry and private key match in a read-only temp
directory).
"""
import pytest

from conftest import load_module


@pytest.fixture()
def install_engine(tmp_path, monkeypatch):
    module = load_module("install_engine_check", "installer/install.py")
    # isolate umask/answer side effects is not needed; only record calls.
    return module


def write_answers(tmp_path, text="DOMAIN=example.org\nSERVER_IP=192.0.2.10\n"):
    path = tmp_path / "answers.conf"
    path.write_text(text, encoding="utf-8")
    return path


def test_check_mode_runs_tls_normalization(install_engine, tmp_path, monkeypatch):
    calls = []

    def fake_normalize_tls(certs, domain):
        calls.append(("normalize_tls", dict(certs), domain))
        return {"TLS_CERT_FILE": b"c", "TLS_KEY_FILE": b"k", "CA_CERT_FILE": b"a"}

    def fake_validate_common(a, answers_path, check_ports=True):
        root = tmp_path / "root"
        certs = {"TLS_CERT_FILE": tmp_path / "c.pem",
                 "TLS_KEY_FILE": tmp_path / "k.pem",
                 "CA_CERT_FILE": tmp_path / "a.crt"}
        return root, certs, "example.org", 2, {"rec": 8788}, "https://example.org"

    monkeypatch.setattr(install_engine, "normalize_tls", fake_normalize_tls)
    monkeypatch.setattr(install_engine, "validate_common", fake_validate_common)

    answers = write_answers(tmp_path)
    with pytest.raises(SystemExit) as err:
        install_engine.main(["install.py", "--check", str(answers)])
    assert err.value.code in (0, None)  # SystemExit(0) on success

    assert calls and calls[0][0] == "normalize_tls"
    assert calls[0][2] == "example.org"


def test_check_mode_fails_on_unknown_answers_key(install_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(install_engine, "normalize_tls", lambda *a, **k: {})
    monkeypatch.setattr(install_engine, "validate_common", lambda *a, **k: (None, {}, "", 2, {}, ""))
    answers = write_answers(tmp_path, "DOMAIN=example.org\nADMIN_USERZ=admin\n")
    with pytest.raises(SystemExit) as err:
        install_engine.main(["install.py", "--check", str(answers)])
    assert "ADMIN_USERZ" in str(err.value)


def test_install_mode_keeps_tls_normalization_too(install_engine, tmp_path, monkeypatch):
    """Both --check and --install must normalize TLS (regression guard)."""
    calls = []

    def fake_normalize_tls(certs, domain):
        calls.append(domain)
        return {}

    monkeypatch.setattr(install_engine, "normalize_tls", fake_normalize_tls)
    monkeypatch.setattr(install_engine, "validate_common", lambda *a, **k: (tmp_path, {}, "example.org", 2, {}, "https://example.org"))
    monkeypatch.setattr(install_engine, "deploy", lambda *a, **k: tmp_path / "compose.json")
    monkeypatch.setattr(install_engine, "save_marker", lambda *a, **k: None)
    monkeypatch.setattr(install_engine, "verify", lambda *a, **k: None)
    monkeypatch.setattr(install_engine, "check_install_marker", lambda *a, **k: None)

    answers = write_answers(tmp_path)
    with pytest.raises(SystemExit) as err:
        install_engine.main(["install.py", "--install", str(answers)])
    assert err.value.code in (0, None)
    assert calls == ["example.org"]

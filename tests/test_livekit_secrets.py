"""LiveKit credentials and TURN domain (live Ubuntu --install regression).

jwt and livekit crashed on Ubuntu with
    LIVEKIT_KEY* / LIVEKIT_SECRET* and LIVEKIT_URL must be set
    secret is too short ... {"apiKey": ""}
    TURN domain is not correct
because empty answers values travelled straight into compose.json and
livekit.yaml, and a single-label DOMAIN (a local hostname like `meet`) is
not a valid LiveKit TURN domain.
"""
import json

import pytest

import answers as answers_mod
from conftest import load_module


@pytest.fixture()
def install_engine():
    return load_module("install_engine_livekit", "installer/install.py")


def make_answers(install_engine, **overrides):
    values = dict(answers_mod.DEFAULTS)
    values.update(install_engine.OFFICIAL_IMAGE_DEFAULTS)
    values.update({
        "DOMAIN": "example.org",
        "SERVER_IP": "192.0.2.10",
        "INSTALL_LANGUAGE": "en",
        "POSTGRES_PASSWORD": "pg",
    })
    values.update(overrides)
    return answers_mod.Answers(values)


def prepared_tls():
    return {"TLS_CERT_FILE": b"-----BEGIN CERTIFICATE-----\nleaf\n",
            "TLS_KEY_FILE": b"-----BEGIN PRIVATE KEY-----\nkey\n",
            "CA_CERT_FILE": b"-----BEGIN CERTIFICATE-----\nca\n"}


def test_generated_livekit_credentials_are_strong(install_engine, tmp_path):
    """Empty answers keys must produce a non-empty key and a >=32-char secret."""
    a = make_answers(install_engine, LIVEKIT_KEY="", LIVEKIT_SECRET="")
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    key, secret = a.raw("LIVEKIT_KEY"), a.raw("LIVEKIT_SECRET")
    assert key and secret, "generated credentials must not be empty"
    assert len(key) >= 32 and len(secret) >= 32
    stored = json.loads(
        (root / "config" / "generated-secrets.json").read_text(encoding="utf-8"))
    assert stored["livekit_key"] == key and stored["livekit_secret"] == secret


def test_generated_credentials_survive_an_update_run(install_engine, tmp_path):
    """A re-install must keep the same pair, not rotate it out of sync."""
    root = tmp_path / "install"
    first = make_answers(install_engine, LIVEKIT_KEY="", LIVEKIT_SECRET="")
    install_engine.prepare_secrets(root, first, 2, "example.org")
    second = make_answers(install_engine, LIVEKIT_KEY="", LIVEKIT_SECRET="")
    install_engine.prepare_secrets(root, second, 2, "example.org")
    assert second.raw("LIVEKIT_KEY") == first.raw("LIVEKIT_KEY")
    assert second.raw("LIVEKIT_SECRET") == first.raw("LIVEKIT_SECRET")


def test_explicit_answers_pair_is_kept(install_engine, tmp_path):
    a = make_answers(install_engine, LIVEKIT_KEY="k" * 40, LIVEKIT_SECRET="s" * 40)
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    assert a.raw("LIVEKIT_KEY") == "k" * 40
    assert a.raw("LIVEKIT_SECRET") == "s" * 40


def test_half_provided_livekit_pair_is_rejected(install_engine, tmp_path):
    a = make_answers(install_engine, LIVEKIT_KEY="only-the-key")
    with pytest.raises(SystemExit) as err:
        install_engine.prepare_secrets(tmp_path / "install", a, 2, "example.org")
    assert "LIVEKIT_KEY and LIVEKIT_SECRET" in str(err.value)


def test_jwt_service_gets_non_empty_livekit_env(install_engine, tmp_path):
    a = make_answers(install_engine, LIVEKIT_KEY="", LIVEKIT_SECRET="")
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    compose = install_engine.build_compose(
        root, a, "example.org", 2,
        {"rec": 8788, "ec": 8090, "pub": 8899, "syn": 18008, "lk": 17880},
        [{"user": "recorder"}, {"user": "recpool2"}],
        {"recorder_api": "tok"})
    env = compose["services"]["jwt"]["environment"]
    assert env["LIVEKIT_KEY"] == a.raw("LIVEKIT_KEY")
    assert env["LIVEKIT_SECRET"] == a.raw("LIVEKIT_SECRET")
    assert env["LIVEKIT_KEY"] and env["LIVEKIT_SECRET"]
    assert env["LIVEKIT_URL"] == "wss://example.org/livekit-server"


def test_livekit_yaml_keys_match_jwt_and_are_non_empty(install_engine, tmp_path):
    a = make_answers(install_engine, LIVEKIT_KEY="", LIVEKIT_SECRET="")
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    compose = install_engine.build_compose(
        root, a, "example.org", 2,
        {"rec": 8788, "ec": 8090, "pub": 8899, "syn": 18008, "lk": 17880},
        [{"user": "recorder"}, {"user": "recpool2"}],
        {"recorder_api": "tok"})
    install_engine.write_configs(root, a, "example.org", 2, {}, prepared_tls())
    livekit = json.loads(
        (root / "config" / "livekit.yaml").read_text(encoding="utf-8"))
    keys = livekit["keys"]
    assert list(keys) and all(keys.values()), "livekit.yaml must carry a real pair"
    jwt_env = compose["services"]["jwt"]["environment"]
    assert list(keys)[0] == jwt_env["LIVEKIT_KEY"]
    assert keys[jwt_env["LIVEKIT_KEY"]] == jwt_env["LIVEKIT_SECRET"]


def test_turn_domain_helper(install_engine):
    assert install_engine.turn_domain("meet.example.org", "192.0.2.10") == \
        "meet.example.org"
    assert install_engine.turn_domain("meet", "192.0.2.10") == "192.0.2.10"


def test_livekit_yaml_turn_domain_for_local_hostname(install_engine, tmp_path):
    """A single-label DOMAIN must not reach livekit.yaml as the TURN domain."""
    a = make_answers(install_engine)
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    install_engine.write_configs(root, a, "meet", 2, {}, prepared_tls())
    livekit = json.loads(
        (root / "config" / "livekit.yaml").read_text(encoding="utf-8"))
    assert livekit["turn"]["domain"] == "192.0.2.10"
    assert "." in livekit["turn"]["domain"]


def test_livekit_yaml_keeps_dotted_domain(install_engine, tmp_path):
    a = make_answers(install_engine)
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    install_engine.write_configs(root, a, "meet.example.org", 2, {}, prepared_tls())
    livekit = json.loads(
        (root / "config" / "livekit.yaml").read_text(encoding="utf-8"))
    assert livekit["turn"]["domain"] == "meet.example.org"


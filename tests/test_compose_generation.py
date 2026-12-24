"""Regression tests for the compose.json generation bug caught on Ubuntu.

Live `--install` failed with
    service "admin" has neither an image nor a build context specified
because the pinned official image defaults were never applied, so every
*_IMAGE key defaulted to an empty string. These tests pin the contract:
every generated service must carry a non-empty image or a build context.
"""
import os

import pytest

import answers as answers_mod
from conftest import load_module


@pytest.fixture()
def install_engine():
    module = load_module("install_engine", "installer/install.py")
    return module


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


def build_compose(install_engine, tmp_path, a):
    return install_engine.build_compose(
        tmp_path, a, "example.org", 2,
        {"rec": 8788, "ec": 8090, "pub": 8899, "syn": 18008, "lk": 17880},
        [{"user": "recorder"}, {"user": "recpool2"}],
        {"recorder_api": "tok"})


def test_every_service_has_image_or_build(install_engine, tmp_path):
    a = make_answers(install_engine)
    compose = build_compose(install_engine, tmp_path, a)
    for name, service in compose["services"].items():
        assert service.get("image") or service.get("build"), \
            "service %r has neither an image nor a build context" % name


def test_admin_service_uses_the_pinned_image(install_engine, tmp_path):
    a = make_answers(install_engine)
    compose = build_compose(install_engine, tmp_path, a)
    assert compose["services"]["admin"]["image"] == \
        install_engine.OFFICIAL_IMAGE_DEFAULTS["ADMIN_IMAGE"]


def test_no_empty_image_values_anywhere(install_engine, tmp_path):
    a = make_answers(install_engine)
    compose = build_compose(install_engine, tmp_path, a)
    for name, service in compose["services"].items():
        if "image" in service:
            assert service["image"], "empty image for service %r" % name


def test_worker_count_is_reflected_in_services(install_engine, tmp_path):
    a = make_answers(install_engine)
    compose = build_compose(install_engine, tmp_path, a)
    for i in (1, 2):
        assert "rec-worker-%d" % i in compose["services"]


def test_bot_passwords_never_appear_in_compose(install_engine, tmp_path):
    """Security rule: bot passwords travel as 0600 files, never compose env."""
    a = make_answers(install_engine)
    compose = build_compose(install_engine, tmp_path, a)
    serialized = repr(compose)
    assert "REC_PASS=" not in serialized
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        assert not any(str(v).startswith("password:") for v in env.values()), name


def test_validate_images_fails_on_empty_key(install_engine):
    a = make_answers(install_engine)
    a["ADMIN_IMAGE"] = ""
    with pytest.raises(SystemExit) as err:
        install_engine.validate_images(a)
    assert "ADMIN_IMAGE" in str(err.value)


def test_pinned_defaults_are_applied_by_load_answers(install_engine, tmp_path):
    path = tmp_path / "answers.conf"
    path.write_text("DOMAIN=example.org\n", encoding="utf-8")
    a = install_engine.load_answers(path)
    assert a.raw("ADMIN_IMAGE") == install_engine.OFFICIAL_IMAGE_DEFAULTS["ADMIN_IMAGE"]
    install_engine.validate_images(a)  # must not raise


# --------------------------------------------------------------------------
# PostgreSQL password: live --install failed with
#   "Database is uninitialized and superuser password is not specified.
#    You must specify POSTGRES_PASSWORD to a non-empty value for the
#    superuser."
# because an empty POSTGRES_PASSWORD answers key was passed verbatim into
# compose.json. The password must travel as a 0600 secret file mounted at
# /run/secrets/postgres.password (POSTGRES_PASSWORD_FILE), never as env, and
# homeserver.yaml must carry the same value.
# --------------------------------------------------------------------------

def _postgres_secret_path(root):
    return root / "config" / "secrets" / "postgres.password"


def test_postgres_uses_password_file_never_env(install_engine, tmp_path):
    """compose.json must reference the secret file and carry no plain password."""
    a = make_answers(install_engine)
    compose = build_compose(install_engine, tmp_path, a)
    pg = compose["services"]["postgres"]
    env = pg["environment"]
    assert "POSTGRES_PASSWORD" not in env
    assert env["POSTGRES_PASSWORD_FILE"] == "/run/secrets/postgres.password"
    # The host part of the bind mount is an absolute path (OS-specific
    # separators); the container part must map config/secrets read-only.
    assert any(v.replace("\\", "/").endswith("config/secrets:/run/secrets:ro")
               for v in pg.get("volumes", []))


def test_empty_postgres_password_is_generated_into_secret_file(install_engine, tmp_path):
    a = make_answers(install_engine, POSTGRES_PASSWORD="")
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    secret = _postgres_secret_path(root)
    assert secret.is_file()
    value = secret.read_text(encoding="utf-8").strip()
    assert value, "generated postgres password must not be empty"
    assert a["POSTGRES_PASSWORD"] == value
    if os.name == "posix":  # the 0600 mode is a production (Linux) contract
        assert (secret.stat().st_mode & 0o777) == 0o600


def test_provided_postgres_password_is_kept_and_written_to_secret(install_engine, tmp_path):
    a = make_answers(install_engine, POSTGRES_PASSWORD="s3cret-pg")
    root = tmp_path / "install"
    install_engine.prepare_secrets(root, a, 2, "example.org")
    secret = _postgres_secret_path(root)
    assert secret.read_text(encoding="utf-8").strip() == "s3cret-pg"
    assert a["POSTGRES_PASSWORD"] == "s3cret-pg"


def test_existing_postgres_secret_file_wins_over_changed_answers(install_engine, tmp_path):
    """The data volume is initialized with the file password; answers must
    not silently rotate it and lock Synapse out."""
    root = tmp_path / "install"
    secret = _postgres_secret_path(root)
    secret.parent.mkdir(parents=True)
    secret.write_text("original-pg\n", encoding="utf-8")
    a = make_answers(install_engine, POSTGRES_PASSWORD="rotated-pg")
    install_engine.prepare_secrets(root, a, 2, "example.org")
    assert secret.read_text(encoding="utf-8").strip() == "original-pg"
    assert a["POSTGRES_PASSWORD"] == "original-pg"


def test_homeserver_yaml_matches_postgres_secret_file(install_engine, tmp_path, monkeypatch):
    """Synapse connects with the same password the postgres container seeds."""
    import json
    import os
    # write_synapse_config chowns the files for UID 991 (Synapse); the
    # ownership is a deploy-time concern and POSIX-only, the content contract
    # is what this test pins.
    monkeypatch.setattr(os, "chown", lambda *args, **kwargs: None, raising=False)
    a = make_answers(install_engine, POSTGRES_PASSWORD="")
    root = tmp_path / "install"
    _accounts, internal = install_engine.prepare_secrets(root, a, 2, "example.org")
    install_engine.write_synapse_config(root, a, "example.org", internal)
    homeserver = json.loads(
        (root / "data" / "synapse" / "homeserver.yaml").read_text(encoding="utf-8"))
    assert homeserver["database"]["args"]["password"] == \
        _postgres_secret_path(root).read_text(encoding="utf-8").strip()

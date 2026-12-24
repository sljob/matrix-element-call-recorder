"""Fix 5: generated admin and recorder passwords land in 0600 secret files.

A live --install generated (or accepted) the admin and first-bot passwords,
registered the accounts and saved nothing: the operator could not log in
afterwards. prepare_secrets() now writes config/secrets/admin.password and
config/secrets/recorder.password (mode 0600), resolves the answers object to
the same values (so register_users() registers exactly them) and the final
installation summary prints both paths.
"""
import os
from pathlib import Path

import pytest

import answers as answers_mod
from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def install_engine():
    return load_module("install_engine_secrets", "installer/install.py")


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


def _secret(root, name):
    return Path(root) / "config" / "secrets" / name


def test_provided_admin_password_is_saved_0600_and_feeds_register_users(
        install_engine, tmp_path):
    a = make_answers(install_engine, ADMIN_PASSWORD="s3cret-admin")
    install_engine.prepare_secrets(tmp_path, a, 2, "example.org")
    secret = _secret(tmp_path, "admin.password")
    assert secret.is_file()
    assert secret.read_text(encoding="utf-8").strip() == "s3cret-admin"
    assert a.raw("ADMIN_PASSWORD") == "s3cret-admin", \
        "register_users() reads a.raw('ADMIN_PASSWORD'); it must see the " \
        "exact value stored in the secret file"
    if os.name == "posix":  # the 0600 mode is a production (Linux) contract
        assert (secret.stat().st_mode & 0o777) == 0o600


def test_empty_admin_password_is_generated_and_stays_stable(
        install_engine, tmp_path):
    a = make_answers(install_engine, ADMIN_PASSWORD="")
    install_engine.prepare_secrets(tmp_path, a, 2, "example.org")
    secret = _secret(tmp_path, "admin.password")
    value = secret.read_text(encoding="utf-8").strip()
    assert value, "an empty ADMIN_PASSWORD must be generated"
    assert a.raw("ADMIN_PASSWORD") == value
    # An update run keeps the stored password even if answers change.
    a2 = make_answers(install_engine, ADMIN_PASSWORD="rotated")
    install_engine.prepare_secrets(tmp_path, a2, 2, "example.org")
    assert secret.read_text(encoding="utf-8").strip() == value
    assert a2.raw("ADMIN_PASSWORD") == value


def test_recorder_password_mirrors_the_first_bot_password(
        install_engine, tmp_path):
    a = make_answers(install_engine)
    install_engine.prepare_secrets(tmp_path, a, 2, "example.org")
    bot1 = _secret(tmp_path, "bot-1.password").read_text(encoding="utf-8").strip()
    rec = _secret(tmp_path, "recorder.password")
    assert rec.is_file()
    assert rec.read_text(encoding="utf-8").strip() == bot1, \
        "RECORDER_USER is bot-1 of the pool; recorder.password must match"
    if os.name == "posix":
        assert (rec.stat().st_mode & 0o777) == 0o600


def test_install_summary_prints_both_secret_paths():
    src = (ROOT / "installer" / "install.py").read_text(encoding="utf-8")
    summary = src[src.index("INSTALLATION CHECKS PASSED"):
                  src.index("E2EE RECORDING IS NOT YET VERIFIED")]
    assert "config/secrets/admin.password" in summary
    assert "config/secrets/recorder.password" in summary

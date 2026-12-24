"""Regression tests for the compose.json generation bug caught on Ubuntu.

Live `--install` failed with
    service "admin" has neither an image nor a build context specified
because the pinned official image defaults were never applied, so every
*_IMAGE key defaulted to an empty string. These tests pin the contract:
every generated service must carry a non-empty image or a build context.
"""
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

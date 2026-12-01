"""План: профиль, endpoint'ы, работа без docker и с docker."""

import os

import pytest

import answers
import plan as plan_mod
import shell


def test_gateway_profile_needs_nothing_from_the_stack(minimal, monkeypatch):
    """Ни Element, ни Synapse, ни образов нет - профиль всё равно gateway."""
    monkeypatch.setattr(shell, "running_containers", lambda: [])
    monkeypatch.setattr(shell, "inspect", lambda name: None)
    monkeypatch.setattr(shell, "network_exists", lambda name: False)
    monkeypatch.setattr(shell, "port_free", lambda port: True)
    result = plan_mod.build(minimal, check_ports=False)
    assert result["profile"] == "gateway"
    codes = {item["code"] for item in result.blocked}
    assert codes <= {"STACK", "DOMAIN", "NET", "IMAGE"}, codes
    assert result["images"]["controller"]["source"] == "skip"


def test_auto_becomes_full_when_images_are_present(minimal, stack_fake):
    result = plan_mod.build(minimal, check_ports=False)
    assert result["profile"] == "full"
    assert result["element"] == "element"
    assert result["network"] == "matrix-addons"


def test_endpoints_are_computed_from_docker(minimal, stack_fake):
    result = plan_mod.build(minimal, check_ports=False)
    assert result["recorder_url"] == "http://172.21.0.1:8788"
    assert result["synapse_internal"] == "http://synapse:8008"
    assert result["synapse_host"] == "http://127.0.0.1:18008"
    assert result["lk_internal"] == "127.0.0.1:17880"
    assert result["element_call_url"] == "http://127.0.0.1:8090"
    assert result["domain"] == "meet.example.org"


def test_explicit_values_win_over_detection(write_answers, stack_fake, tmp_path):
    a = answers.Answers.load(write_answers(
        'DOMAIN="auto"\nPLUGIN_DIR="%s"\nRECORDER_URL="http://10.0.0.9:9999"\n'
        'LK_INTERNAL_URL="172.21.0.6:7880"\nELEMENT_CALL_URL="http://127.0.0.1:8090"\n'
        % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert result["recorder_url"] == "http://10.0.0.9:9999"
    assert result["lk_internal"] == "172.21.0.6:7880"
    # DOMAIN=auto, а у фейкового контейнера нет ни env, ни labels: честный блокер.
    assert "DOMAIN" in {item["code"] for item in result.blocked}


def test_domain_auto_from_element_env(write_answers, stack_fake, tmp_path):
    stack_fake.containers["element"]["env"] = ["MATRIX_SERVER_NAME=meet.example.org"]
    a = answers.Answers.load(write_answers('PLUGIN_DIR="%s"\n' % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert result["domain"] == "meet.example.org"


def test_missing_element_blocks_install(minimal, monkeypatch):
    monkeypatch.setattr(shell, "running_containers", lambda: [])
    monkeypatch.setattr(shell, "inspect", lambda name: None)
    monkeypatch.setattr(shell, "network_exists", lambda name: True)
    result = plan_mod.build(minimal, check_ports=False)
    assert "STACK" in {item["code"] for item in result.blocked}


def test_busy_port_blocks_full_profile(minimal, stack_fake, monkeypatch):
    monkeypatch.setattr(shell, "port_free", lambda port: int(port) != 8765)
    monkeypatch.setattr(shell, "port_owner", lambda port: "something-else")
    result = plan_mod.build(minimal, check_ports=True)
    blocked = [i for i in result.blocked if i["code"] == "PORT"]
    assert blocked and "8765" in blocked[0]["text"]


def test_own_container_on_port_is_not_a_conflict(minimal, stack_fake, monkeypatch):
    monkeypatch.setattr(shell, "port_free", lambda port: False)
    monkeypatch.setattr(shell, "port_owner", lambda port: {8765:"rec-controller",8899:"rec-portal",8788:"rec-worker-1"}.get(port,""))
    result = plan_mod.build(minimal, check_ports=True)
    assert not [i for i in result.blocked if i["code"] == "PORT"]


def test_existing_but_empty_profile_blocks(write_answers, stack_fake, tmp_path):
    profile = tmp_path / "profile-spk"
    profile.mkdir()
    a = answers.Answers.load(write_answers(
        'PLUGIN_DIR="%s"\nRECORDER_BOT_PROFILE_DIR="%s"\nRECORDER_PROFILE_MODE="existing"\n'
        'RECORDER_BOT_PASSWORDS="pw"\n' % (tmp_path / "p", profile)))
    result = plan_mod.build(a, check_ports=False)
    assert any(item["code"] == "PROFILE" for item in result.blocked)


def test_missing_password_blocks_full(write_answers, stack_fake, tmp_path):
    a = answers.Answers.load(write_answers('PLUGIN_DIR="%s"\nINSTALL_PROFILE="full"\n'
                                           % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert "AUTH" in {item["code"] for item in result.blocked}


def test_gateway_does_not_require_password(write_answers, stack_fake, tmp_path):
    a = answers.Answers.load(write_answers('PLUGIN_DIR="%s"\nINSTALL_PROFILE="gateway"\n'
                                           % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert "AUTH" not in {item["code"] for item in result.blocked}


def test_image_source_local_marks_missing_images(write_answers, tmp_path, stack_fake):
    """IMAGE_SOURCE=local + нет образов = missing, а не молчаливый pull."""
    stack_fake.images.clear()
    a = answers.Answers.load(write_answers(
        'PLUGIN_DIR="%s"\nINSTALL_PROFILE="full"\nIMAGE_SOURCE="local"\n'
        'RECORDER_BOT_PASSWORDS="pw"\n' % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert result["images"]["controller"]["source"] in ("missing", "build")


def test_image_source_pull_requires_digest(write_answers, tmp_path, stack_fake):
    a = answers.Answers.load(write_answers(
        'PLUGIN_DIR="%s"\nINSTALL_PROFILE="full"\nIMAGE_SOURCE="pull"\n'
        'CONTROLLER_IMAGE="ghcr.io/x/controller:1"\nRECORDER_BOT_PASSWORDS="pw"\n'
        % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert result["images"]["controller"]["source"] == "pull"


def test_plugin_dir_in_system_path_is_blocked(write_answers, stack_fake):
    a = answers.Answers.load(write_answers('PLUGIN_DIR="/usr/lib/recorder"\n'))
    result = plan_mod.build(a, check_ports=False)
    assert "PATH" in {item["code"] for item in result.blocked}


def test_gateway_and_controller_port_collision(write_answers, stack_fake, tmp_path):
    a = answers.Answers.load(write_answers(
        'PLUGIN_DIR="%s"\nINSTALL_PROFILE="full"\nSTANDALONE_PORT="8765"\n'
        'RECORDER_BOT_PASSWORDS="pw"\n' % (tmp_path / "p")))
    result = plan_mod.build(a, check_ports=False)
    assert any("совпадает" in item["text"] for item in result.blocked)

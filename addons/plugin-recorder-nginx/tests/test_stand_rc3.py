"""Регрессии стенда 3.4.1-rc3 (meet): каждая ошибка из лога закреплена тестом."""
import os
import pytest

from conftest import DOMAIN, FakeDocker

BASE = """
INSTALL_PROFILE="full"
DOMAIN="meet.example.org"
DOCKER_ADDONS_NETWORK="net1"
PLUGIN_DIR="{tmp}/plugin"
RECORDER_BOT_COUNT="3"
RECORDER_BOT_USERS="spk,spk2,spk3"
LK_INTERNAL_URL="127.0.0.1:17880"
ELEMENT_CALL_URL="http://127.0.0.1:8090"
SYNAPSE_HOST_URL="http://127.0.0.1:18008"
SYNAPSE_INTERNAL_URL="http://synapse:8008"
IMAGE_SOURCE="local"
NGINX_IMAGE="nginx:1.25-alpine"
CONTROLLER_IMAGE="recorder-plugin/controller:3.4.0"
PORTAL_IMAGE="recorder-plugin/portal:3.4.0"
PUBLISHER_IMAGE="recorder-plugin/publisher:3.4.0"
RECORDER_IMAGE="recorder-plugin/recorder:3.4.0"
"""

IMAGES = {"nginx:1.25-alpine": "sha256:1", "recorder-plugin/controller:3.4.0": "sha256:2",
          "recorder-plugin/portal:3.4.0": "sha256:3", "recorder-plugin/publisher:3.4.0": "sha256:4",
          "recorder-plugin/recorder:3.4.0": "sha256:5"}
CONTAINERS = {
    "element-1": {"image": "vectorim/element-web", "env": [], "nets": {"net1": "172.18.0.5"}, "exposed": {"80/tcp": {}}},
    "synapse-1": {"image": "matrixdotorg/synapse", "env": [], "nets": {"net1": "172.18.0.3"}, "exposed": {"8008/tcp": {}}},
}


def _docker(monkeypatch):
    FakeDocker(CONTAINERS, {"net1": "172.18.0.1"}, IMAGES,
               {"synapse-1": {"8008/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18008"}]}}).installed(monkeypatch)


def _secrets(tmp_path, n=3):
    d = tmp_path / "recorder-secrets"
    d.mkdir(exist_ok=True)
    for i in range(1, n + 1):
        f = d / ("bot-%d.password" % i)
        f.write_text("pw%d\n" % i)
        os.chmod(f, 0o600)
    return d


def _build(monkeypatch, write_answers, tmp_path, extra, need_secrets=True):
    import answers, plan
    _docker(monkeypatch)
    a = answers.Answers.load(write_answers(BASE.format(tmp=tmp_path) + extra))
    return a, plan.build(a, check_ports=False, need_secrets=need_secrets)


def _codes(plan):
    return {i["code"] for i in plan.get("issues", [])}


# 1. --uninstall/--verify/--doctor не должны читать пароли вообще
def test_uninstall_does_not_need_passwords(monkeypatch, write_answers, tmp_path):
    _, plan = _build(monkeypatch, write_answers, tmp_path,
                     'RECORDER_BOT_PASSWORD_FILES="%s/plugin/secrets/bot-1.password,%s/plugin/secrets/bot-2.password"\n'
                     % (tmp_path, tmp_path), need_secrets=False)
    assert "AUTH" not in _codes(plan)
    assert plan["passwords"] == []


# 2. RECORDER_BOT_PASSWORDS="" (пустые кавычки) - не источник паролей
def test_empty_quotes_is_not_a_source(monkeypatch, write_answers, tmp_path):
    sec = _secrets(tmp_path)
    _, plan = _build(monkeypatch, write_answers, tmp_path,
                     'RECORDER_BOT_PASSWORDS=""\nRECORDER_BOT_PASSWORD_FILES="%s/bot-1.password,%s/bot-2.password,%s/bot-3.password"\n'
                     % (sec, sec, sec))
    assert "AUTH" not in _codes(plan)
    assert plan["passwords"] == ["pw1", "pw2", "pw3"]


# 2b. несколько источников: ошибка называет конфликтующие ключи
def test_source_conflict_names_keys(monkeypatch, write_answers, tmp_path):
    sec = _secrets(tmp_path)
    _, plan = _build(monkeypatch, write_answers, tmp_path,
                     'RECORDER_BOT_PASSWORDS="a,b,c"\nRECORDER_BOT_PASSWORD_FILES="%s/bot-1.password"\n' % sec)
    auth = [i for i in plan["issues"] if i["code"] == "AUTH" and i["level"] == "blocker"]
    assert auth and "RECORDER_BOT_PASSWORDS" in auth[0]["text"] and "RECORDER_BOT_PASSWORD_FILES" in auth[0]["text"]


# 3. запятая в пароле (CSV): понятная ошибка вместо "5 != 3"
def test_csv_comma_gives_clear_error(monkeypatch, write_answers, tmp_path):
    _, plan = _build(monkeypatch, write_answers, tmp_path, 'RECORDER_BOT_PASSWORDS="a,b,c,d,e"\n')
    auth = [i for i in plan["issues"] if i["code"] == "AUTH"]
    assert auth and "паролей 5, аккаунтов 3" in auth[0]["text"]
    assert "RECORDER_BOT_PASSWORD_FILES" in auth[0]["hint"]


# 4. по умолчанию пароли берутся из RECORDER_BOT_PASSWORD_DIR (или <PLUGIN_DIR>/secrets)
def test_default_password_dir(monkeypatch, write_answers, tmp_path):
    sec = _secrets(tmp_path)
    _, plan = _build(monkeypatch, write_answers, tmp_path, 'RECORDER_BOT_PASSWORD_DIR="%s"\n' % sec)
    assert plan["passwords"] == ["pw1", "pw2", "pw3"]


# 5. файлов нет: в --check предупреждение с готовой командой, а не падение
def test_missing_files_is_warn_with_command(monkeypatch, write_answers, tmp_path):
    _, plan = _build(monkeypatch, write_answers, tmp_path, 'RECORDER_BOT_PASSWORD_DIR="%s/nope"\n' % tmp_path)
    auth = [i for i in plan["issues"] if i["code"] == "AUTH"]
    assert any(i["level"] == "warn" and "install -m 600 /dev/null" in i["hint"] for i in auth)
    assert any(i["level"] == "blocker" for i in auth)   # установка без паролей всё равно не пройдёт


# 6. параллельность: 3 бота -> 3 воркера на разных портах/дисплеях/профилях
def test_pool_isolation(monkeypatch, write_answers, tmp_path):
    sec = _secrets(tmp_path)
    _, plan = _build(monkeypatch, write_answers, tmp_path, 'RECORDER_BOT_PASSWORD_DIR="%s"\n' % sec)
    assert plan["workers"] == 3
    assert len(plan["passwords"]) == 3
    import stack
    rows = stack.worker_units(plan)
    ports = [r["port"] for r in rows]
    displays = [r["display"] for r in rows]
    profiles = [r["profile"] for r in rows]
    devices = [r["device_id"] for r in rows]
    assert ports == [8788, 8789, 8790], ports
    assert displays == [99, 100, 101], displays
    assert len(set(profiles)) == 3
    assert len(set(devices)) == 3

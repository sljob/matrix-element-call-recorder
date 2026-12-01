"""Модуль кнопки в Element Web: путь и config.json."""

import json
import os

import module_loader


def plan(tmp_path, root="/app"):
    return {"version": "3.4.0", "root": os.path.dirname(os.path.dirname(
        os.path.abspath(module_loader.__file__))),
        "state_dir": str(tmp_path / "state"), "api_prefix": "/recording",
        "public_path": "/recordings/", "element": "element", "element_root": root,
        "element_port": "80/tcp", "plugin_dir": str(tmp_path)}


def answers(**values):
    import answers as answers_mod
    base = {"INSTALL_LANGUAGE": "ru", "RECORDING_MIN_POWER_LEVEL": "50"}
    base.update(values)
    return answers_mod.Answers(base, source="<test>")


def test_module_entry_is_relative_to_element_root():
    assert module_loader.MODULES_REL == "modules/recorder/index.js"


def test_patch_keeps_existing_modules_and_adds_entry(tmp_path):
    cfg = {"modules": ["/modules/other/index.js"], "brand": "Example chat"}
    patched = module_loader.patch_json(cfg, answers(), plan(tmp_path), "element", "/app")
    assert "/modules/other/index.js" in patched["modules"]
    assert "/modules/recorder/index.js" in patched["modules"]
    assert patched["brand"] == "Example chat"
    assert patched[module_loader.MODULE_KEY]["apiBase"] == "/recording"


def test_patch_is_idempotent(tmp_path):
    cfg = {}
    for _ in range(3):
        cfg = module_loader.patch_json(cfg, answers(), plan(tmp_path), "element", "/app")
    assert cfg["modules"].count("/modules/recorder/index.js") == 1


def test_patch_creates_modules_list_when_missing(tmp_path):
    patched = module_loader.patch_json({}, answers(), plan(tmp_path), "element", "/app")
    assert patched["modules"] == ["/modules/recorder/index.js"]


def test_config_values_follow_answers(tmp_path):
    a = answers(RECORDING_MIN_POWER_LEVEL="75")
    cfg = module_loader.patch_json({}, a, plan(tmp_path), "element", "/app")
    assert cfg[module_loader.MODULE_KEY]["minPowerLevel"] == 75


def test_config_candidates_from_bind_mount(tmp_path, monkeypatch):
    fake = {"Mounts": [{"Type": "bind", "Source": "/srv/element/config.json",
                        "Destination": "/app/config.json"}]}
    monkeypatch.setattr(module_loader.shell, "inspect", lambda name: fake)
    found = module_loader.config_candidates(plan(tmp_path), "element", "/app")
    assert ("host", "/srv/element/config.json") in found


def test_write_config_updates_host_mount_with_backup(tmp_path, monkeypatch):
    target = tmp_path / "config.json"
    target.write_text(json.dumps({"modules": []}))
    fake = {"Mounts": [{"Type": "bind", "Source": str(target),
                        "Destination": "/app/config.json"}]}
    monkeypatch.setattr(module_loader.shell, "inspect", lambda name: fake)
    ok, detail, _manual = module_loader.write_config(plan(tmp_path), answers(), "element", "/app")
    assert ok and str(target) in detail
    cfg = json.loads(target.read_text())
    assert "/modules/recorder/index.js" in cfg["modules"]
    assert (tmp_path / "config.json.recorder-plugin.bak").is_file(), "бэкап обязателен"


def test_write_config_reports_instead_of_pretending(tmp_path, monkeypatch):
    monkeypatch.setattr(module_loader.shell, "inspect", lambda name: {"Mounts": []})
    ok, _detail, manual = module_loader.write_config(plan(tmp_path), answers(), "element", "/app")
    assert not ok
    assert "modules/recorder/index.js" in manual
    assert module_loader.MODULE_KEY in manual


def test_module_files_are_in_the_package():
    root = os.path.dirname(os.path.dirname(os.path.abspath(module_loader.__file__)))
    files = module_loader.module_files({"root": root})
    assert "index.js" in files, "index.js обязан быть в пакете"
    assert "package.json" in files

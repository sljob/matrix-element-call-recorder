"""
rc5: модуль Element Web переживает пересоздание контейнера и проверяется без 80/tcp.

Каждый тест - ошибка стенда meet (скрипты 61-63), воспроизведённая без docker.
"""

import json
import os

import module_loader
import plan as plan_mod

CONF_ALIAS = """server {
    root   /usr/share/nginx/html;
    location /config { root /tmp/element-web-config; }
    location /modules { alias /modules; }
}
"""


def test_listen_ports_from_nginx_t(monkeypatch):
    monkeypatch.setattr(module_loader.shell, "sh", lambda *a, **k: (0, "    listen 80;\n" + CONF_ALIAS, ""))
    assert module_loader.listen_ports("el") == ["80"]
    monkeypatch.setattr(module_loader.shell, "sh", lambda *a, **k: (0, "server { root /x; }", ""))
    assert module_loader.listen_ports("el") == []
    multi = "listen 8080;\n    listen [::]:8080;\n    listen unix:/tmp/s.sock;"
    monkeypatch.setattr(module_loader.shell, "sh", lambda *a, **k: (0, multi, ""))
    assert module_loader.listen_ports("el") == ["8080"]
    mixed = "listen 0.0.0.0:80 default_server;\n    listen 8080;"
    monkeypatch.setattr(module_loader.shell, "sh", lambda *a, **k: (0, mixed, ""))
    assert module_loader.listen_ports("el") == ["80", "8080"]


def test_http_in_container_parses_wget(monkeypatch):
    def fake(cmd, timeout=120, check=False, env=None, quiet=True):
        if cmd[:3] == ["docker", "exec", "el"] and cmd[-1] == "command -v wget || command -v curl":
            return 0, "/usr/bin/wget\n", ""
        return 0, "", "  HTTP/1.1 200 OK\n  Content-Type: application/javascript\n"
    monkeypatch.setattr(module_loader.shell, "sh", fake)
    assert module_loader.http_in_container("el", "8080") == (200, "application/javascript")


def test_probe_without_published_port_uses_container_exec(monkeypatch):
    """Стенд: nginx внутри слушает 8080, наружу порт не опубликован. rc4 отвечал 'порт не опубликован'."""
    monkeypatch.setattr(module_loader, "listen_ports", lambda c: ["8080"])
    monkeypatch.setattr(module_loader, "http_in_container",
                        lambda c, p, path="/x": (200, "application/javascript"))
    monkeypatch.setattr(module_loader.shell, "published_port", lambda *a, **k: "")
    code, ctype, extra = module_loader.probe_module({"domain": "meet.example.org"}, "el", "/app")
    assert code == 200 and "javascript" in ctype and ":8080" in extra


def test_probe_reports_every_tried_path_on_failure(monkeypatch):
    monkeypatch.setattr(module_loader, "listen_ports", lambda c: ["8080"])
    monkeypatch.setattr(module_loader, "http_in_container", lambda c, p, path="/x": (0, ""))
    monkeypatch.setattr(module_loader.shell, "inspect",
                        lambda n: {"NetworkSettings": {"Networks": {"n": {"IPAddress": "172.18.0.5"}}}})
    monkeypatch.setattr(module_loader.shell, "published_port", lambda *a, **k: "")
    monkeypatch.setattr(module_loader.shell, "http_get", lambda *a, **k: (0, "", ""))
    code, _ctype, extra = module_loader.probe_module({"domain": "x.invalid"}, "el", "/app")
    assert code == 0 and "exec :8080" in extra and "ip 172.18.0.5:8080" in extra


def _compose(path, long_syntax):
    doc = {"services": {"element": {"image": "x", "volumes": [
        {"type": "bind", "source": "/opt/p/config.json", "target": "/app/config.json"} if long_syntax
        else "/opt/p/config.json:/app/config.json"]}}}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    return doc


def test_patch_compose_long_syntax_keeps_style(tmp_path):
    path = str(tmp_path / "compose.json")
    _compose(path, True)
    ok, detail, backup = module_loader.patch_compose_modules(path, "element", "/opt/p/element-modules")
    assert ok and backup.endswith(".recorder-plugin.bak") and os.path.isfile(backup)
    vols = json.load(open(path, encoding="utf-8"))["services"]["element"]["volumes"]
    assert all(isinstance(v, dict) for v in vols)
    assert {"type": "bind", "source": "/opt/p/element-modules", "target": "/modules", "read_only": True} in vols
    ok, detail2, backup2 = module_loader.patch_compose_modules(path, "element", "/opt/p/element-modules")
    assert ok and "уже есть" in detail2 and backup2 == ""
    assert len(json.load(open(path, encoding="utf-8"))["services"]["element"]["volumes"]) == 2


def test_patch_compose_short_syntax(tmp_path):
    path = str(tmp_path / "compose.json")
    _compose(path, False)
    ok, _d, _b = module_loader.patch_compose_modules(path, "element", "/opt/p/element-modules")
    assert ok
    vols = json.load(open(path, encoding="utf-8"))["services"]["element"]["volumes"]
    assert "/opt/p/element-modules:/modules:ro" in vols
    assert all(isinstance(v, str) for v in vols)


def test_patch_compose_refuses_foreign_modules_mount(tmp_path):
    path = str(tmp_path / "compose.json")
    _compose(path, True)
    assert module_loader.patch_compose_modules(path, "element", "/new")[0]
    ok, detail, _b = module_loader.patch_compose_modules(path, "element", "/other")
    assert not ok and "уже смонтирован" in detail


def test_stage_falls_back_when_alias_is_not_modules(monkeypatch, tmp_path):
    """nginx отдаёт /modules не через alias /modules - остаётся docker cp, bind-mount не делается."""
    calls = []
    monkeypatch.setattr(module_loader, "modules_dir", lambda p, c, r: "/app/modules")
    monkeypatch.setattr(module_loader, "_stage_by_docker_cp", lambda p, c, m: calls.append(m) or (True, "cp"))
    plan = {"modules_host_dir": str(tmp_path), "module_persist": True, "state_dir": str(tmp_path)}
    ok, where = module_loader.stage_into_container(plan, "el", "/app")
    assert ok and where == "cp" and calls == ["/app/modules"]


def test_stage_persist_without_compose_warns_and_copies(monkeypatch, tmp_path):
    """Контейнер не из compose: модуль на хост, предупреждение, docker cp."""
    monkeypatch.setattr(module_loader, "modules_dir", lambda p, c, r: "/modules")
    monkeypatch.setattr(module_loader, "_compose_file", lambda c: "")
    monkeypatch.setattr(module_loader, "_stage_by_docker_cp", lambda p, c, m: (True, "cp"))
    plan = {"modules_host_dir": str(tmp_path / "mods"), "module_persist": True,
            "state_dir": str(tmp_path), "root": os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
    ok, where = module_loader.stage_into_container(plan, "el", "/app")
    assert ok and where == "cp"
    assert os.path.isfile(os.path.join(str(tmp_path / "mods"), "recorder", "index.js"))


def test_stage_persist_false_uses_docker_cp(monkeypatch, tmp_path):
    monkeypatch.setattr(module_loader, "modules_dir", lambda p, c, r: "/modules")
    monkeypatch.setattr(module_loader, "_stage_by_docker_cp", lambda p, c, m: (True, "cp"))
    plan = {"modules_host_dir": str(tmp_path), "module_persist": False, "state_dir": str(tmp_path)}
    assert module_loader.stage_into_container(plan, "el", "/app") == (True, "cp")


# ---------------------------------------------------------------- CA

class _A:
    """Минимальный двойник answers: словарь + методы s/as_path как у Answers."""
    def __init__(self, data):
        self.data = data

    def s(self, key, default=""):
        value = self.data.get(key, default)
        value = str(value).strip()
        return default if value.lower() in ("auto", "") else value

    def as_path(self, key, default=""):
        value = self.s(key, "")
        return os.path.abspath(os.path.expanduser(value)) if value else default


def test_resolve_ca_explicit_missing_is_blocker():
    path, issue = plan_mod.resolve_ca_file(_A({"TLS_CA_FILE": "/nonexistent/ca.crt"}))
    assert issue and issue[0] == "blocker" and path == "/nonexistent/ca.crt"


def test_resolve_ca_explicit_existing(tmp_path):
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\\nMIIB\\n-----END CERTIFICATE-----\\n", encoding="utf-8")
    path, issue = plan_mod.resolve_ca_file(_A({"TLS_CA_FILE": str(ca)}))
    assert path == str(ca) and issue is None


def test_resolve_ca_auto_finds_ca_in_plugin_dir(tmp_path):
    ca = tmp_path / "example-ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\\nMIIB\\n-----END CERTIFICATE-----\\n", encoding="utf-8")
    path, issue = plan_mod.resolve_ca_file(_A({"TLS_CA_FILE": "auto", "PLUGIN_DIR": str(tmp_path)}))
    assert path == str(ca) and issue is None


def test_resolve_ca_auto_not_found_is_warn_not_blocker(tmp_path):
    path, issue = plan_mod.resolve_ca_file(_A({"TLS_CA_FILE": "auto", "PLUGIN_DIR": str(tmp_path / "nope")}))
    assert path == "" and issue and issue[0] == "warn"


def test_answers_example_has_new_keys():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(here, "answers.example"), encoding="utf-8").read()
    assert 'ELEMENT_MODULES_HOST_DIR="auto"' in text
    assert 'ELEMENT_MODULE_PERSIST="true"' in text
    assert "RECORDER_BOT_PASSWORD_FILES" in text

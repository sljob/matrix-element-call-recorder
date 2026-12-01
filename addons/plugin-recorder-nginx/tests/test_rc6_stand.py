"""
Дефекты rc5, воспроизведённые скриптом 64 на стенде meet (tests/test_rc6_stand.py).

1. modules_dir: в образе Element нет /etc/nginx/sites-enabled -> sh-glob не раскрылся ->
   cat вернул rc=1 -> rc5 откатился на /app/modules, хотя в тексте был 'alias /modules'.
2. resolve_ca_file: автопоиск не знал fullchain.pem и каталога certs/ платформы.
3. HTTPS-фронт: PUBLIC_RESOLVE_IP=172.18.0.1 (шлюз docker) -> refused на :443, фронт слушает
   127.0.0.1 -> резервная проверка по loopback должна спасти приёмку.
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "installer"))
sys.path.insert(0, ROOT)

import install as install_mod  # noqa: E402
import module_loader  # noqa: E402
import plan as plan_mod  # noqa: E402

NGINX_T_STAND = '''
nginx: the configuration file /etc/nginx/nginx.conf syntax is ok
nginx: configuration file /etc/nginx/nginx.conf test is successful
# configuration file /etc/nginx/nginx.conf:
server {
    listen       8080;
    root   /usr/share/nginx/html;
    location /modules {
        alias /modules;
    }
    location /config.json {
        alias /tmp/element-web-config/config.json;
    }
}
'''


# --------------------------------------------------------------- 1. modules_dir
def test_rc6_modules_dir_alias_found_when_sites_enabled_missing(monkeypatch):
    """Стенд 64: sites-enabled нет, но nginx -T отдаёт alias /modules -> /modules, не /app/modules."""
    calls = []

    def fake_sh(cmd, timeout=120, **kw):
        calls.append(cmd)
        if cmd[:3] == ["docker", "exec", "el"] and "nginx -T" in cmd[-1]:
            return 0, NGINX_T_STAND, ""
        return 1, "", "No such file or directory"
    monkeypatch.setattr(module_loader.shell, "sh", fake_sh)
    assert module_loader.modules_dir({}, "el", "/app") == "/modules"
    assert any("nginx -T" in c[-1] for c in calls)
    assert not any("sites-enabled" in c[-1] for c in calls)


def test_rc6_modules_dir_parses_text_even_on_rc_fail(monkeypatch):
    """Даже если команда вернула rc=1, непустой текст разбирается (ошибка rc5: откат на fallback)."""
    monkeypatch.setattr(module_loader.shell, "sh",
                        lambda *a, **k: (1, NGINX_T_STAND, "cat: write error"))
    assert module_loader.modules_dir({}, "el", "/app") == "/modules"


def test_rc6_modules_dir_fallback_only_when_text_empty(monkeypatch):
    monkeypatch.setattr(module_loader.shell, "sh", lambda *a, **k: (1, "", ""))
    assert module_loader.modules_dir({}, "el", "/app") == "/app/modules"


def test_rc6_modules_dir_root_when_no_alias(monkeypatch):
    conf = "server {\n    listen 8080;\n    root /srv;\n}\n"
    monkeypatch.setattr(module_loader.shell, "sh", lambda *a, **k: (0, conf, ""))
    assert module_loader.modules_dir({}, "el", "/app") == "/srv/modules"


# --------------------------------------------------------------- 2. CA
class _A:
    def __init__(self, data):
        self.data = data

    def s(self, key, default=""):
        value = str(self.data.get(key, default)).strip()
        return default if value.lower() in ("auto", "") else value

    def as_path(self, key, default=""):
        value = self.s(key, "")
        return os.path.abspath(os.path.expanduser(value)) if value else default


def test_rc6_ca_fullchain_pattern(tmp_path, monkeypatch):
    """fullchain.pem - единственный CA (стенд 64) -> должен находиться через auto."""
    monkeypatch.setattr(plan_mod, "CA_SEARCH_DIRS", ())
    monkeypatch.setattr(plan_mod, "_ca_roots", lambda a: [str(tmp_path)])
    (tmp_path / "fullchain.pem").write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
                                             encoding="utf-8")
    path, issue = plan_mod.resolve_ca_file(_A({"TLS_CA_FILE": "auto"}))
    assert issue is None and path == str(tmp_path / "fullchain.pem")


def test_rc6_ca_roots_include_platform_certs_dir(monkeypatch):
    """<root>/certs платформы (на стенде: /opt/matrix-nginx-platform/certs) входит в поиск."""
    import glob
    monkeypatch.setattr(plan_mod, "CA_SEARCH_DIRS", ("/opt/<platform>",))
    monkeypatch.setattr(glob, "glob", lambda p: ["/opt/matrix-nginx-platform"])
    roots = plan_mod._ca_roots(_A({}))
    assert "/opt/matrix-nginx-platform" in roots and "/opt/matrix-nginx-platform/certs" in roots


# --------------------------------------------------------------- 3. HTTPS-фронт
class _Answers(dict):
    def s(self, key, default=""):
        return str(self.get(key, default))

    def b(self, key, default=True):
        return bool(self.get(key, default))

    def i(self, key, default=0):
        return int(self.get(key, default))


def _plan(tmp_path):
    return {"gateway_port": 18085, "api_prefix": "/recording", "domain": "meet.example.org",
            "ca_file": str(tmp_path / "ca.crt"), "public_path": "/recordings"}


def test_rc6_front_falls_back_to_loopback(monkeypatch, capsys, tmp_path):
    """172.18.0.1:443 refused (код 0), 127.0.0.1:443 -> 200 json: приёмка по HTTPS проходит."""
    monkeypatch.setattr(install_mod.shell, "inspect", lambda n: None)
    monkeypatch.setattr(install_mod.shell, "http_get",
                        _front_getter({("meet.example.org:443:172.18.0.1", "https://meet.example.org/recording/api/health"): (0, "", "refused"),
                                       ("meet.example.org:443:127.0.0.1", "https://meet.example.org/recording/api/health"): (200, "application/json", "{}")}))
    ok = install_mod.check_chain(_plan(tmp_path), _Answers({"PUBLIC_RESOLVE_IP": "172.18.0.1"}))
    assert ok


def test_rc6_front_still_fails_when_loopback_dead_too(monkeypatch, tmp_path):
    monkeypatch.setattr(install_mod.shell, "inspect", lambda n: None)
    monkeypatch.setattr(install_mod.shell, "http_get",
                        _front_getter({("meet.example.org:443:172.18.0.1", "https://meet.example.org/recording/api/health"): (0, "", "refused"),
                                       ("meet.example.org:443:127.0.0.1", "https://meet.example.org/recording/api/health"): (0, "", "refused"),
                                       ("", "https://meet.example.org/recording/api/health"): (0, "", "")}))
    assert not install_mod.check_chain(_plan(tmp_path), _Answers({"PUBLIC_RESOLVE_IP": "172.18.0.1"}))


def test_rc6_probe_module_falls_back_to_loopback(monkeypatch):
    monkeypatch.setattr(module_loader.shell, "sh",
                        lambda *a, **k: (1, "", ""))  # listen_ports -> [], published -> ""
    monkeypatch.setattr(module_loader.shell, "inspect", lambda c: {"NetworkSettings": {"Networks": {}}})
    monkeypatch.setattr(module_loader.shell, "published_port", lambda c, p: "")
    monkeypatch.setattr(module_loader.shell, "http_get",
                        _front_getter({("meet.example.org:443:172.18.0.1", "https://meet.example.org/modules/recorder/index.js"): (0, "", ""),
                                       ("meet.example.org:443:127.0.0.1", "https://meet.example.org/modules/recorder/index.js"): (200, "application/javascript", "x")}))
    plan = {"domain": "meet.example.org", "public_resolve": "172.18.0.1", "ca_file": "", "element_port": "80/tcp"}
    code, ctype, extra = module_loader.probe_module(plan, "el", "/app")
    assert code == 200 and "javascript" in ctype and extra == "https://meet.example.org/modules/recorder/index.js"


def test_rc6_front_falls_back_to_dns(monkeypatch, tmp_path):
    """Шлюз и loopback молчат, системный DNS -> 200 json: приёмка проходит через DNS."""
    monkeypatch.setattr(install_mod.shell, "inspect", lambda n: None)
    monkeypatch.setattr(install_mod.shell, "http_get",
                        _front_getter({("meet.example.org:443:172.18.0.1", "https://meet.example.org/recording/api/health"): (0, "", "curl: (7) Failed to connect"),
                                       ("meet.example.org:443:127.0.0.1", "https://meet.example.org/recording/api/health"): (0, "", "curl: (7) Failed to connect"),
                                       ("", "https://meet.example.org/recording/api/health"): (200, "application/json", "{}")}))
    assert install_mod.check_chain(_plan(tmp_path), _Answers({"PUBLIC_RESOLVE_IP": "172.18.0.1"}))


def test_rc6_front_failure_lists_every_candidate(monkeypatch, capsys, tmp_path):
    """Ни один кандидат не ответил: в выводе причины по каждому, а не пустое '---'."""
    monkeypatch.setattr(install_mod.shell, "inspect", lambda n: None)
    monkeypatch.setattr(install_mod.shell, "http_get",
                        _front_getter({("meet.example.org:443:172.18.0.1", "https://meet.example.org/recording/api/health"): (0, "", "curl: (7) Failed to connect to 172.18.0.1 port 443"),
                                       ("meet.example.org:443:127.0.0.1", "https://meet.example.org/recording/api/health"): (0, "", "curl: (35) SSL certificate problem"),
                                       ("", "https://meet.example.org/recording/api/health"): (0, "", "curl: (6) Could not resolve host")}))
    assert not install_mod.check_chain(_plan(tmp_path), _Answers({"PUBLIC_RESOLVE_IP": "172.18.0.1"}))
    out = capsys.readouterr().out
    assert "172.18.0.1 -> curl: (7)" in out and "127.0.0.1 -> curl: (35)" in out and "DNS -> curl: (6)" in out


def _front_getter(table):
    def get(url, ca="", timeout=8, headers=None, method="GET", data=None, resolve=""):
        if url.startswith("http://127.0.0.1:"):
            if "record-button.js" in url:
                return 200, "application/javascript", "x"
            if url.endswith("/recording/"):
                return 200, "text/html", "<html></html>"
            if "recordings" in url:
                return 200, "text/html", "<html>session</html>"
            return 200, "application/json", "{}"
        key = (resolve, url)
        return table.get(key, (0, "", ""))
    return get


def test_rc6_answers_example_mentions_resolve_ip():
    text = open(os.path.join(ROOT, "answers.example"), encoding="utf-8").read()
    assert "PUBLIC_RESOLVE_IP" in text

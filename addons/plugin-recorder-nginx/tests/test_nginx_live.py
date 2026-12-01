"""Настоящий nginx на сгенерированных файлах: статика, префикс, здоровье."""

import http.server
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

import nginxconf


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Echo(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ('{"path":"%s","service":"%s"}' % (self.path, self.server.tag)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        token = (self.headers.get("Authorization") or "") + (self.headers.get("X-Recorder-Openid") or "")
        body = ('{"auth":"%s"}' % token).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def backend(tag):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    server.tag = tag
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def live(tmp_path):
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("нужен nginx в системе")
    controller, portal = backend("controller"), backend("portal")
    www = tmp_path / "plugin" / "www"
    (www / "recording").mkdir(parents=True)
    (www / "recording" / "index.html").write_text("<html>gateway</html>")
    (www / "recording" / "record-button.js").write_text("// button\n")
    port = free_port()
    plan = {"version": "3.4.0", "api_prefix": "/recording", "public_path": "/recordings/",
            "gateway_port": port, "nginx_dir": str(tmp_path), "container_name": "gateway"}
    locations = nginxconf.render_locations(plan, "127.0.0.1", controller.server_port,
                                           "127.0.0.1", portal.server_port)
    # В контейнере статика смонтирована в /usr/share/nginx/www; в тесте - в tmp_path.
    locations = locations.replace("/usr/share/nginx/www", str(tmp_path / "plugin" / "www"))
    conf_dir = tmp_path / "conf.d"
    (conf_dir / "includes").mkdir(parents=True)
    (conf_dir / nginxconf.LOCATIONS_FILE).write_text(locations)
    server = nginxconf.render_server(plan).replace("listen 80 default_server", "listen %d" % port)
    server = server.replace("listen [::]:80;", "").replace(
        nginxconf.CONF_ROOT_IN_CONTAINER, str(conf_dir))
    (conf_dir / nginxconf.DEFAULT_FILE).write_text(server)
    main = ("daemon off; master_process off; worker_processes 1;\n"
            "pid {0}/pid; error_log {0}/error.log; events {{worker_connections 64;}}\n"
            "http {{access_log off;\n"
            "client_body_temp_path {0}/body; proxy_temp_path {0}/proxy;\n"
            "fastcgi_temp_path {0}/f; uwsgi_temp_path {0}/u; scgi_temp_path {0}/s;\n"
            "include {1}/*.conf; }}\n").format(tmp_path, conf_dir)
    conf = tmp_path / "nginx.conf"
    conf.write_text(main)
    check = subprocess.run([nginx, "-t", "-p", str(tmp_path), "-c", str(conf)],
                           capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    log = open(tmp_path / "run.log", "w")
    proc = subprocess.Popen([nginx, "-p", str(tmp_path), "-c", str(conf)],
                            stdout=log, stderr=log)
    base = "http://127.0.0.1:%d" % port
    for _ in range(80):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        log.close()
        pytest.fail("nginx не поднялся")
    try:
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        controller.shutdown()
        portal.shutdown()


def fetch(url, method="GET", headers=None, body=None):
    request = urllib.request.Request(url, method=method, data=body, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:
            return reply.status, reply.headers.get("Content-Type", ""), reply.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_nofollow(url):
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(url, timeout=5) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_static_health_and_redirect(live):
    code, ctype, body = fetch(live + "/recording/")
    assert (code, "html" in ctype, "gateway" in body) == (200, True, True)
    code, ctype, _body = fetch(live + "/recording/record-button.js")
    assert code == 200 and "javascript" in ctype
    code, ctype, body = fetch(live + "/recording/gateway-health")
    assert code == 200 and "application/json" in ctype
    assert '"service":"rec-gateway"' in body and '"controller":true' in body
    code, _ctype, body = fetch(live + "/healthz")
    assert code == 200 and body.strip() == "ok"
    assert fetch_nofollow(live + "/recording") in (301, 308)


def test_prefix_stripped_exactly_once(live):
    code, _ctype, body = fetch(live + "/recording/api/version")
    assert code == 200
    assert body == '{"path":"/api/version","service":"controller"}', body


def test_only_openid_reaches_controller(live):
    code, _ctype, body = fetch(live + "/recording/api/record/start", method="POST",
                              headers={"Authorization": "Bearer test-token","X-Recorder-Openid":"proof"},
                              body=b'{"room":"!a:b"}')
    assert code == 200 and "proof" in body and "test-token" not in body


def test_portal_sees_unprefixed_path(live):
    code, _ctype, body = fetch(live + "/recordings/healthz")
    assert code == 200
    assert body == '{"path":"/healthz","service":"portal"}', body


def test_unknown_path_is_404(live):
    assert fetch(live + "/admin/")[0] == 404

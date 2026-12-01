"""nginx: что именно попадает в конфиг. Без запуска процессов."""

import nginxconf


def plan(tmp_path):
    return {
        "version": "3.4.0",
        "plugin_dir": str(tmp_path / "plugin"),
        "nginx_dir": str(tmp_path / "plugin" / "nginx"),
        "www_dir": str(tmp_path / "plugin" / "www"),
        "state_dir": str(tmp_path / "plugin" / "state"),
        "api_prefix": "/recording",
        "public_path": "/recordings/",
        "gateway_port": 18085,
        "controller_port": 8765,
        "portal_port": 8899,
        "worker_port": 8788,
        "container_name": "record-plugin-static",
        "nginx_mode": "standalone",
        "controller_ip": "127.0.0.1",
        "portal_ip": "127.0.0.1",
    }


def test_gateway_uses_docker_dns(tmp_path):
    text=nginxconf.render_locations(plan(tmp_path),'rec-controller',8765,'rec-portal',8899)
    assert 'resolver 127.0.0.11' in text
    assert 'set $controller rec-controller:8765;' in text and 'proxy_pass http://$controller;' in text
    assert 'set $portal rec-portal:8899;' in text and 'proxy_pass http://$portal;' in text
    assert 'location = /recording/api/health' not in text


def test_gateway_answers_health_without_controller(tmp_path):
    text = nginxconf.render_locations(plan(tmp_path), "127.0.0.1", 8765, "127.0.0.1", 8899,
                                      controller=False, portal=False)
    assert "controller-not-installed" in text
    assert "portal-not-installed" in text
    assert '"controller":false' in text
    assert "location = /recording/api/health" in text


def test_front_include_does_not_strip_recordings_prefix(tmp_path):
    text = nginxconf.render_front(plan(tmp_path), "127.0.0.1", 18085, "meet.example.org")
    assert "proxy_pass http://127.0.0.1:18085;" in text
    assert "rewrite ^/recordings/" not in text
    assert "rewrite ^/recording/" not in text
    assert 'if ($host != "meet.example.org")' in text


def test_static_uses_alias_with_full_www_path(tmp_path):
    """alias /usr/share/nginx/www/recording/ — правильный путь для nginx alias."""
    text = nginxconf.render_locations(plan(tmp_path), "127.0.0.1", 8765, "127.0.0.1", 8899)
    # alias strips the location prefix and appends the remainder to the alias path
    assert "alias /usr/share/nginx/www/recording/;" in text
    # root must NOT appear — root would not strip the prefix
    assert "root /usr/share/nginx;" not in text


def test_server_listens_on_container_port_not_host_port(tmp_path):
    text = nginxconf.render_server(plan(tmp_path))
    assert "listen 80 default_server;" in text
    assert "listen 18085" not in text

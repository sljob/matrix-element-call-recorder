"""Каталог модулей Element Web: alias в nginx-конфиге приоритетнее root."""

import module_loader

CONF = '''
server {
    root /app;
    location /modules {
        alias /modules;
    }
    location /config.json {
        alias /tmp/element-web-config/config.json;
    }
}
'''

calls = []
def fake_sh(cmd, timeout=120, check=False, env=None, quiet=True):
    calls.append(cmd)
    if cmd[:3] == ['docker', 'exec', 'el'] and 'cat /etc/nginx/nginx.conf' in cmd[-1]:
        return 0, CONF, ''
    return 0, '', ''
module_loader.shell.sh = fake_sh

def test_alias_wins():
    assert module_loader.modules_dir({}, 'el', '/app') == '/modules'
def test_fallback_on_rc_fail():
    global CONF
    old = CONF; CONF = ''
    module_loader.shell.sh = lambda *a, **k: (1, '', 'boom')
    assert module_loader.modules_dir({}, 'el', '/app') == '/app/modules'
    module_loader.shell.sh = fake_sh
def test_fallback_when_no_match():
    module_loader.shell.sh = lambda *a, **k: (0, 'server { root /srv; }', '')
    assert module_loader.modules_dir({}, 'el', '/app') == '/srv/modules'
def test_no_match_and_no_root():
    module_loader.shell.sh = '/x'
    module_loader.shell.sh = lambda *a, **k: (0, '', '')
    assert module_loader.modules_dir({}, 'el', '/app') == '/app/modules'

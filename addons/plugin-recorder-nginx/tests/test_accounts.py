import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "installer"))

import accounts  # noqa: E402
import shell  # noqa: E402


def test_bot_login_uses_host_reachable_synapse(monkeypatch):
    seen = []

    def fake_post(url, body, timeout=20, headers=None, ca=""):
        seen.append(url)
        return 403, "application/json", '{"errcode":"M_FORBIDDEN","error":"Invalid username or password"}'

    monkeypatch.setattr(shell, "http_post_json", fake_post)
    plan = {
        "synapse_host": "http://127.0.0.1:18008",
        "synapse_internal": "http://<platform>-synapse-1:8008",
        "users": ["@recorder:meet.example.org"],
        "workers": 1,
        "passwords": ["wrong"],
    }
    ok, results = accounts.check(None, plan)
    assert not ok
    assert seen == ["http://127.0.0.1:18008/_matrix/client/v3/login"]
    assert results[0][1] is False

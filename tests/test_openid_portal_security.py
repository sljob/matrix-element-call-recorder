"""OpenID authentication and portal security (rc8 model).

* The recording controller accepts a one-time Matrix OpenID token
  (X-Recorder-Openid) and never a Bearer access_token.
* The recordings portal exchanges a one-time OpenID token for an HttpOnly,
  SameSite=Lax cookie and re-checks room access on every file request.
"""
import json

from conftest import load_module


def test_controller_rejects_missing_openid(controller_app):
    client = controller_app.app.test_client()
    response = client.post("/api/record/start", json={"room": "!r:x"})
    assert response.status_code == 401
    assert response.get_json()["error"] == "openid identity required"


def test_controller_rejects_bearer_access_token(controller_app):
    client = controller_app.app.test_client()
    response = client.post("/api/record/start", json={"room": "!r:x"},
                           headers={"Authorization": "Bearer super-secret"})
    assert response.status_code == 401


def test_controller_openid_is_verified_against_synapse(controller_app, monkeypatch):
    class FakeResponse:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        assert "/_matrix/federation/v1/openid/userinfo" in url
        token = kwargs["params"]["access_token"]
        if token == "good-openid":
            return FakeResponse(200, {"sub": "@user:example.org"})
        return FakeResponse(401, {"errcode": "M_UNKNOWN_TOKEN"})

    monkeypatch.setattr(controller_app.SESSION, "get", fake_get)
    client = controller_app.app.test_client()
    good = client.post("/api/record/start", json={"room": "!r:x"},
                       headers={"X-Recorder-Openid": "good-openid"})
    assert good.status_code != 401  # identity accepted; other failures possible
    bad = client.post("/api/record/start", json={"room": "!r:x"},
                      headers={"X-Recorder-Openid": "forged"})
    assert bad.status_code == 401


def test_portal_session_cookie_is_httponly_lax(portal_app):
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"sub": "@user:example.org"}

    import types
    portal_app.MONKEY_SEEN = {}

    def fake_get(url, **kwargs):
        return FakeResponse()

    portal_app.SESSION.get = fake_get
    client = portal_app.app.test_client()
    response = client.post("/session", headers={"X-Recorder-Openid": "good-openid"})
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    cookie_header = response.headers["Set-Cookie"]
    assert "HttpOnly" in cookie_header
    assert "SameSite=Lax" in cookie_header
    assert "recordings_session" in cookie_header


def test_portal_file_requires_a_session(portal_app, tmp_path):
    public = tmp_path / "public"
    public.mkdir(exist_ok=True)
    client = portal_app.app.test_client()
    response = client.get("/rec-17000000000001_web.mp4")
    assert response.status_code == 401


def test_portal_file_denied_to_non_members(portal_app, tmp_path, monkeypatch):
    public = tmp_path / "public"
    public.mkdir(exist_ok=True)
    (public / "rec-17000000000001_web.mp4").write_bytes(b"mp4")
    (public / "rec-17000000000001.meta").write_text(json.dumps({"room_id": "!r:x"}))

    client = portal_app.app.test_client()
    with client.session_transaction() as session:
        session["user"] = "@stranger:example.org"
    monkeypatch.setattr(portal_app, "is_server_admin", lambda user: False)
    monkeypatch.setattr(portal_app, "room_access", lambda user, room: (False, 0))
    response = client.get("/rec-17000000000001_web.mp4")
    assert response.status_code == 403


def test_portal_file_allowed_for_room_member_with_power(portal_app, tmp_path, monkeypatch):
    public = tmp_path / "public"
    public.mkdir(exist_ok=True)
    (public / "rec-17000000000001_web.mp4").write_bytes(b"mp4")
    (public / "rec-17000000000001.meta").write_text(json.dumps({"room_id": "!r:x"}))

    client = portal_app.app.test_client()
    with client.session_transaction() as session:
        session["user"] = "@member:example.org"
    monkeypatch.setattr(portal_app, "is_server_admin", lambda user: False)
    monkeypatch.setattr(portal_app, "room_access", lambda user, room: (True, 100))
    response = client.get("/rec-17000000000001_web.mp4")
    assert response.status_code == 200
    assert response.data == b"mp4"


def test_portal_path_traversal_is_blocked(portal_app, monkeypatch):
    client = portal_app.app.test_client()
    with client.session_transaction() as session:
        session["user"] = "@member:example.org"
    monkeypatch.setattr(portal_app, "is_server_admin", lambda user: True)
    for name in ("..%2f..%2fetc%2fpasswd", "rec-1_web.mp4/../../x_web.mp4"):
        response = client.get("/" + name.replace("%2f", "/"))
        assert response.status_code in (403, 404)


def test_orphan_recordings_are_admin_only(portal_app, monkeypatch, tmp_path):
    entries = [{"base": "rec-1", "mp4": "x_web.mp4", "meta": {"room_id": "!r:x"}},
               {"base": "rec-2", "mp4": "y_web.mp4", "meta": {}}]
    monkeypatch.setattr(portal_app, "is_server_admin", lambda user: False)
    monkeypatch.setattr(portal_app, "room_access", lambda user, room: (True, 100))
    monkeypatch.setattr(portal_app, "room_name", lambda room: room)
    kept, _names = portal_app.allowed_entries("@member:example.org", entries)
    assert [e["base"] for e in kept] == ["rec-1"]

    monkeypatch.setattr(portal_app, "is_server_admin", lambda user: True)
    kept_admin, _names = portal_app.allowed_entries("@admin:example.org", entries)
    assert len(kept_admin) == 2

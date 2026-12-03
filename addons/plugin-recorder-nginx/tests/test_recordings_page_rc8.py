"""rc8: страница записей.

Два регресса, которые эти тесты фиксируют навсегда:

  1. /recordings/ отдавал 500, потому что helper имён комнат использовал
     словарь, который никто не объявил. Тест рендерит страницу с реальной
     комнатой и падает, если словаря снова нет.
  2. Страница должна быть как в монолитной сборке: группировка по комнатам,
     один блок на запись (mp4+mp3+jpg вместе), плеер и обе ссылки на скачивание.
"""

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "portal"))


@pytest.fixture()
def public(tmp_path):
    """Две комнаты и три записи: полный комплект, только звук, только кадр."""
    def touch(rel, size=1024):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    touch("room-a_example.org/rec-2026-12-01T09-00-00-000Z.mp4", 4096)
    touch("room-a_example.org/rec-2026-12-01T09-00-00-000Z.mp3", 512)
    touch("room-a_example.org/rec-2026-12-01T09-00-00-000Z.jpg", 64)
    touch("room-b_example.org/rec-2026-12-01T10-00-00-000Z.mp3", 256)

    (tmp_path / "room-a_example.org" / "room.json").write_text(
        json.dumps({"room_id": "!aaaa:example.org", "room_name": "Планёрка"}),
        encoding="utf-8")
    (tmp_path / "room-b_example.org" / "room.json").write_text(
        json.dumps({"room_id": "!bbbb:example.org"}), encoding="utf-8")

    (tmp_path / "index.json").write_text(json.dumps([
        {"file": "room-a_example.org/rec-2026-12-01T09-00-00-000Z.mp4",
         "duration": 71.4, "width": 1280, "height": 720, "audio_codec": "aac"},
        {"file": "room-b_example.org/rec-2026-12-01T10-00-00-000Z.mp3",
         "duration": 11, "audio_codec": "mp3"},
    ]), encoding="utf-8")
    return tmp_path


def test_groups_by_room_and_merges_tracks(public):
    import recordings_page as rp

    groups = rp.group(str(public), "ru")
    assert [g["room_id"] for g in groups] == ["!aaaa:example.org", "!bbbb:example.org"]
    first = groups[0]
    assert first["room_name"] == "Планёрка"
    assert len(first["recordings"]) == 1, "mp4/mp3/jpg одной записи — один блок"
    assert first["recordings"][0]["mp4"].endswith(".mp4")
    assert first["recordings"][0]["mp3"].endswith(".mp3")


def test_page_has_monolith_structure(public):
    import recordings_page as rp

    page = rp.render(rp.group(str(public), "ru"), lang="ru", user="@admin:example.org",
                     role="Серверный админ", logout_link="logout")
    assert "Записи звонков" in page
    assert "всего записей:" in page and "2" in page
    assert "Планёрка" in page and "!aaaa:example.org" in page
    assert "скачать видео" in page and "только звук" in page
    assert "<video" in page, "у записи с видео должен быть плеер"
    assert "1:11" in page, "длительность из index.json попадает на страницу"
    assert "1280x720" in page
    assert "@admin:example.org" in page
    assert page.count("<section class='room'>") == 2


def test_build_writes_index_html(public):
    import recordings_page as rp

    path, rooms, recs = rp.build(str(public), lang="ru")
    assert os.path.isfile(path)
    assert (rooms, recs) == (2, 2)
    assert "Записи звонков" in open(path, encoding="utf-8").read()


def test_escape_of_room_name(public):
    import recordings_page as rp

    (public / "room-a_example.org" / "room.json").write_text(
        json.dumps({"room_id": "!aaaa:example.org", "room_name": "<script>x</script>"}),
        encoding="utf-8")
    page = rp.render(rp.group(str(public), "ru"))
    assert "<script>x</script>" not in page
    assert "&lt;script&gt;" in page


def test_portal_renders_and_never_500(public, monkeypatch):
    """Регресс rc7: NameError в room_display_name -> 500 на живой комнате."""
    monkeypatch.setenv("PUBLIC_DIR", str(public))
    monkeypatch.setenv("SYNAPSE_URL", "")
    monkeypatch.setenv("DOMAIN", "example.org")
    monkeypatch.setenv("INSTALL_LANGUAGE", "ru")
    monkeypatch.setenv("PORTAL_COOKIE_PATH", "/recordings/")

    sys.modules.pop("index", None)
    import index as portal

    assert hasattr(portal, "_name_cache"), "кэш имён комнат должен быть объявлен"

    client = portal.app.test_client()
    client.environ_base["HTTP_HOST"] = "example.org"
    client.environ_base["wsgi.url_scheme"] = "https"
    monkeypatch.setattr(portal, "current_user", lambda: "@user:example.org")
    monkeypatch.setattr(portal, "allowed_entries", lambda uid, entries: entries)
    monkeypatch.setattr(portal, "is_server_admin", lambda uid: False)
    monkeypatch.setattr(portal, "room_display_name", lambda rid: "")

    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "!aaaa:example.org" in body
    assert body.count("<section class='room'>") == 2


def test_render_failure_falls_back_to_static(public, monkeypatch):
    monkeypatch.setenv("PUBLIC_DIR", str(public))
    monkeypatch.setenv("SYNAPSE_URL", "")
    monkeypatch.setenv("PORTAL_COOKIE_PATH", "/recordings/")
    sys.modules.pop("index", None)
    import index as portal

    (public / "index.html").write_text("STATIC-FALLBACK", encoding="utf-8")
    client = portal.app.test_client()
    client.environ_base["HTTP_HOST"] = "example.org"
    client.environ_base["wsgi.url_scheme"] = "https"
    monkeypatch.setattr(portal, "current_user", lambda: "@user:example.org")
    monkeypatch.setattr(portal, "scan_public", lambda: [])
    monkeypatch.setattr(portal, "render_index", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    resp = client.get("/")
    assert resp.status_code == 200
    assert "STATIC-FALLBACK" in resp.get_data(as_text=True)



def test_portal_openid_session_and_rejects_bearer(public, monkeypatch):
    """OpenID: обмен X-Recorder-Openid на HttpOnly-куку, CSRF-защита и запрет Bearer."""
    monkeypatch.setenv("PUBLIC_DIR", str(public))
    monkeypatch.setenv("SYNAPSE_URL", "http://synapse.local:8008")
    monkeypatch.setenv("DOMAIN", "example.org")
    monkeypatch.setenv("PORTAL_COOKIE_PATH", "/recordings/")
    sys.modules.pop("index", None)
    import index as portal

    monkeypatch.setattr(portal, "verify_openid", lambda tok: "@alice:example.org" if tok == "valid-oid" else "")
    client = portal.app.test_client()

    # 1. Старый Bearer access_token не даёт доступ к API
    r_bearer = client.get("/api/list", headers={"Authorization": "Bearer syt_user_secret"})
    assert r_bearer.status_code == 401

    # 2. Чужой Origin отклоняется CSRF-защитой (403)
    r_csrf = client.post(
        "/session",
        base_url="https://example.org",
        headers={"X-Recorder-Openid": "valid-oid", "Origin": "https://evil.example"},
    )
    assert r_csrf.status_code == 403

    # 3. Невалидный одноразовый OpenID отклоняется (401)
    r_bad = client.post(
        "/session",
        base_url="https://example.org",
        headers={"X-Recorder-Openid": "bad-oid", "Origin": "https://example.org"},
    )
    assert r_bad.status_code == 401

    # 4. Валидный OpenID обменивается на HttpOnly-куку
    r_ok = client.post(
        "/session",
        base_url="https://example.org",
        headers={"X-Recorder-Openid": "valid-oid", "Origin": "https://example.org"},
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["user"] == "@alice:example.org"
    set_cookie = r_ok.headers.get("Set-Cookie", "")
    assert "HttpOnly" in set_cookie

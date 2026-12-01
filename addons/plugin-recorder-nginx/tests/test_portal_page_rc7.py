"""rc7: the recordings page is a grouped archive, not a file listing.

Regression this locks down: rc6 rendered one card per FILE, so a single
recording appeared three times (jpg, mp3, mp4) and the page had no player --
the stand looked nothing like the Cloud portal. The template now comes from
the monolithic installer's rec-publish.py: poster, "mm:ss / WxH / MB / audio
codec" line, inline <video>, "download video / audio only" links, grouped by
room.
"""

import importlib.util
import json
import pathlib
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(tmp_path, monkeypatch, lang="ru"):
    monkeypatch.setenv("PUBLIC_DIR", str(tmp_path))
    monkeypatch.setenv("SYNAPSE_URL", "")
    monkeypatch.setenv("INSTALL_LANGUAGE", lang)
    spec = importlib.util.spec_from_file_location("portal_rc7", ROOT / "src/portal/index.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _entry(rel, size, mtime):
    return {"rel": rel, "name": rel.split("/")[-1], "room_dir": rel.split("/")[0],
            "bytes": size, "mtime": mtime}


def test_files_of_one_recording_become_one_card(tmp_path, monkeypatch):
    portal = _load(tmp_path, monkeypatch)
    room = "!abc:meet.example"
    base = "rec-2026-11-30T14-37-10-278Z"
    entries = [
        _entry("%s/%s.mp4" % (room, base), 4_400_000, 100),
        _entry("%s/%s.mp3" % (room, base), 790_000, 100),
        _entry("%s/%s.jpg" % (room, base), 32_000, 100),
    ]
    recs = portal.group_recordings(entries)
    assert len(recs) == 1, recs
    assert recs[0]["mp4"] and recs[0]["mp3"] and recs[0]["jpg"]


def test_page_has_player_meta_and_download_links(tmp_path, monkeypatch):
    portal = _load(tmp_path, monkeypatch)
    room = "!abc:meet.example"
    base = "rec-2026-11-30T14-37-10-278Z"
    (tmp_path / room).mkdir()
    (tmp_path / room / "room.json").write_text(json.dumps({"room_id": room}), encoding="utf-8")
    (tmp_path / "index.json").write_text(json.dumps([{
        "file": "%s/%s.mp4" % (room, base), "duration": 110.0,
        "width": 1280, "height": 720, "has_audio": True, "audio_codec": "aac",
    }]), encoding="utf-8")

    entries = [
        _entry("%s/%s.mp4" % (room, base), 4_400_000, 100),
        _entry("%s/%s.mp3" % (room, base), 790_000, 100),
        _entry("%s/%s.jpg" % (room, base), 32_000, 100),
    ]
    body = portal.render_index(entries, "@admin:meet.example", token="")

    assert body.count("<div class='rec'>") == 1, "one recording must be one card"
    assert "<video controls" in body
    rel = urllib.parse.quote("%s/%s" % (room, base), safe="/")
    assert "poster='files/%s.jpg'" % rel in body
    assert "1:50" in body and "1280x720" in body and "4.2 MB" in body
    assert "звук aac" in body
    assert "скачать видео" in body and "только звук" in body
    assert "files/%s.mp3" % rel in body
    # room grouping, not a flat list
    assert "<code>%s</code>" % room in body
    assert "всего записей: 1" in body


def test_recording_without_room_json_is_listed_apart(tmp_path, monkeypatch):
    portal = _load(tmp_path, monkeypatch)
    entries = [_entry("room-deadbeef/rec-2026-11-26T11-10-01-487Z.mp4", 1000, 5)]
    body = portal.render_index(entries, "@admin:meet.example", token="")
    assert "Записи без привязки к комнате" in body
    assert "room-deadbeef" in body


def test_publisher_records_page_metadata():
    source = (ROOT / "src/publisher/publish.py").read_text(encoding="utf-8")
    for key in ('"width": probed["width"]', '"height": probed["height"]',
                '"audio_codec": probed["audio_codec"]'):
        assert key in source, key


def test_controller_reserves_workers():
    source = (ROOT / "src/controller/app.py").read_text(encoding="utf-8")
    assert "_reserved[url] = (room_id, now)" in source
    assert "RESERVE_TTL" in source
    assert "def pick_worker(room_id):" in source

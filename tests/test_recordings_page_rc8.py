"""Recordings page: scanning, grouping, rendering and the static fallback."""
import json

import recordings_page as page


def make_public(tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    (public / "rec-17000000000001.meta").write_text(json.dumps(
        {"room_id": "!roomA:x", "duration": 63, "width": 1280, "height": 720,
         "audio_codec": "opus", "has_audio": True}))
    (public / "rec-17000000000001_web.mp4").write_bytes(b"v")
    (public / "rec-17000000000001_audio.mp3").write_bytes(b"a")
    (public / "rec-17000000000001_frame.jpg").write_bytes(b"i")
    (public / "rec-17000000000002.meta").write_text(json.dumps({"has_audio": False}))
    (public / "rec-17000000000002_audio.mp3").write_bytes(b"a2")
    (public / "notes.txt").write_text("junk")
    return public


def test_scan_groups_files_by_base(tmp_path):
    public = make_public(tmp_path)
    entries = page.scan(str(public))
    bases = [e["base"] for e in entries]
    assert set(bases) == {"rec-17000000000001", "rec-17000000000002"}
    first = entries[0]
    assert first["mp3"] and first["mp4"] and first["jpg"]


def test_group_buckets_by_room_and_orphans(tmp_path):
    public = make_public(tmp_path)
    groups = page.group(str(public), "en")
    rooms = [g for g in groups if not g.get("orphan")]
    orphans = [g for g in groups if g.get("orphan")]
    assert len(rooms) == 1 and rooms[0]["room_id"] == "!roomA:x"
    assert len(orphans[0]["recordings"]) == 1


def test_render_is_english_by_default(tmp_path):
    public = make_public(tmp_path)
    groups = page.group(str(public), "en")
    html = page.render(groups, lang="en")
    assert "Call recordings" in html
    assert "download video" in html


def test_render_uses_locale_table(tmp_path, monkeypatch):
    # Russian strings live in locales/ru.json, never in the code or tests.
    locales = tmp_path / "locales"
    locales.mkdir()
    (locales / "ru.json").write_text(
        json.dumps({"title": "titled-in-russian"}), encoding="utf-8")
    public = make_public(tmp_path)
    groups = page.group(str(public), "ru")
    html = page.render(groups, lang="ru")
    assert "Call recordings" in html  # locale table not loaded yet
    page.load_locale("ru", str(locales))
    html = page.render(groups, lang="ru")
    assert "titled-in-russian" in html
    assert page.t("ru", "title") == "titled-in-russian"


def test_build_writes_static_page(tmp_path):
    public = make_public(tmp_path)
    out = tmp_path / "index.html"
    path, rooms, recs = page.build(str(public), str(out), "en")
    assert path == str(out)
    assert rooms == 1 and recs == 2
    assert out.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_when_text_survives_missing_meta():
    assert "date unknown" == page.t("en", "when_fallback")


def test_scan_survives_missing_directory(tmp_path):
    assert page.scan(str(tmp_path / "missing")) == []

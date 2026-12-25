"""Live Ubuntu playback fixes: 0:16 duration cap and the automation infobar.

Bug 1: the worker records fragmented MP4 (+frag_keyframe+empty_moov+
default_base_moof) and publish() did a raw shutil.copyfile, so the archive
file had no unified moov atom at the start; combined with media responses
that carried no Accept-Ranges/206 support, Chrome's <video> capped a
219-second / 12 MB recording at 0:16.
  * publish.py now remuxes with `ffmpeg -c copy -movflags +faststart`
    (raw copy only as a fallback) and probes the PUBLISHED file so the
    .meta duration matches what the browser plays;
  * recordings_page.parse_range() + recordings-auth._serve_media() serve
    media with Accept-Ranges: bytes and single-range 206 responses.

Bug 2: the white "Chrome is being controlled by automated test software"
banner was recorded into every video; puppeteer.launch() now drops the
--enable-automation default arg.
"""
import json
import subprocess
from pathlib import Path

import pytest

from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]
OBSERVER = ROOT / "src" / "recorder" / "p63-observer.js"


@pytest.fixture()
def publisher(tmp_path):
    out = tmp_path / "out"
    public = tmp_path / "public"
    out.mkdir()
    public.mkdir()
    env = {"OUTPUT_DIR": str(out), "PUBLIC_DIR": str(public),
           "DOMAIN": "example.org", "INSTALL_LANGUAGE": "en"}
    return load_module("publisher_under_test", "src/publisher/publish.py", env)


@pytest.fixture()
def page_module():
    return load_module("recordings_page_range_under_test",
                       "src/portal/recordings_page.py")


# ------------------------------------------------ faststart remux in publish()

def test_publish_remuxes_to_faststart_and_probes_web(publisher, tmp_path,
                                                      monkeypatch):
    module = publisher
    out = tmp_path / "out"
    public = tmp_path / "public"
    mp4 = out / "rec-1700000000000.mp4"
    mp4.write_bytes(b"fragmented-mp4")

    ffmpeg_calls = []
    probed = []

    def fake_run(cmd, **kwargs):
        cmd = list(cmd)
        if cmd and cmd[0] == "ffmpeg":
            ffmpeg_calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"REMUXED-FASTSTART")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_ffprobe(path):
        probed.append(str(path))
        return {"duration": 219.0, "types": ["video", "audio"],
                "width": 1280, "height": 720, "audio_codec": "aac"}

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "ffprobe", fake_ffprobe)
    monkeypatch.setattr(module, "rebuild_page", lambda: True)

    assert module.publish(str(mp4)) is True

    # The first ffmpeg invocation is the faststart remux, not a raw copy.
    first = ffmpeg_calls[0]
    assert first[:1] == ["ffmpeg"]
    assert "+faststart" in first, "publish must remux with +faststart"
    assert "-c" in first and "copy" in first, "remux must not re-encode"
    assert first[-1].endswith("_web.mp4.tmp")
    assert str(mp4) in first, "the remux reads the worker's fragmented file"

    web = public / "rec-1700000000000_web.mp4"
    assert web.read_bytes() == b"REMUXED-FASTSTART"
    # The .meta duration comes from the remuxed file the browser plays.
    assert probed and probed[0] == str(web)
    meta = json.loads((public / "rec-1700000000000.meta").read_text(
        encoding="utf-8"))
    assert meta["duration"] == 219.0
    assert meta["width"] == 1280 and meta["has_audio"] is True


def test_publish_falls_back_to_raw_copy_when_remux_fails(publisher, tmp_path,
                                                         monkeypatch):
    module = publisher
    out = tmp_path / "out"
    public = tmp_path / "public"
    mp4 = out / "rec-1700000000001.mp4"
    mp4.write_bytes(b"fragmented-mp4")

    def fake_run(cmd, **kwargs):
        cmd = list(cmd)
        if cmd and cmd[0] == "ffmpeg":
            if "+faststart" in cmd:
                return subprocess.CompletedProcess(cmd, 1, b"", b"boom")
            Path(cmd[-1]).write_bytes(b"X")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module, "ffprobe",
                        lambda path: {"duration": 219.0, "types": ["video"],
                                      "width": 1280, "height": 720,
                                      "audio_codec": None})
    monkeypatch.setattr(module, "rebuild_page", lambda: True)

    assert module.publish(str(mp4)) is True
    web = public / "rec-1700000000001_web.mp4"
    assert web.read_bytes() == b"fragmented-mp4", \
        "a failed remux must still publish the raw file"


# ------------------------------------------------ parse_range (recordings_page)

def test_parse_range_accepts_single_ranges(page_module):
    assert page_module.parse_range("bytes=0-99", 1000) == (0, 99)
    assert page_module.parse_range("bytes=500-", 1000) == (500, 999)
    assert page_module.parse_range("bytes=-100", 1000) == (900, 999)
    assert page_module.parse_range("bytes=990-5000", 1000) == (990, 999), \
        "an end beyond the file is clamped to the last byte"


def test_parse_range_falls_back_to_full_on_odd_headers(page_module):
    assert page_module.parse_range("", 1000) is None
    assert page_module.parse_range("chunks=0-1", 1000) is None
    assert page_module.parse_range("bytes=0-1,5-9", 1000) is None, \
        "multi-range requests fall back to the full 200 response"
    assert page_module.parse_range("bytes=abc", 1000) is None
    assert page_module.parse_range("bytes=5-1", 1000) is None


def test_parse_range_rejects_unsatisfiable_ranges(page_module):
    with pytest.raises(ValueError):
        page_module.parse_range("bytes=1000-", 1000)
    with pytest.raises(ValueError):
        page_module.parse_range("bytes=2000-3000", 1000)


# ---------------------------------------- Range serving in the live portal

@pytest.fixture()
def media_file(portal_app, tmp_path):
    public = Path(portal_app.PUBLIC_DIR)
    public.mkdir(parents=True, exist_ok=True)
    name = "rec-1700000000000_web.mp4"
    (public / name).write_bytes(b"0123456789" * 10)   # exactly 100 bytes
    return portal_app, name


def _allow(module, monkeypatch):
    monkeypatch.setattr(module, "current_user",
                        lambda: "@boss:example.org")
    monkeypatch.setattr(module, "is_server_admin", lambda user: True)


def test_media_advertises_accept_ranges(media_file, monkeypatch):
    module, name = media_file
    _allow(module, monkeypatch)
    with module.app.test_client() as client:
        result = client.get("/" + name)
    assert result.status_code == 200
    assert result.headers["Accept-Ranges"] == "bytes"


def test_media_answers_range_with_206(media_file, monkeypatch):
    module, name = media_file
    _allow(module, monkeypatch)
    with module.app.test_client() as client:
        result = client.get("/" + name, headers={"Range": "bytes=10-19"})
    assert result.status_code == 206
    assert result.headers["Accept-Ranges"] == "bytes"
    assert result.headers["Content-Range"] == "bytes 10-19/100"
    assert result.data == b"0123456789"
    assert result.headers["Content-Type"].startswith("video/mp4")


def test_media_answers_suffix_and_open_ranges(media_file, monkeypatch):
    module, name = media_file
    _allow(module, monkeypatch)
    with module.app.test_client() as client:
        suffix = client.get("/" + name, headers={"Range": "bytes=-5"})
        opened = client.get("/" + name, headers={"Range": "bytes=90-"})
    assert suffix.status_code == 206 and suffix.data == b"56789"
    assert opened.status_code == 206 and len(opened.data) == 10


def test_media_rejects_unsatisfiable_range_with_416(media_file, monkeypatch):
    module, name = media_file
    _allow(module, monkeypatch)
    with module.app.test_client() as client:
        result = client.get("/" + name, headers={"Range": "bytes=500-"})
    assert result.status_code == 416
    assert result.headers["Content-Range"] == "bytes */100"


# ------------------------------------------------ automation infobar removal

def test_observer_suppresses_the_automation_infobar():
    src = OBSERVER.read_text(encoding="utf-8")
    assert "ignoreDefaultArgs" in src and "'--enable-automation'" in src, \
        "puppeteer.launch must drop --enable-automation so the white " \
        "'Chrome is being controlled' banner is not recorded"
    assert "'--disable-infobars'" in src, \
        "the args list must keep --disable-infobars"
    # The observer still owns its signals.
    assert "handleSIGINT: false" in src


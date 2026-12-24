"""Publisher main loop (live Ubuntu --install regression).

The publisher container crashed with
    NameError: name 'POLL' is not defined
because the scan loop slept on `POLL`, a constant that had been renamed but
never replaced in the loop body. These tests pin the constant and run one
loop iteration of publish.py.
"""
import time
from pathlib import Path

import pytest

from conftest import load_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def publisher(tmp_path, monkeypatch):
    out = tmp_path / "out"
    public = tmp_path / "public"
    out.mkdir()
    public.mkdir()
    monkeypatch.setenv("OUTPUT_DIR", str(out))
    monkeypatch.setenv("PUBLIC_DIR", str(public))
    module = load_module("publisher_under_test", "src/publisher/publish.py")
    return module, out, public


def test_poll_seconds_is_defined(publisher):
    """The loop constant exists, is positive and is the only name used."""
    pub, _out, _public = publisher
    assert isinstance(pub.POLL_SECONDS, float)
    assert 0 < pub.POLL_SECONDS < 60
    source = (ROOT / "src" / "publisher" / "publish.py").read_text(encoding="utf-8")
    assert "time.sleep(POLL)" not in source, "the undefined POLL must be gone"
    assert "time.sleep(POLL_SECONDS)" in source


def test_publish_py_imports_from_the_repository_checkout(publisher):
    """publish.py imports recordings_page next to itself or from ../portal."""
    pub, _out, _public = publisher
    assert pub.recordings_page._SAFE.pattern


def test_one_loop_iteration_publishes_pending_recording(publisher, monkeypatch):
    pub, out, _public = publisher
    mp4 = out / "rec-17000000000001.mp4"
    mp4.write_bytes(b"fake mp4")
    published = []
    monkeypatch.setattr(pub, "stable", lambda path: True)
    monkeypatch.setattr(pub, "publish", lambda path: published.append(path) or True)

    seen = set()
    assert pub.scan_once(seen) is True
    assert published == [str(mp4)]
    assert seen == {str(mp4)}

    # A second pass must not republish the same recording.
    monkeypatch.setattr(pub, "publish",
                        lambda path: pytest.fail("republished " + path))
    assert pub.scan_once(seen) is False


def test_loop_iteration_skips_tmp_and_foreign_files(publisher, monkeypatch):
    pub, out, _public = publisher
    (out / "rec-17000000000001.tmp.mp4").write_bytes(b"still writing")
    (out / "notes.txt").write_text("junk")
    monkeypatch.setattr(pub, "stable", lambda path: pytest.fail("tmp file probed"))

    seen = set()
    assert pub.scan_once(seen) is False
    assert seen == set()


def test_loop_iteration_skips_already_published(publisher, monkeypatch):
    pub, out, public = publisher
    mp4 = out / "rec-17000000000001.mp4"
    mp4.write_bytes(b"fake mp4")
    (public / "rec-17000000000001_web.mp4").write_bytes(b"published")
    monkeypatch.setattr(pub, "publish",
                        lambda path: pytest.fail("republished " + path))

    assert pub.scan_once(set()) is False


def test_main_sleeps_on_poll_seconds(publisher, monkeypatch):
    """main() must survive one loop iteration (the live NameError site)."""
    pub, _out, _public = publisher
    calls = []
    monkeypatch.setattr(pub.os, "makedirs", lambda *a, **k: None)
    monkeypatch.setattr(pub, "rebuild_page", lambda: True)
    monkeypatch.setattr(pub, "scan_once", lambda seen: calls.append("scan"))

    def fake_sleep(seconds):
        calls.append(seconds)
        raise KeyboardInterrupt  # unwind the loop after the first iteration

    monkeypatch.setattr(pub.time, "sleep", fake_sleep)
    with pytest.raises(KeyboardInterrupt):
        pub.main()
    assert calls == ["scan", pub.POLL_SECONDS]

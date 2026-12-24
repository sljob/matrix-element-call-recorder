#!/usr/bin/env python3
"""
Publisher: turns a finished recording into what the portal can list.

The worker leaves ``<OUTPUT_DIR>/rec-*.mp4`` behind (flat layout of the
monolith). A raw MP4 is not publishable as-is: the archive needs a stable
name, a poster frame, a downloadable audio track and metadata the portal can
read without probing the disk on every request.

Responsibilities, in order:

  1. wait until the file stops growing AND ffprobe can read a duration
     (a file that just got its ``moov`` atom is still unwritable for a
     moment);
  2. probe streams -- a recording without an audio or a video stream is
     reported, not silently published as a broken player;
  3. extract the MP3 track and a JPG poster with FFmpeg;
  4. publish ``<base>_web.mp4``, ``<base>_audio.mp3``, ``<base>_frame.jpg``
     and the enriched ``<base>.meta`` into ``PUBLIC_DIR`` atomically;
  5. rebuild the static archive page (recordings_page).

Nothing here deletes source files: the worker directory is the fallback if
publication is interrupted.
"""

import json
import os
import shutil
import subprocess
import sys
import time

OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/out")
PUBLIC_DIR = os.environ.get("PUBLIC_DIR", "/public")
DOMAIN = os.environ.get("DOMAIN", "")
LANG = os.environ.get("INSTALL_LANGUAGE", "ru")
LOCALE_DIR = os.environ.get("RECORDINGS_LOCALE_DIR", "")
# Seconds between two scans of OUTPUT_DIR. The old loop slept on `POLL`,
# a constant that no longer existed, so the publisher died with
# NameError right after the first scan.
POLL_SECONDS = float(os.environ.get("RECORDINGS_POLL_SECONDS", "10"))

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import recordings_page  # next to publish.py inside the image
except ImportError:         # direct run from the repository checkout
    sys.path.insert(0, os.path.join(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))), "portal"))
    import recordings_page  # noqa: E402


def log(msg):
    sys.stdout.write("%s [publisher] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def ffprobe(path):
    """Probe one file once and return everything the page needs.

    The portal has no ffmpeg in its image on purpose, so the width/height and
    the audio codec shown next to each recording are recorded here, at publish
    time, and handed over through the .meta file.
    """
    info = {"duration": None, "types": [], "width": None, "height": None,
            "audio_codec": None}
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            return info
        data = json.loads(p.stdout or "{}")
        info["duration"] = float((data.get("format") or {}).get("duration") or 0) or None
        for stream in data.get("streams") or []:
            ctype = stream.get("codec_type")
            info["types"].append(ctype)
            if ctype == "video" and info["width"] is None:
                info["width"] = stream.get("width")
                info["height"] = stream.get("height")
            elif ctype == "audio" and info["audio_codec"] is None:
                info["audio_codec"] = stream.get("codec_name")
        return info
    except (subprocess.SubprocessError, ValueError, OSError):
        return info

# --- PART2 ---


def base_of(name):
    """rec-<ms><worker>.mp4 -> rec-<ms><worker>; None for foreign names."""
    if not name.endswith(".mp4"):
        return None
    base = name[:-len(".mp4")]
    return base if recordings_page._SAFE.match(base) else None


def stable(mp4):
    """True once the file has stopped growing and ffprobe can read it."""
    try:
        first = os.path.getsize(mp4)
    except OSError:
        return False
    time.sleep(1)
    try:
        if os.path.getsize(mp4) != first:
            return False
    except OSError:
        return False
    return ffprobe(mp4)["duration"] is not None


def publish(mp4):
    base = base_of(os.path.basename(mp4))
    if not base:
        return False
    probed = ffprobe(mp4)
    duration = probed["duration"] or 0
    web = os.path.join(PUBLIC_DIR, base + "_web.mp4")
    temporary = web + ".tmp"
    shutil.copyfile(mp4, temporary)
    os.chmod(temporary, 0o644)
    os.replace(temporary, web)

    mp3 = os.path.join(PUBLIC_DIR, base + "_audio.mp3")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", web,
                    "-vn", "-acodec", "libmp3lame", "-q:a", "4", mp3],
                   capture_output=True, timeout=1800)
    jpg = os.path.join(PUBLIC_DIR, base + "_frame.jpg")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "1",
                    "-i", web, "-frames:v", "1", "-q:v", "3", jpg],
                   capture_output=True, timeout=300)

    # Enrich the .meta written by the worker with the probed media data.
    meta_src = os.path.join(OUTPUT_DIR, base + ".meta")
    meta = {}
    try:
        with open(meta_src, encoding="utf-8") as fh:
            meta = json.load(fh)
        if not isinstance(meta, dict):
            meta = {}
    except (OSError, ValueError):
        meta = {}
    if duration:
        meta["duration"] = round(duration, 1)
    if probed["width"]:
        meta["width"] = probed["width"]
        meta["height"] = probed["height"]
    if probed["audio_codec"]:
        meta["audio_codec"] = probed["audio_codec"]
    meta["has_audio"] = "audio" in probed["types"]
    meta_tmp = os.path.join(PUBLIC_DIR, base + ".meta.tmp")
    with open(meta_tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)
    os.chmod(meta_tmp, 0o644)
    os.replace(meta_tmp, os.path.join(PUBLIC_DIR, base + ".meta"))

    if "audio" not in probed["types"]:
        log("WARN %s has no audio stream -- check the pulse sink in the worker" % base)
    if "video" not in probed["types"]:
        log("WARN %s has no video stream -- check Xvfb in the worker" % base)
    log("published %s (%ss, %s bytes, audio=%s video=%s)"
        % (base, meta.get("duration"), os.path.getsize(web),
           "audio" in probed["types"], "video" in probed["types"]))
    rebuild_page()
    return True

# --- PART3 ---


def rebuild_page():
    """Rebuild the static archive page; a page error never cancels the
    publication: the file is already in place."""
    try:
        path, rooms, recs = recordings_page.build(PUBLIC_DIR, lang=LANG, locale_dir=LOCALE_DIR)
        log("page rebuilt: %s (%d rooms, %d recordings)" % (path, rooms, recs))
        return True
    except Exception as exc:  # noqa: BLE001 - publication matters more than the page
        log("page rebuild failed: %s" % exc)
        return False


def already_published(mp4):
    base = base_of(os.path.basename(mp4))
    if not base:
        return True
    return os.path.isfile(os.path.join(PUBLIC_DIR, base + "_web.mp4"))


def scan_once(seen):
    """One pass over OUTPUT_DIR; `seen` must survive between the passes.

    A file still being written must not enter `seen`; returns True when
    something was published in this pass."""
    published = False
    try:
        for name in sorted(os.listdir(OUTPUT_DIR)):
            mp4 = os.path.join(OUTPUT_DIR, name)
            if not name.endswith(".mp4") or name.endswith(".tmp.mp4"):
                continue
            if mp4 in seen or already_published(mp4):
                continue
            if stable(mp4) and publish(mp4):
                seen.add(mp4)
                published = True
    except (OSError, subprocess.SubprocessError) as exc:
        log("scan error: %s" % exc)
    return published


def main():
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    log("watching %s (public %s)" % (OUTPUT_DIR, PUBLIC_DIR))
    # At startup the page may lag behind the directory (restart, manual copy).
    rebuild_page()
    seen = set()
    while True:
        scan_once(seen)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped")



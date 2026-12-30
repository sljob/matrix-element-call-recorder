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
from pathlib import Path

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


def remux_faststart(src_mp4, target_mp4):
    """Repackage the worker's MP4 as a standard faststart file, whole length.

    The recorder used to capture fragmented (+frag_keyframe+empty_moov+...
    moof chunks); '-c copy' remuxing truncated such inputs at the first
    250-frame fragment - a 118.15s and a 71.95s recording both came out
    16.704000s (250 frames / 15 fps). The capture is no longer fragmented
    (stopAll() lets ffmpeg finalize a unified moov), and this guard keeps
    the publisher safe for any older/fragmented file:

      1. fast '-c copy +faststart' remux, then VERIFY the output duration
         (ffprobe) against the source; accept only when
         out_duration >= 0.9 * src_duration;
      2. on a truncated/failed copy, re-encode with
         '-fflags +genpts -c:v libx264 -preset veryfast -crf 23
          -c:a aac -b:a 128k -movflags +faststart' (verified the same way);
      3. raw byte copy only when even the re-encode failed, so publication
         never breaks.
    """
    src_duration = ffprobe(src_mp4)["duration"] or 0
    try:
        p = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", src_mp4,
             "-c", "copy", "-movflags", "+faststart", target_mp4],
            capture_output=True, timeout=3600)
        if p.returncode == 0 and os.path.getsize(target_mp4) > 0:
            out_duration = ffprobe(target_mp4)["duration"] or 0
            if not src_duration or out_duration >= 0.9 * src_duration:
                return True
            log("faststart copy lost duration (%ss -> %ss); re-encoding"
                % (round(src_duration, 3), round(out_duration, 3)))
        else:
            detail = (p.stderr or b"").decode("utf-8", "replace").strip()
            log("faststart copy remux failed (rc=%s %s); re-encoding"
                % (p.returncode, detail[-200:]))
    except (OSError, subprocess.SubprocessError) as exc:
        log("faststart copy remux unavailable (%s); re-encoding" % exc)
    try:
        p = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", src_mp4,
             "-fflags", "+genpts", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "23", "-c:a", "aac", "-b:a", "128k",
             "-movflags", "+faststart", target_mp4],
            capture_output=True, timeout=14400)
        if p.returncode == 0 and os.path.getsize(target_mp4) > 0:
            out_duration = ffprobe(target_mp4)["duration"] or 0
            if not src_duration or out_duration >= 0.9 * src_duration:
                return True
            log("re-encode still truncated (%ss -> %ss); publishing the raw file"
                % (round(src_duration, 3), round(out_duration, 3)))
        else:
            detail = (p.stderr or b"").decode("utf-8", "replace").strip()
            log("re-encode failed (rc=%s %s); publishing the raw file"
                % (p.returncode, detail[-200:]))
    except (OSError, subprocess.SubprocessError) as exc:
        log("re-encode unavailable (%s); publishing the raw file" % exc)
    shutil.copyfile(src_mp4, target_mp4)
    return False


def publish(mp4):
    base = base_of(os.path.basename(mp4))
    if not base:
        return False
    web = os.path.join(PUBLIC_DIR, base + "_web.mp4")
    temporary = web + ".tmp"
    remux_faststart(mp4, temporary)
    os.chmod(temporary, 0o644)
    os.replace(temporary, web)

    # Probe the PUBLISHED file, not the worker output: the .meta duration
    # must match the faststart remux the browser actually plays.
    probed = ffprobe(web)
    duration = probed["duration"] or 0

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

    # Zero-copy export to Nextcloud (write to host-mounted Nextcloud dir,
    # atomic .part -> .mp4 rename, www-data ownership, .scan-trigger file).
    if os.environ.get("NEXTCLOUD_EXPORT_ENABLED", "") == "true":
        target_dir = os.environ.get(
            "NEXTCLOUD_RECORDINGS_PATH",
            "/srv/nextcloud/data/recordings-publisher/files/Webinars",
        )
        try:
            os.makedirs(target_dir, exist_ok=True)
            target_path = os.path.join(target_dir, base + ".mp4")
            tmp_path = target_path + ".part"
            shutil.copy2(web, tmp_path)
            os.chmod(tmp_path, 0o664)
            try:
                uid = int(os.environ.get("NEXTCLOUD_UID", "33"))
                gid = int(os.environ.get("NEXTCLOUD_GID", "33"))
                os.chown(tmp_path, uid, gid)
            except (ValueError, PermissionError):
                pass
            os.replace(tmp_path, target_path)
            Path(target_path + ".scan-trigger").touch(exist_ok=True)
        except OSError as exc:
            log("Nextcloud export skipped (%s)" % exc)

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



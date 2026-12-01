#!/usr/bin/env python3
"""
Publisher: turns a finished recording into what the portal can list.

The worker leaves ``<OUTPUT_DIR>/<room>/rec-*.mp4`` behind. Raw MP4 is not
publishable as-is: the archive needs a stable name, a poster frame, a
downloadable audio track and an index that the portal can read without
scanning the disk on every request.

Responsibilities, in order:

  1. wait until the file stops growing AND ffprobe can read a duration
     (a file that just got its ``moov`` atom is still unwritable for a moment);
  2. probe streams -- a recording without an audio or a video stream is
     reported, not silently published as a broken player;
  3. extract MP3 and a JPG poster with FFmpeg;
  4. move everything into ``<PUBLIC_DIR>/<room>/`` atomically;
  5. rewrite ``<PUBLIC_DIR>/index.json`` for the portal.

Nothing here deletes source files: the worker directory is the fallback if
publication is interrupted.
"""

import json
import os
import shutil
import subprocess
import sys
import time

OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/output")
PUBLIC_DIR = os.environ.get("PUBLIC_DIR", "/public")
DOMAIN = os.environ.get("DOMAIN", "")
LANG = os.environ.get("INSTALL_LANGUAGE", "ru")
POLL = float(os.environ.get("POLL_INTERVAL", "5"))
STABLE_FOR = float(os.environ.get("STABLE_SECONDS", "10"))
INDEX_LOCK = os.path.join(PUBLIC_DIR, ".index.lock")


def log(msg):
    sys.stdout.write("%s [publisher] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def ffprobe(path):
    """Probe one file once and return everything the page needs.

    The portal has no ffmpeg in its image on purpose, so the width/height and
    the audio codec shown next to each recording are recorded here, at publish
    time, and handed over through index.json.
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


def safe(name):
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)


def extract(mp4, target_dir, base):
    """MP3 + JPG. Failures are logged, not fatal: a video without a poster is
    still a usable recording."""
    mp3 = os.path.join(target_dir, base + ".mp3")
    jpg = os.path.join(target_dir, base + ".jpg")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", mp4,
                    "-vn", "-acodec", "libmp3lame", "-q:a", "4", mp3],
                   capture_output=True, timeout=1800)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "1",
                    "-i", mp4, "-frames:v", "1", "-q:v", "3", jpg],
                   capture_output=True, timeout=300)
    return (mp3 if os.path.isfile(mp3) else None,
            jpg if os.path.isfile(jpg) else None)


def read_index():
    path = os.path.join(PUBLIC_DIR, "index.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def write_index(entries):
    """Write through a temp file: the portal may be reading while we write."""
    path = os.path.join(PUBLIC_DIR, "index.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    os.chmod(path, 0o644)


def publish(mp4):
    if not os.path.isfile(mp4 + ".ready"):
        return False
    room = os.path.basename(os.path.dirname(mp4))
    probed = ffprobe(mp4)
    duration, types = probed["duration"], probed["types"]
    if not duration:
        log("SKIP %s: ffprobe cannot read a duration (no moov yet or broken file)" % mp4)
        return False

    base = os.path.splitext(os.path.basename(mp4))[0]
    target = os.path.join(PUBLIC_DIR, safe(room))
    os.makedirs(target, exist_ok=True)

    final_mp4 = os.path.join(target, base + ".mp4")
    tmp = final_mp4 + ".tmp"
    shutil.copy2(mp4, tmp)
    os.replace(tmp, final_mp4)
    mapping = os.path.join(os.path.dirname(mp4), "room.json")
    if os.path.isfile(mapping):
        shutil.copy2(mapping, os.path.join(target, "room.json"))
    os.chmod(final_mp4, 0o644)

    mp3, jpg = extract(final_mp4, target, base)
    has_audio = "audio" in types
    has_video = "video" in types
    if not has_audio:
        log("WARN %s has no audio stream -- check the pulse sink in the worker" % base)
    if not has_video:
        log("WARN %s has no video stream -- check x11grab / Xvfb" % base)

    entry = {
        "room_id": room,
        "file": "%s/%s.mp4" % (safe(room), base),
        "mp3": ("%s/%s.mp3" % (safe(room), base)) if mp3 else None,
        "jpg": ("%s/%s.jpg" % (safe(room), base)) if jpg else None,
        "bytes": os.path.getsize(final_mp4),
        "duration": round(duration, 1),
        "has_audio": has_audio,
        "has_video": has_video,
        "width": probed["width"],
        "height": probed["height"],
        "audio_codec": probed["audio_codec"],
        "published_at": int(time.time()),
    }

    entries = [e for e in read_index() if e.get("file") != entry["file"]]
    entries.append(entry)
    entries.sort(key=lambda e: e.get("published_at", 0), reverse=True)
    write_index(entries)
    rebuild_page()
    log("published %s (%ds, %s bytes, audio=%s video=%s)"
        % (entry["file"], entry["duration"], entry["bytes"], has_audio, has_video))
    return True


def rebuild_page():
    """Пересобрать статическую страницу архива.

    Монолитная сборка писала index.html при каждой публикации, и страница
    всегда была актуальной без сервера. Здесь то же самое: публикатор —
    единственный, кто знает, что появился новый файл, значит он и обновляет
    страницу. Ошибка страницы не отменяет публикацию: файл уже на месте.
    """
    try:
        import recordings_page
        path, rooms, recs = recordings_page.build(PUBLIC_DIR, lang=LANG)
        log("page rebuilt: %s (%d rooms, %d recordings)" % (path, rooms, recs))
        return True
    except Exception as exc:  # noqa: BLE001 - публикация важнее страницы
        log("page rebuild failed: %s" % exc)
        return False


def already_published(mp4):
    room = safe(os.path.basename(os.path.dirname(mp4)))
    base = os.path.splitext(os.path.basename(mp4))[0]
    rel = room + "/" + base + ".mp4"
    return os.path.isfile(os.path.join(PUBLIC_DIR,rel)) and any(e.get("file")==rel for e in read_index())


def main():
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    log("watching %s (public %s)" % (OUTPUT_DIR, PUBLIC_DIR))
    # На старте страница могла отстать от каталога (рестарт, ручная копия файлов).
    rebuild_page()
    seen = set()
    while True:
        try:
            for room in sorted(os.listdir(OUTPUT_DIR)):
                room_dir = os.path.join(OUTPUT_DIR, room)
                if not os.path.isdir(room_dir):
                    continue
                if room.startswith('.') or room == '_debug':
                    continue
                for name in sorted(os.listdir(room_dir)):
                    if not name.endswith(".mp4"):
                        continue
                    mp4 = os.path.join(room_dir, name)
                    if mp4 in seen or already_published(mp4):
                        continue
                    # a file still being written must not enter `seen`
                    if publish(mp4):
                        seen.add(mp4)
        except (OSError, subprocess.SubprocessError) as exc:
            log("scan error: %s" % exc)
        time.sleep(POLL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped")

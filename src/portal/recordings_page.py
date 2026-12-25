#!/usr/bin/env python3
"""
Recordings archive page: one renderer for the live portal, the static
index.html and manual regeneration.

Backported from addons/plugin-recorder-nginx 3.4.1-rc8 (src/portal/
recordings_page.py) and adapted to the flat layout of the monolith:

  public/
    rec-<ms><worker>.meta          {room_id, started_at, duration, ...}
    rec-<ms><worker>_web.mp4
    rec-<ms><worker>_audio.mp3
    rec-<ms><worker>_frame.jpg

Properties (rc8):
  * the render has no per-request dependencies: metadata is read from
    .meta files, which the publisher enriches with ffprobe data on publish;
  * the live portal (Flask) calls render() inside try/except and falls back
    to the static index.html instead of a 500 on any error;
  * the same module is the CLI, so the publisher, the installer or an
    operator can rebuild the page without containers:

    python3 recordings_page.py --public /opt/element-stack/public \\
                                --out /opt/element-stack/public/index.html

Localization: English strings are the canonical in-code fallback. Russian
translations live in locales/ru.json (keyed by the English strings) and are
loaded at runtime; the code itself never contains Russian text.
"""

import argparse
import datetime
import html
import json
import os
import re
import sys

# English canonical strings.
LANGS = {
    "en": {
        "title": "Call recordings",
        "total": "recordings total:",
        "recs": "recording(s)",
        "empty": "No recordings yet.",
        "audio": "audio",
        "no_audio": "NO AUDIO",
        "dl_video": "download video",
        "dl_audio": "audio only",
        "dl_frame": "download frame",
        "when_fallback": "date unknown",
        "logout": "sign out",
        "admin": "Server admin",
        "room_admin": "Room admin",
        "orphan": "Recordings without a room",
    },
}

_LOCALES = {}


def load_locale(lang, locale_dir=None):
    """Load an extra language table from <locale_dir>/<lang>.json.

    The table maps the English strings above to the target language. The
    directory is taken from RECORDINGS_LOCALE_DIR, or searched next to this
    module (../locales) as a fallback. Missing files are not an error: the
    page then renders in English.
    """
    if lang in _LOCALES:
        return _LOCALES[lang]
    table = {}
    candidates = []
    if locale_dir:
        candidates.append(locale_dir)
    env_dir = os.environ.get("RECORDINGS_LOCALE_DIR")
    if env_dir:
        candidates.append(env_dir)
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(os.path.dirname(here), "locales"))
    candidates.append(os.path.join(here, "locales"))
    for directory in candidates:
        if not directory:
            continue
        path = os.path.join(directory, lang + ".json")
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data:
                table = {str(k): str(v) for k, v in data.items()}
                _LOCALES[lang] = table
                return table
        except (OSError, ValueError):
            continue
    # Nothing loaded: return the empty table but do not cache the failure,
    # so a later call with an explicit locale_dir can still succeed.
    return table


_MS_TS = re.compile(r"(\d{13})")
_SAFE = re.compile(r"^rec-[A-Za-z0-9_.\-]+$")
_EXT_KIND = (("_web.mp4", "mp4"), ("_audio.mp3", "mp3"), ("_frame.jpg", "jpg"))
_META_KEYS = ("room_id", "room_name", "started_at", "ended_at", "started_by",
              "duration", "width", "height", "audio_codec", "has_audio")

CSS = """
:root{--bg:#0d1117;--fg:#e6edf3;--dim:#8b949e;--acc:#58a6ff;--card:#161b22;--line:#21262d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
 font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:24px 20px 60px}
header{display:flex;flex-wrap:wrap;gap:16px;align-items:center;justify-content:space-between;
 padding:18px 22px;background:#161b22;border:1px solid var(--line);border-radius:10px}
h1{margin:0;font-size:20px;font-weight:600}
.who{color:#d29922;font-size:13px}
.who a{color:var(--acc);text-decoration:none;margin-left:8px}
.count{color:var(--dim);font-size:13px;margin:22px 0 8px}
.room{border-bottom:1px solid var(--line);padding:18px 0 6px}
.room h2{margin:0;font-size:17px;font-weight:600}
.room-meta{color:var(--dim);font-size:12.5px;margin:4px 0 14px}
.room-meta code{background:#21262d;padding:1px 6px;border-radius:4px;font-size:12px}
.rec{margin:0 0 26px}
.when{font-weight:600;font-size:14.5px;margin-bottom:2px}
.meta{color:var(--dim);font-size:12.5px;margin-bottom:8px}
.meta .ok{color:#3fb950}
.meta .no{color:#f85149}
video{width:100%;max-width:820px;display:block;background:#000;border-radius:8px;
 border:1px solid var(--line)}
audio{width:100%;max-width:820px}
.links{margin-top:8px;font-size:13px}
.links a{color:var(--acc);text-decoration:none;margin-right:14px}
.links a:hover{text-decoration:underline}
.empty{color:var(--dim);padding:40px 0}
footer{color:#484f58;font-size:12px;margin-top:34px}
"""


def t(lang, key):
    """English is the canonical fallback; other languages come from locale
    tables loaded at runtime (never stored in the code)."""
    base = LANGS["en"].get(key, key)
    if lang and lang != "en" and lang not in LANGS:
        table = load_locale(lang)
        if key in table:
            return table[key]
    return base


def human(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def human_duration(seconds):
    try:
        seconds = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return "%d:%02d:%02d" % (hours, minutes, secs) if hours else "%d:%02d" % (minutes, secs)


def parse_range(range_header, size):
    """Parse a single HTTP 'Range: bytes=' header against `size`.

    Returns an inclusive (start, end) pair for one byte range, or None when
    the request must fall back to the full 200 response (missing, non-byte
    or multi-range requests). Raises ValueError for a syntactically valid
    range that lies entirely outside the file - the caller answers with
    HTTP 416. This is what lets Chrome seek inside a recording: without
    Accept-Ranges/206 support the <video> element could not read past the
    first fragment and capped playback at 0:16 of a 219s file. The helper
    lives here so the portal (recordings-auth) and any other server of the
    same files share one parser.
    """
    if not range_header or not range_header.startswith("bytes=") \
            or "," in range_header:
        return None
    spec = range_header[len("bytes="):].strip()
    if "-" not in spec:
        return None
    first, last = spec.split("-", 1)
    first, last = first.strip(), last.strip()
    if first == "":
        if not last.isdigit():
            return None
        length = int(last)
        if size <= 0:
            raise ValueError("empty file")
        if length <= 0:
            raise ValueError("empty suffix range")
        return (max(0, size - length), size - 1)
    if not first.isdigit():
        return None
    start = int(first)
    if start >= size:
        raise ValueError("start beyond end of file")
    if last == "":
        return (start, size - 1)
    if not last.isdigit():
        return None
    end = min(int(last), size - 1)
    if end < start:
        return None
    return (start, end)


def when_text(base, mtime, lang):
    """The timestamp comes from the file name: it is the moment the call
    started, not when publication finished, and it survives archive copies."""

    m = _MS_TS.search(base or "")
    if m:
        try:
            stamp = datetime.datetime.fromtimestamp(int(m.group(1)) / 1000.0)
            return stamp.strftime("%d.%m.%Y %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            pass
    try:
        return datetime.datetime.fromtimestamp(int(mtime)).strftime("%d.%m.%Y %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return t(lang, "when_fallback")


def base_of(name):
    """rec-<ms><worker>_web.mp4 -> rec-<ms><worker>; None for foreign names."""
    for suffix, _kind in _EXT_KIND:
        if name.endswith(suffix):
            base = name[: -len(suffix)]
            return base if _SAFE.match(base) else None
    return None


def load_meta(public_dir, base):
    path = os.path.join(public_dir, base + ".meta")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
        return {k: data[k] for k in _META_KEYS if data.get(k) is not None}
    except (OSError, ValueError):
        return {}


def scan(public_dir):
    """All published recordings, newest first: base -> {mp4,mp3,jpg,meta,...}."""
    records = {}
    try:
        names = sorted(os.listdir(public_dir))
    except OSError:
        return []
    for name in names:
        found = None
        for suffix, kind in _EXT_KIND:
            if name.endswith(suffix):
                found = base_of(name)
                break
        if not found:
            continue
        path = os.path.join(public_dir, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        rec = records.setdefault(found, {"base": found, "mtime": 0,
                                        "mp4": None, "mp3": None, "jpg": None})
        rec[kind] = name
        rec["mtime"] = max(rec["mtime"], int(stat.st_mtime))
        if kind == "mp4":
            rec["bytes"] = stat.st_size
    for rec in records.values():
        rec.setdefault("bytes", 0)
        rec["meta"] = load_meta(public_dir, rec["base"])
    return sorted(records.values(), key=lambda r: r["mtime"], reverse=True)


def group(public_dir, lang="ru", room_names=None, entries=None):
    """Recordings -> groups by room. `room_names` (room_id -> name) is
    provided by the live portal; the static page falls back to the .meta
    name, otherwise the room id."""
    room_names = room_names or {}
    groups, orphan = {}, []
    for rec in (entries if entries is not None else scan(public_dir)):
        main = rec.get("mp4") or rec.get("mp3") or rec.get("jpg")
        if not main:
            continue
        meta = rec.get("meta") or {}
        room_id = meta.get("room_id")
        if not isinstance(room_id, str) or not room_id.startswith("!"):
            room_id = ""
        item = {
            "base": rec["base"],
            "when": when_text(rec["base"], rec["mtime"], lang),
            "mtime": rec["mtime"],
            "bytes": rec.get("bytes") or 0,
            "duration": human_duration(meta.get("duration")),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "audio_codec": meta.get("audio_codec"),
            "has_audio": meta.get("has_audio"),
            "mp4": rec.get("mp4") or "",
            "mp3": rec.get("mp3") or "",
            "jpg": rec.get("jpg") or "",
        }
        if room_id:
            bucket = groups.setdefault(room_id, {
                "room_id": room_id,
                "room_name": room_names.get(room_id) or meta.get("room_name") or room_id,
                "recordings": [],
            })
            bucket["recordings"].append(item)
        else:
            orphan.append(item)

    ordered = sorted(groups.values(),
                     key=lambda g: (not g["room_name"], str(g["room_name"]).lower()))
    for bucket in ordered:
        bucket["recordings"].sort(key=lambda r: r["mtime"], reverse=True)
    if orphan:
        ordered.append({"room_id": "", "room_name": "", "orphan": True,
                        "recordings": sorted(orphan, key=lambda r: r["mtime"], reverse=True)})
    return ordered


def render_card(rec, lang):
    bits = []
    if rec["duration"]:
        bits.append(html.escape(rec["duration"]))
    if rec["width"] and rec["height"]:
        bits.append("%sx%s" % (html.escape(str(rec["width"])), html.escape(str(rec["height"]))))
    size = human(rec["bytes"])
    if size:
        bits.append(html.escape(size))
    if rec["audio_codec"]:
        bits.append("<span class='ok'>%s %s</span>"
                    % (html.escape(t(lang, "audio")), html.escape(str(rec["audio_codec"]))))
    elif rec["has_audio"] is False:
        bits.append("<span class='no'>%s</span>" % html.escape(t(lang, "no_audio")))

    player = ""
    if rec["mp4"]:
        poster = (" poster='%s'" % html.escape(rec["jpg"])) if rec["jpg"] else ""
        player = ("<video controls preload='metadata'%s><source src='%s' type='video/mp4'></video>"
                  % (poster, html.escape(rec["mp4"])))
    elif rec["mp3"]:
        player = ("<audio controls preload='metadata'><source src='%s' type='audio/mpeg'></audio>"
                  % html.escape(rec["mp3"]))

    links = []
    if rec["mp4"]:
        links.append("<a href='%s' download>%s</a>"
                     % (html.escape(rec["mp4"]), html.escape(t(lang, "dl_video"))))
    if rec["mp3"]:
        links.append("<a href='%s' download>%s</a>"
                     % (html.escape(rec["mp3"]), html.escape(t(lang, "dl_audio"))))
    if rec["jpg"]:
        links.append("<a href='%s' download>%s</a>"
                     % (html.escape(rec["jpg"]), html.escape(t(lang, "dl_frame"))))

    return ("<div class='rec'><div class='when'>%s</div>"
            "<div class='meta'>%s</div>%s"
            "<div class='links'>%s</div></div>"
            % (html.escape(rec["when"]), " &middot; ".join(bits), player, "".join(links)))


def render(groups, lang="ru", user="", role="admin", logout_link="", title=None):
    """The page itself. The live portal passes user/role/logout_link; the
    static page passes nothing."""
    total = sum(len(g["recordings"]) for g in groups)
    who = ""
    if user:
        crown = "&#128081; " if role == "admin" else "&#128100; "
        who = ("<div class='who'>%s%s &middot; %s"
               % (crown, html.escape(role), html.escape(user)))
        if logout_link:
            who += " &middot; <a href='%s'>%s</a>" % (html.escape(logout_link),
                                                       html.escape(t(lang, "logout")))
        who += "</div>"

    sections = []
    for bucket in groups:
        if bucket.get("orphan"):
            heading = "&#9888; %s" % html.escape(t(lang, "orphan"))
            meta_line = "%d %s" % (len(bucket["recordings"]), html.escape(t(lang, "recs")))
        else:
            label = bucket["room_name"] or bucket["room_id"]
            heading = "&#128172; %s" % html.escape(str(label))
            meta_line = ("%d %s &middot; <code>%s</code>"
                         % (len(bucket["recordings"]), html.escape(t(lang, "recs")),
                            html.escape(bucket["room_id"])))
        cards = "".join(render_card(r, lang) for r in bucket["recordings"])
        sections.append("<section class='room'><h2>%s</h2>"
                        "<p class='room-meta'>%s</p>%s</section>"
                        % (heading, meta_line, cards))

    body = "".join(sections) or "<div class='empty'>%s</div>" % html.escape(t(lang, "empty"))
    return ("<!doctype html><html lang='%(lang)s'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%(title)s</title><style>%(css)s</style></head><body><div class='wrap'>"
            "<header><div><h1>&#127909; %(title)s</h1></div>%(who)s</header>"
            "<div class='count'>%(total)s %(n)d</div>%(body)s"
            "<footer>Matrix Element Call Recorder</footer></div></body></html>"
            % {"lang": lang, "title": html.escape(title or t(lang, "title")),
               "css": CSS, "who": who, "total": html.escape(t(lang, "total")),
               "n": total, "body": body})


def build(public_dir, out_path=None, lang="ru", locale_dir=None):
    """Write the static page. Returns (path, rooms, recordings)."""
    if locale_dir:
        load_locale(lang, locale_dir)
    out_path = out_path or os.path.join(public_dir, "index.html")
    groups = group(public_dir, lang)
    page = render(groups, lang=lang)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(page)
    os.replace(tmp, out_path)
    return out_path, len([g for g in groups if not g.get("orphan")]), \
        sum(len(g["recordings"]) for g in groups)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the recordings archive page")
    parser.add_argument("--public", default=os.environ.get("PUBLIC_DIR", "/public"))
    parser.add_argument("--out", default="")
    parser.add_argument("--lang", default=os.environ.get("INSTALL_LANGUAGE", "ru"))
    args = parser.parse_args(argv)
    path, rooms, recs = build(args.public, args.out or None, args.lang)
    print("page: %s (%d rooms, %d recordings)" % (path, rooms, recs))
    return 0


if __name__ == "__main__":
    sys.exit(main())




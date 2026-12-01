#!/usr/bin/env python3
"""
Recordings archive page: the monolithic installer's template, as a module.

Why this file exists
--------------------
The monolithic build shipped a *generated static* page: it walked the published
directory, grouped files by room, and wrote one index.html. That page never
failed, because there was nothing to fail at request time. The nginx edition
first served a dynamic Flask page, and that page could (and did) return 500 --
one undefined cache in a helper was enough to take the whole archive down.

This module restores the monolith's contract with two properties:

  * it renders the same layout the monolithic page had (room groups, poster,
    inline player, "download video / audio only"), so an installation that
    migrated from the monolith sees no regression;
  * it has no request-time dependencies. The portal calls render() inside a
    try/except and can always fall back to the static file this module writes,
    so a rendering bug degrades to a stale page instead of a 500.

It is also a CLI, so the installer (and an operator with a broken portal) can
regenerate the page with no container involved:

    python3 recordings_page.py --public /matrix/recorder-plugin/public \
                               --out /matrix/recorder-plugin/public/index.html
"""

import argparse
import datetime
import html
import json
import os
import re
import sys
import urllib.parse

LANGS = {
    "ru": {
        "title": "Записи звонков",
        "total": "всего записей:",
        "recs": "запис(ей)",
        "empty": "Записей пока нет.",
        "audio": "звук",
        "no_audio": "ЗВУКА НЕТ",
        "dl_video": "скачать видео",
        "dl_audio": "только звук",
        "dl_frame": "скачать кадр",
        "when_fallback": "дата неизвестна",
        "logout": "выйти",
        "admin": "Серверный админ",
        "room_admin": "Админ комнаты",
        "orphan": "Записи без привязки к комнате",
    },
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

_FNAME_TS = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T_](\d{2})[-:](\d{2})[-:](\d{2})")
_SAFE = re.compile(r"^[A-Za-z0-9_.\-/]+$")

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
.links{margin-top:8px;font-size:13px}
.links a{color:var(--acc);text-decoration:none;margin-right:14px}
.links a:hover{text-decoration:underline}
.empty{color:var(--dim);padding:40px 0}
footer{color:#484f58;font-size:12px;margin-top:34px}
"""


def t(lang, key):
    return LANGS.get(lang, LANGS["ru"]).get(key, key)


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


def when_text(base, mtime, lang):
    """Filename timestamp first: it is the moment the call started, not the
    moment publishing finished, and it survives a copied archive."""
    m = _FNAME_TS.search(base or "")
    if m:
        try:
            return datetime.datetime(*[int(x) for x in m.groups()]).strftime("%d.%m.%Y %H:%M:%S")
        except ValueError:
            pass
    try:
        return datetime.datetime.fromtimestamp(int(mtime)).strftime("%d.%m.%Y %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return t(lang, "when_fallback")


def load_meta(public_dir):
    """index.json written by the publisher: relative path -> probe metadata."""
    out = {}
    try:
        with open(os.path.join(public_dir, "index.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return out
    for entry in data if isinstance(data, list) else []:
        rel = (entry or {}).get("file") or ""
        if rel:
            out[rel] = entry
    return out


def scan(public_dir):
    """All published media, newest first, as one dict per file."""
    files = []
    if not os.path.isdir(public_dir):
        return files
    for root, dirs, names in os.walk(public_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(names):
            if not name.lower().endswith((".mp4", ".mp3", ".jpg")):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, public_dir).replace(os.sep, "/")
            if not _SAFE.match(rel):
                continue
            try:
                size = os.path.getsize(path)
                mtime = int(os.path.getmtime(path))
            except OSError:
                continue
            files.append({
                "rel": rel,
                "name": name,
                "room_dir": rel.split("/")[0] if "/" in rel else "",
                "bytes": size,
                "mtime": mtime,
            })
    files.sort(key=lambda e: e["mtime"], reverse=True)
    return files


def room_id_from_dir(public_dir, room_dir):
    """Published dirs are named after the room id; room.json is authoritative
    when the directory name was sanitised."""
    if not room_dir:
        return ""
    meta = os.path.join(public_dir, room_dir, "room.json")
    try:
        with open(meta, encoding="utf-8") as fh:
            rid = json.load(fh).get("room_id") or ""
        if rid.startswith("!") and ":" in rid:
            return rid
    except (OSError, ValueError, AttributeError):
        pass
    if room_dir.startswith("!"):
        return room_dir
    parts = room_dir.split("_", 1)
    if len(parts) == 2 and parts[1]:
        return "!%s:%s" % (parts[0], parts[1])
    return ""


def room_name(public_dir, room_dir):
    for name in ("room.json",):
        try:
            with open(os.path.join(public_dir, room_dir, name), encoding="utf-8") as fh:
                data = json.load(fh)
            for key in ("room_name", "name"):
                value = (data or {}).get(key)
                if value:
                    return str(value)
        except (OSError, ValueError, AttributeError):
            pass
    return ""


def group(public_dir, lang="ru", limit=None):
    """Files -> recordings (mp4/mp3/jpg share a base name) -> room groups."""
    metas = load_meta(public_dir)
    records = {}
    for entry in scan(public_dir):
        base, ext = os.path.splitext(entry["name"])
        key = (entry["room_dir"], base)
        rec = records.setdefault(key, {
            "room_dir": entry["room_dir"], "base": base, "mtime": 0,
            "mp4": None, "mp3": None, "jpg": None,
        })
        rec["mtime"] = max(rec["mtime"], entry["mtime"])
        ext = ext.lower()
        if ext in (".mp4", ".mp3", ".jpg"):
            rec[ext[1:]] = entry

    groups = {}
    orphan = []
    for rec in sorted(records.values(), key=lambda r: r["mtime"], reverse=True):
        if limit and len(rec) and sum(len(g["recordings"]) for g in groups.values()) >= limit:
            break
        main = rec["mp4"] or rec["mp3"] or rec["jpg"]
        if not main:
            continue
        meta = metas.get(main["rel"]) or {}
        item = {
            "base": rec["base"],
            "when": when_text(rec["base"], rec["mtime"], lang),
            "mtime": rec["mtime"],
            "bytes": main["bytes"],
            "duration": human_duration(meta.get("duration")),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "audio_codec": meta.get("audio_codec"),
            "has_audio": meta.get("has_audio"),
            "mp4": rec["mp4"]["rel"] if rec["mp4"] else "",
            "mp3": rec["mp3"]["rel"] if rec["mp3"] else "",
            "jpg": rec["jpg"]["rel"] if rec["jpg"] else "",
        }
        rid = room_id_from_dir(public_dir, rec["room_dir"])
        if rid:
            bucket = groups.setdefault(rid, {
                "room_id": rid,
                "room_dir": rec["room_dir"],
                "room_name": room_name(public_dir, rec["room_dir"]),
                "recordings": [],
            })
            bucket["recordings"].append(item)
        else:
            orphan.append(item)

    # Комнаты с названием идут первыми: безымянная комната сортировалась бы по
    # "!", раньше всех, и заголовок страницы начинался бы с id.
    ordered = sorted(groups.values(),
                     key=lambda g: (not g["room_name"],
                                    (g["room_name"] or g["room_id"]).lower()))
    for bucket in ordered:
        bucket["recordings"].sort(key=lambda r: r["mtime"], reverse=True)
    if orphan:
        ordered.append({"room_id": "", "room_dir": "", "room_name": "",
                        "orphan": True, "recordings": orphan})
    return ordered


def href(rel, prefix=""):
    return prefix + "files/" + urllib.parse.quote(rel)


def render_card(rec, lang, prefix):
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
        poster = (" poster='%s'" % href(rec["jpg"], prefix)) if rec["jpg"] else ""
        player = ("<video controls preload='metadata'%s><source src='%s' type='video/mp4'></video>"
                  % (poster, href(rec["mp4"], prefix)))
    elif rec["mp3"]:
        player = ("<audio controls preload='metadata' style='width:100%%;max-width:820px'>"
                  "<source src='%s' type='audio/mpeg'></audio>" % href(rec["mp3"], prefix))

    links = []
    if rec["mp4"]:
        links.append("<a href='%s' download>%s</a>"
                     % (href(rec["mp4"], prefix), html.escape(t(lang, "dl_video"))))
    if rec["mp3"]:
        links.append("<a href='%s' download>%s</a>"
                     % (href(rec["mp3"], prefix), html.escape(t(lang, "dl_audio"))))
    if rec["jpg"]:
        links.append("<a href='%s' download>%s</a>"
                     % (href(rec["jpg"], prefix), html.escape(t(lang, "dl_frame"))))

    return ("<div class='rec'><div class='when'>%s</div>"
            "<div class='meta'>%s</div>%s"
            "<div class='links'>%s</div></div>"
            % (html.escape(rec["when"]), " &middot; ".join(bits), player, "".join(links)))


def render(groups, lang="ru", user="", role="admin", prefix="", logout_link="",
           title=None):
    """The page itself. `prefix` is prepended to file URLs so the same markup
    works both as /recordings/index.html and as a standalone file."""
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
            heading = "&#128172; %s" % html.escape(label)
            meta_line = ("%d %s &middot; <code>%s</code>"
                         % (len(bucket["recordings"]), html.escape(t(lang, "recs")),
                            html.escape(bucket["room_id"])))
        cards = "".join(render_card(r, lang, prefix) for r in bucket["recordings"])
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


def build(public_dir, out_path=None, lang="ru", prefix=""):
    """Write the static page. Returns (path, group count, recording count)."""
    out_path = out_path or os.path.join(public_dir, "index.html")
    groups = group(public_dir, lang)
    page = render(groups, lang=lang, prefix=prefix)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(page)
    os.replace(tmp, out_path)
    return out_path, len(groups), sum(len(g["recordings"]) for g in groups)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the recordings archive page")
    parser.add_argument("--public", default=os.environ.get("PUBLIC_DIR", "/public"))
    parser.add_argument("--out", default="")
    parser.add_argument("--lang", default=os.environ.get("INSTALL_LANGUAGE", "ru"))
    parser.add_argument("--prefix", default="")
    args = parser.parse_args(argv)
    path, rooms, recs = build(args.public, args.out or None, args.lang, args.prefix)
    print("page: %s (%d rooms, %d recordings)" % (path, rooms, recs))
    return 0


if __name__ == "__main__":
    sys.exit(main())

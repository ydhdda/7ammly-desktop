"""7ammly for Windows: the same Flask app as the home server (core.py is a copy of app.py, unchanged),
adapted for one person on one PC:
  - files land in Downloads\\7ammly (or a folder the user picks) and show up in the Downloads tab
  - any web page can be tried; pages yt-dlp can't read are scanned for videos to pick from
  - clipboard links, links from the browser extension, and a built-in yt-dlp updater
Only 127.0.0.1 is served, and every request must carry this run's secret (cookie or header)."""
import base64
import hashlib
import html as htmllib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile

import paths as P

P.setup()

import core  # noqa: E402  (after setup: PATH and yt-dlp version)
import requests  # noqa: E402
import yt_dlp  # noqa: E402
from flask import Response, jsonify, request, send_file  # noqa: E402

app = core.app
TOKEN = secrets.token_urlsafe(24)
VERSION = "1.0.1"
on_link = None        # set by main.py: show a link in the window (from the extension or a second launch)
on_restart = None     # set by main.py: restart the app (after a yt-dlp update)
on_pick_folder = None  # set by main.py: folder picker
on_update = None      # set by main.py: run a downloaded installer and close the app
RELEASES = "https://api.github.com/repos/ydhdda/7ammly-desktop/releases/latest"

# ---------------------------------------------------------------- paths: everything private goes to %LOCALAPPDATA%\7ammly
core.BASE = P.DATA                      # cookies-*.txt, recent.json etc. are looked up here
core.TMP = os.path.join(P.DATA, "tmp")
core.COOKIES = os.path.join(P.DATA, "cookies.txt")
core.POT_HOME = os.path.join(P.DATA, "no-pot-provider")
core.RECENT = os.path.join(P.DATA, "recent.json")
core.USAGE = os.path.join(P.DATA, "usage.json")
THUMBS = os.path.join(P.DATA, "thumbs")
LIBDB = os.path.join(P.DATA, "library.json")
SETTINGS = P.load_settings()

# ---------------------------------------------------------------- server-only features switched off
core.UNSUPPORTED = "That doesn't look like a web link."
core.NEEDS_LOGIN = "This site only shows that to signed-in people."


def is_supported(url):
    """Any public http(s) page: yt-dlp tries it, and if it can't, the page is scanned for videos."""
    m = re.match(r"^https?://([^/\s:@]+)(:\d+)?(/|$|\?)", url or "", re.I)
    return bool(m) and "." in m.group(1)


core.is_supported = is_supported


def out_dir():
    d = SETTINGS.get("out") or os.path.join(P.downloads_dir(), "7ammly")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- the Downloads tab: files in the downloads folder
MEDIA_EXT = {"mp4": "video", "m4v": "video", "mov": "video", "webm": "video", "mkv": "video",
             "mp3": "audio", "m4a": "audio", "aac": "audio", "wav": "audio", "opus": "audio", "flac": "audio",
             "jpg": "photo", "jpeg": "photo", "png": "photo", "webp": "photo", "gif": "photo", "avif": "photo"}
MIME = {"mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "mkv": "video/x-matroska",
        "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "wav": "audio/wav", "opus": "audio/ogg", "flac": "audio/flac",
        "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}
lib_lock = threading.Lock()


def load_db():
    try:
        with open(LIBDB, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_db(db):
    tmp = LIBDB + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False)
    os.replace(tmp, LIBDB)


def rel(path):
    return os.path.relpath(path, out_dir()).replace("\\", "/")


def item_id(relpath):
    return hashlib.sha1(relpath.lower().encode("utf-8")).hexdigest()[:16]


def scan():
    """Media files in the downloads folder (and one level of subfolders, for playlists): relpath -> full path."""
    root, found = out_dir(), {}
    for dirpath, dirs, files in os.walk(root):
        depth = os.path.relpath(dirpath, root).count(os.sep) + (0 if dirpath == root else 1)
        if depth >= 1:
            dirs[:] = []
        for f in files:
            if f.rsplit(".", 1)[-1].lower() in MEDIA_EXT and not f.startswith((".", "~")) and not f.endswith(".part"):
                p = os.path.join(dirpath, f)
                found[rel(p)] = p
    return found


def probe(path):
    """(duration seconds, video height) with one ffprobe call."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=height,codec_type",
                              "-of", "json", path], capture_output=True, text=True, timeout=20).stdout
        j = json.loads(out or "{}")
        h = max((s.get("height") or 0 for s in j.get("streams", []) if s.get("codec_type") == "video"), default=0)
        return float(j.get("format", {}).get("duration") or 0), h or None
    except Exception:  # noqa: BLE001
        return 0, None


def thumb_path(iid):
    return os.path.join(THUMBS, iid + ".jpg")


def make_thumb(path, iid, kind, duration=0):
    """A small JPEG for the grid: a frame from a video, the cover of a song, or the photo itself."""
    os.makedirs(THUMBS, exist_ok=True)
    out = thumb_path(iid)
    if kind == "video":
        at = ["-ss", f"{min(max(duration * 0.1, 0), 30):.2f}"] if duration else []
        cmd = ["ffmpeg", "-y", "-v", "error", *at, "-i", path, "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", out]
    else:   # audio cover art, or a photo
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0", "-frames:v", "1", "-vf", "scale='min(480,iw)':-2",
               "-q:v", "4", out]
    try:
        subprocess.run(cmd, capture_output=True, timeout=60)
    except Exception:  # noqa: BLE001
        pass
    return os.path.isfile(out)


thumbs_busy = set()


def thumbs_later(todo):
    def work():
        for path, iid, kind, dur in todo:
            make_thumb(path, iid, kind, dur)
            thumbs_busy.discard(iid)
    threading.Thread(target=work, daemon=True).start()


def lib_items():
    files = scan()
    with lib_lock:
        db = load_db()
        changed, todo, items = False, [], []
        for r, p in files.items():
            try:
                st = os.stat(p)
            except OSError:
                continue
            ext = r.rsplit(".", 1)[-1].lower()
            kind = MEDIA_EXT[ext]
            m = db.get(r) or {}
            if m.get("size") != st.st_size or m.get("mtime") != int(st.st_mtime):   # new or changed: read it again
                dur, h = probe(p) if kind != "photo" else (0, None)
                m.update(size=st.st_size, mtime=int(st.st_mtime), duration=dur, height=h)
                m.setdefault("created", st.st_mtime * 1000)
                db[r] = m
                changed = True
            iid = item_id(r)
            has_thumb = os.path.isfile(thumb_path(iid))
            if not has_thumb and iid not in thumbs_busy and not m.get("nothumb"):
                thumbs_busy.add(iid)
                todo.append((p, iid, kind, m.get("duration") or 0))
            items.append({"id": iid, "rel": r, "name": os.path.basename(r), "type": kind, "mime": MIME.get(ext, ""),
                          "size": st.st_size, "created": m.get("created") or st.st_mtime * 1000,
                          "duration": m.get("duration") or 0, "height": m.get("height"), "url": m.get("url"),
                          "title": m.get("title"), "folder": os.path.dirname(r),
                          "thumb": f"/api/lib/thumb/{iid}?v={int(st.st_mtime)}" if has_thumb else None})
        for r in [r for r in db if r not in files]:   # deleted or moved away in Explorer
            db.pop(r)
            changed = True
        if changed:
            save_db(db)
    if todo:
        thumbs_later(todo)
    return items


_where = {}   # item id -> (relpath, path), so seeking in a video doesn't rescan the folder


def find(iid):
    hit = _where.get(iid)
    if hit and os.path.isfile(hit[1]):
        return hit
    for r, p in scan().items():
        _where[item_id(r)] = (r, p)
    hit = _where.get(iid)
    return hit if hit and os.path.isfile(hit[1]) else (None, None)


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    p, n = os.path.join(folder, name), 2
    while os.path.exists(p):
        p = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return p


def keep_file(src, name, folder=None, meta=None, cover=None, move=True):
    """Put a finished file into the downloads folder and remember where it came from. Returns its item id."""
    dest_dir = os.path.join(out_dir(), core.safe_name(folder)[:80]) if folder else out_dir()
    os.makedirs(dest_dir, exist_ok=True)
    dest = unique_path(dest_dir, name)
    (shutil.move if move else shutil.copyfile)(src, dest)
    r = rel(dest)
    iid = item_id(r)
    if cover and os.path.isfile(cover):
        os.makedirs(THUMBS, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", cover, "-vf", "scale='min(480,iw)':-2", "-q:v", "4",
                        thumb_path(iid)], capture_output=True, timeout=60)
    with lib_lock:
        db = load_db()
        db[r] = dict(meta or {}, created=time.time() * 1000)
        save_db(db)
    return iid, dest


# ---------------------------------------------------------------- downloads go straight into the folder
_run_job = core.run_job


saving = set()   # jobs being moved into the downloads folder


def run_job(job_id, url, kind, height, sub=None, trim=None, soft=False):
    _run_job(job_id, url, kind, height, sub, trim, False)   # subtitles are always drawn into the video here
    j = core.jobs.get(job_id)
    if not j or j.get("status") != "done" or not os.path.isfile(j.get("path", "")):
        return
    saving.add(job_id)
    try:
        b = core.batches.get(j.get("batch")) if j.get("batch") else None
        cover = j.get("cover")
        if kind == "mp4" and cover and not os.path.isfile(cover):
            cover = None
        iid, dest = keep_file(j["path"], j["filename"], folder=(b or {}).get("name") or None,
                              meta={"url": url, "title": j.get("title"), "kind": kind}, cover=cover)
        j.update(path=dest, lib=iid, filename=os.path.basename(dest))
    except OSError as e:
        print(f"  [save] {e}")
        j.update(status="error", error="Couldn't save the file into your downloads folder. Check that it exists and isn't full, then try again.")
    finally:
        saving.discard(job_id)


core.run_job = run_job


# ---------------------------------------------------------------- no H.264 conversion unless asked (PCs play VP9/AV1)
_merge = core.merge_for_ios


def merge_for_ios(job, video, audio, out, duration, burn_srt=None, trim=None, gpu=None):
    """With "Convert to H.264" off: put the original streams into the MP4 as they are (seconds, not minutes).
    Subtitles drawn into the picture and trims still need the encode, and anything that fails falls back to it."""
    if SETTINGS.get("h264") or burn_srt or trim:
        return _merge(job, video, audio, out, duration, burn_srt, trim, gpu)
    job.update(stage="Merging video + audio…", percent=0, speed="", eta="")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", video] + (["-i", audio] if audio else []) + \
          ["-map", "0:v:0", "-map", "1:a:0" if audio else "0:a?", "-c", "copy", "-movflags", "+faststart", out]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
        print(f"  [merge] copy failed, converting instead: {r.stderr[-200:]}")
        return _merge(job, video, audio, out, duration, burn_srt, trim, gpu)


core.merge_for_ios = merge_for_ios


def wrap_view(name, fn):
    orig = app.view_functions[name]
    app.view_functions[name] = lambda *a, **kw: fn(orig, *a, **kw)


def progress(orig, job_id):
    resp = orig(job_id)
    j = core.jobs.get(job_id)
    if j and j.get("status") == "done":
        if not j.get("lib"):   # done downloading, still moving into the folder
            return jsonify(status="working", stage="Saving…", percent=100, speed="", eta="")
        data = resp.get_json()
        data.update(lib=j["lib"], filename=j["filename"], path=j["path"], thumb=j.get("thumb"))
        return jsonify(data)
    return resp


wrap_view("progress", progress)


def batch_progress(orig, bid):
    resp = orig(bid)
    data = resp.get_json() if hasattr(resp, "get_json") else None
    if data and "items" in data:
        for it in data["items"]:
            j = core.jobs.get(it["id"]) or {}
            if it.get("status") == "done" and not j.get("lib"):
                it.update(status="working", stage="Saving…")
            it["lib"] = j.get("lib")
        b = core.batches.get(bid) or {}
        data["folder"] = b.get("name")
        return jsonify(data)
    return resp


wrap_view("batch_progress", batch_progress)


# ---------------------------------------------------------------- pages yt-dlp can't read: list the videos on them
MEDIA_RX = re.compile(r"""["'(]([^"'()\s<>]+?\.(?:mp4|m4v|webm|mov|m3u8|mp3|m4a)(?:\?[^"'()\s<>]*)?)["')]""", re.I)
EMBED_RX = re.compile(r"""<iframe[^>]+src=["']([^"']+)["']""", re.I)


def scan_page(url):
    r = requests.get(url, headers={"User-Agent": core.UA, "Accept-Language": "en"}, timeout=20, stream=True)
    r.raise_for_status()
    body = r.raw.read(6_000_000, decode_content=True).decode(r.encoding or "utf-8", "replace")
    page_title = htmllib.unescape((re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S) or [None, ""])[1]).strip()
    og_img = re.search(r"""<meta[^>]+property=["']og:image["'][^>]+content=["']([^"']+)""", body, re.I)
    thumb = urllib.parse.urljoin(url, htmllib.unescape(og_img.group(1))) if og_img else None
    text = body.replace("\\/", "/")
    found = []
    for m in re.finditer(r"""<meta[^>]+(?:property|name)=["'](?:og:video(?::secure_url|:url)?|twitter:player:stream)["'][^>]+content=["']([^"']+)""", text, re.I):
        found.append(m.group(1))
    for m in re.finditer(r"""<(?:video|source|audio)[^>]+src=["']([^"']+)["']""", text, re.I):
        found.append(m.group(1))
    found += [m.group(1) for m in MEDIA_RX.finditer(text)]
    for m in EMBED_RX.finditer(text):   # embedded players from sites yt-dlp knows
        src = urllib.parse.urljoin(url, htmllib.unescape(m.group(1)))
        yt = re.search(r"youtube(?:-nocookie)?\.com/embed/([\w-]{11})", src)
        if yt:
            found.append(f"https://www.youtube.com/watch?v={yt.group(1)}")
        elif re.search(r"vimeo\.com|dailymotion\.com|streamable\.com|twitch\.tv|tiktok\.com|facebook\.com|instagram\.com|x\.com|twitter\.com", src):
            found.append(src)
    items, seen = [], set()
    for f in found:
        link = urllib.parse.urljoin(url, htmllib.unescape(f.strip()))
        if not link.startswith(("http://", "https://")) or link in seen or link.startswith("blob:"):
            continue
        seen.add(link)
        name = urllib.parse.unquote(urllib.parse.urlparse(link).path.rsplit("/", 1)[-1]) or link
        if "youtube.com/watch" in link:
            name = "YouTube video"
        items.append({"url": link, "title": name[:120], "duration": None, "thumbnail": thumb})
        if len(items) >= 60:
            break
    return page_title or urllib.parse.urlparse(url).netloc, items


def info(orig):
    resp = orig()
    resp_obj = resp[0] if isinstance(resp, tuple) else resp
    status = resp[1] if isinstance(resp, tuple) else resp_obj.status_code
    url = (request.json or {}).get("url", "").strip()
    known = re.match(rf"^https?://([\w-]+\.)*({core.SITES})(/|$)", url, re.I)
    if status < 400:
        data = resp_obj.get_json(silent=True) or {}
        if data.get("qualities") and not SETTINGS.get("h264"):   # nothing is "slower" when it isn't converted
            for q in data["qualities"]:
                q["native"] = True
            return jsonify(data)
        return resp
    if known:
        return resp
    try:
        title, items = scan_page(url)
    except Exception as e:  # noqa: BLE001
        print(f"  [page] couldn't read {url[:100]}: {e}")
        return resp
    if not items:
        return jsonify(error="No videos found on that page."), 400
    return jsonify(playlist=True, page=True, title=title, channel=urllib.parse.urlparse(url).netloc, url=url, items=items)


wrap_view("info", info)


# ---------------------------------------------------------------- the page, and access control
@app.route("/api/lib")
def lib_list():
    return jsonify(items=lib_items(), folder=out_dir(), free=shutil.disk_usage(out_dir()).free)


@app.route("/api/lib/file/<iid>")
def lib_file(iid):
    r, p = find(iid)
    if not p:
        return jsonify(error="That file isn't in your folder anymore."), 404
    return send_file(p, mimetype=MIME.get(p.rsplit(".", 1)[-1].lower()), conditional=True, max_age=0)


@app.route("/api/lib/thumb/<iid>")
def lib_thumb(iid):
    p = thumb_path(re.sub(r"[^0-9a-f]", "", iid))
    if not os.path.isfile(p):
        return "", 404
    return send_file(p, mimetype="image/jpeg", max_age=3600)


@app.post("/api/lib/rename")
def lib_rename():
    d = request.json or {}
    r, p = find(str(d.get("id") or ""))
    if not p:
        return jsonify(error="That file isn't in your folder anymore."), 404
    name = core.safe_name(str(d.get("name") or "")[:150])
    ext = os.path.splitext(p)[1]
    if not name:
        return jsonify(error="Type a name."), 400
    dest = os.path.join(os.path.dirname(p), name + ext)
    if dest != p:
        if os.path.normcase(dest) != os.path.normcase(p) and os.path.exists(dest):
            return jsonify(error="A file with that name is already there."), 409
        try:
            os.rename(p, dest)
        except OSError:
            return jsonify(error=IN_USE), 409
    nr = rel(dest)
    with lib_lock:
        db = load_db()
        if r in db:
            db[nr] = db.pop(r)
            save_db(db)
    old, new = thumb_path(item_id(r)), thumb_path(item_id(nr))
    if os.path.isfile(old) and old != new:
        os.replace(old, new)
    for j in core.jobs.values():
        if j.get("lib") == item_id(r):
            j.update(lib=item_id(nr), path=dest, filename=os.path.basename(dest))
    return jsonify(id=item_id(nr), name=os.path.basename(dest))


IN_USE = "That file is in use. Close it and try again."


def to_trash(path):
    try:
        from send2trash import send2trash
        send2trash(path)
    except ImportError:
        os.remove(path)


@app.post("/api/lib/delete")
def lib_delete():
    n = 0
    for iid in (request.json or {}).get("ids") or []:
        r, p = find(str(iid))
        if p:
            try:
                to_trash(p)
            except OSError:
                return jsonify(error=IN_USE, deleted=n), 409
            try:
                os.remove(thumb_path(item_id(r)))
            except OSError:
                pass
            n += 1
    return jsonify(deleted=n)


def open_path(p, reveal=False):
    if os.name == "nt":
        if reveal:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        else:
            os.startfile(p)  # noqa: S606
    else:
        print(f"  [open] {'reveal' if reveal else 'open'} {p}")


@app.post("/api/lib/open")
def lib_open():
    d = request.json or {}
    if d.get("folder"):
        open_path(out_dir())
        return jsonify(ok=True)
    if d.get("batch"):   # a playlist's own folder
        name = (core.batches.get(str(d["batch"])) or {}).get("name")
        folder = os.path.join(out_dir(), core.safe_name(name)[:80]) if name else out_dir()
        open_path(folder if os.path.isdir(folder) else out_dir())
        return jsonify(ok=True)
    if d.get("job"):
        j = core.jobs.get(str(d["job"])) or {}
        d["id"] = j.get("lib")
    r, p = find(str(d.get("id") or ""))
    if not p:
        return jsonify(error="That file isn't in your folder anymore."), 404
    open_path(p, reveal=bool(d.get("reveal")))
    return jsonify(ok=True)


@app.post("/api/keep")
def keep():
    """Photos and thumbnails: the page's Save links, but saved into the downloads folder."""
    href = str((request.json or {}).get("href") or "")
    if not re.match(r"^/api/(photo|photozip|thumb)/", href):
        return jsonify(error="Bad request."), 400
    m = re.match(r"^/api/photozip/(\w+)", href)
    hrefs = [f"/api/photo/{m.group(1)}/{n}" for n in range(len(core.PHOTOS.get(m.group(1), {}).get("items", [])))] if m else [href]
    client = app.test_client()
    saved, folder = [], None
    if m and len(hrefs) > 1:
        folder = (core.PHOTOS.get(m.group(1)) or {}).get("title") or "Photos"
    for h in hrefs:
        resp = client.get(h, environ_base={core.HOME_KEY: True})
        if resp.status_code != 200:
            continue
        cd = resp.headers.get("Content-Disposition", "")
        name = urllib.parse.unquote((re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)', cd) or [None, "photo.jpg"])[1])
        tmp = os.path.join(core.TMP, "keep-" + secrets.token_hex(6))
        os.makedirs(core.TMP, exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(resp.data)
        iid, dest = keep_file(tmp, core.safe_name(os.path.splitext(name)[0]) + os.path.splitext(name)[1], folder=folder,
                              meta={"kind": "photo"})
        saved.append(iid)
    if not saved:
        return jsonify(error="Couldn't get that file from the site."), 502
    return jsonify(saved=len(saved), ids=saved)


@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        d = request.json or {}
        if "clip" in d:
            SETTINGS["clip"] = bool(d["clip"])
        if "h264" in d:
            SETTINGS["h264"] = bool(d["h264"])
        if d.get("pick") and on_pick_folder:
            picked = on_pick_folder()
            if picked:
                SETTINGS["out"] = picked
        P.save_settings(SETTINGS)
    return jsonify(folder=out_dir(), clip=SETTINGS.get("clip", True), h264=bool(SETTINGS.get("h264")), version=VERSION, ytdlp=yt_dlp.version.__version__)


# ---------------------------------------------------------------- clipboard
_clip = {"last": None}


def read_clipboard():
    if os.name != "nt":
        return ""
    import ctypes
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    u32.GetClipboardData.restype = ctypes.c_void_p
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    for _ in range(5):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return ""
    try:
        h = u32.GetClipboardData(13)   # CF_UNICODETEXT
        if not h:
            return ""
        p = k32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p)[:2000] if p else ""
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


@app.get("/api/clip")
def clip():
    """A link that was copied since the last time the page asked (once per link)."""
    if request.args.get("any"):   # the Paste button: whatever text is there
        try:
            return jsonify(text=read_clipboard().strip())
        except Exception:  # noqa: BLE001
            return jsonify(text="")
    if not SETTINGS.get("clip", True):
        return jsonify(url=None)
    try:
        text = read_clipboard().strip()
    except Exception:  # noqa: BLE001
        text = ""
    first = _clip["last"] is None
    if text == _clip["last"]:
        return jsonify(url=None)
    _clip["last"] = text
    if not re.match(r"^https?://\S+$", text):
        return jsonify(url=None)
    return jsonify(url=text, old=first)


# ---------------------------------------------------------------- links from the browser extension / a second launch
@app.post("/api/handoff")
def handoff():
    url = str((request.json or {}).get("url") or "").strip()
    if on_link:   # answer right away, so the second copy never waits and opens a window of its own
        threading.Thread(target=on_link, args=(url if is_supported(url) else "",), daemon=True).start()
    return jsonify(ok=True)


# ---------------------------------------------------------------- yt-dlp updates (sites change; a new yt-dlp fixes most breakage)
def pypi(name):
    r = requests.get(f"https://pypi.org/pypi/{name}/json", timeout=20)
    r.raise_for_status()
    return r.json()


def pypi_version(name, version):
    r = requests.get(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20)
    r.raise_for_status()
    return r.json()


def fetch_wheel(meta, into):
    whl = next((u for u in meta["urls"] if u["packagetype"] == "bdist_wheel" and u["filename"].endswith("-py3-none-any.whl")), None)
    if not whl:
        raise RuntimeError(f"no wheel for {meta['info']['name']}")
    data = requests.get(whl["url"], timeout=120).content
    if hashlib.sha256(data).hexdigest() != whl["digests"]["sha256"]:
        raise RuntimeError("download was corrupted")
    import io
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(into)


@app.get("/api/ytdlp")
def ytdlp_check():
    try:
        latest = pypi("yt-dlp")["info"]["version"]
    except Exception:  # noqa: BLE001
        latest = None
    cur = yt_dlp.version.__version__
    return jsonify(version=cur, latest=latest, newer=bool(latest and P.vtuple(latest) > P.vtuple(cur)))


@app.post("/api/ytdlp/update")
def ytdlp_update():
    try:
        meta = pypi("yt-dlp")
        v = meta["info"]["version"]
        if P.vtuple(v) <= P.vtuple(yt_dlp.version.__version__):
            return jsonify(ok=True, version=v, restart=False)
        dest = os.path.join(P.PYLIB, v)
        tmp = dest + ".part"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        fetch_wheel(meta, tmp)
        for req in meta["info"].get("requires_dist") or []:   # the YouTube helper scripts are pinned to this yt-dlp
            m = re.match(r"yt-dlp-ejs\s*==\s*([\w.]+)", req)
            if m:
                fetch_wheel(pypi_version("yt-dlp-ejs", m.group(1)), tmp)
                break
        shutil.rmtree(dest, ignore_errors=True)
        os.replace(tmp, dest)
        with open(os.path.join(P.PYLIB, "current.txt"), "w", encoding="utf-8") as f:
            f.write(v)
        return jsonify(ok=True, version=v, restart=True)
    except Exception as e:  # noqa: BLE001
        print(f"  [update] failed: {e}")
        return jsonify(error="Couldn't update yt-dlp. Check your internet and try again."), 502


@app.post("/api/open-ext")
def open_ext():
    """The browser button's folder (installed next to the app), so it can be loaded in Chrome/Edge."""
    d = os.path.join(os.path.dirname(sys.executable), "browser-extension") if P.FROZEN else os.path.join(P.RES, "extension")
    open_path(d if os.path.isdir(d) else out_dir())
    return jsonify(ok=True)


# ---------------------------------------------------------------- browser button: a page in the person's own browser to drag it from
BOOKMARK_JS = "javascript:void(location.href='sevenammly://download?url='+encodeURIComponent(location.href))"
LOGO_SVG = ('<svg viewBox="0 0 512 512" width="64" height="64" aria-hidden="true"><rect width="512" height="512" rx="115" fill="#0f4c5c"/>'
            '<path d="M86 196 V330 A110 110 0 0 0 196 440 H316 A110 110 0 0 0 426 330 V196" fill="none" stroke="#f6e7cb" stroke-width="40" stroke-linecap="round"/>'
            '<path d="M170 120 H342 L258 352" fill="none" stroke="#f6e7cb" stroke-width="46" stroke-linecap="round" stroke-linejoin="round"/>'
            '<path d="M218 266 L258 352 L344 312" fill="none" stroke="#f6e7cb" stroke-width="46" stroke-linecap="round" stroke-linejoin="round"/></svg>')
BOOKMARK_TEXT = {
    "en": {"title": "Add 7ammly to your browser", "pill": "Send to 7ammly",
           "steps": ["Drag the button onto your bookmarks bar (Ctrl+Shift+B shows it).", "On any video, click it.",
                     "The first time, tick Always allow and press Open."],
           "noclick": "Drag it to the bookmarks bar, don't click it here.", "copy": "Copy it instead",
           "copyhint": "Then right-click the bookmarks bar, Add page, and paste it as the URL.",
           "copied": "Copied.", "nocopy": "Couldn't copy it. Drag the button instead."},
    "ar": {"title": "أضف حمّلي لمتصفحك", "pill": "أرسل لحمّلي",
           "steps": ["اسحب الزر لشريط الإشارات (Ctrl+Shift+B يظهره).", "على أي فيديو، اضغطه.",
                     "أول مرة، اختر «اسمح دائمًا» واضغط فتح."],
           "noclick": "اسحبه لشريط الإشارات، لا تضغطه هنا.", "copy": "انسخه بدل السحب",
           "copyhint": "وبعدها اضغط بالزر الأيمن على شريط الإشارات، «إضافة صفحة»، والصقه مكان الرابط.",
           "copied": "تم النسخ.", "nocopy": "ما قدرت أنسخه. اسحب الزر بدلها."},
}


def bookmark_page(lang):
    t = BOOKMARK_TEXT["ar" if lang == "ar" else "en"]
    e = htmllib.escape
    steps = "".join(f"<li>{e(s)}</li>" for s in t["steps"])
    icon = "data:image/svg+xml;base64," + base64.b64encode(LOGO_SVG.replace('<svg ', '<svg xmlns="http://www.w3.org/2000/svg" ', 1).encode()).decode()
    return f"""<!DOCTYPE html>
<html lang="{'ar' if lang == 'ar' else 'en'}" dir="{'rtl' if lang == 'ar' else 'ltr'}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" href="{icon}"><title>{e(t['title'])}</title>
<style>
body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#f6e7cb; color:#0b2f38;
  font-family:system-ui, "Segoe UI", Tahoma, sans-serif; }}
.card {{ background:#fffaf0; border-radius:24px; padding:32px 36px; max-width:460px; margin:24px; text-align:center;
  box-shadow:0 10px 40px rgba(11,47,56,.12); }}
h1 {{ font-size:22px; margin:14px 0 22px; }}
.pill {{ display:inline-flex; align-items:center; gap:8px; padding:14px 26px; border-radius:999px; background:#0f4c5c; color:#f6e7cb;
  font-weight:800; font-size:17px; text-decoration:none; cursor:grab; box-shadow:0 0 0 3px #fffaf0, 0 0 0 5px #0f4c5c; }}
.pill:active {{ cursor:grabbing; }}
ol {{ text-align:start; line-height:1.6; margin:24px 0 8px; padding-inline-start:22px; }}
#msg {{ min-height:1.4em; font-weight:700; color:#0f4c5c; margin:10px 0 0; }}
.copy {{ margin-top:18px; border:2px solid #0f4c5c; background:none; color:#0f4c5c; border-radius:999px; padding:8px 18px;
  font:inherit; font-weight:700; cursor:pointer; }}
small {{ display:block; margin-top:8px; opacity:.75; }}
</style></head><body><main class="card">
{LOGO_SVG}
<h1>{e(t['title'])}</h1>
<a class="pill" id="b" href="{e(BOOKMARK_JS)}">{e(t['pill'])}</a>
<p id="msg"></p>
<ol>{steps}</ol>
<button class="copy" id="c" type="button">{e(t['copy'])}</button>
<small>{e(t['copyhint'])}</small>
</main><script>
const b = document.getElementById('b'), msg = document.getElementById('msg');
b.addEventListener('click', ev => {{ ev.preventDefault(); msg.textContent = {json.dumps(t['noclick'])}; }});
document.getElementById('c').addEventListener('click', async () => {{
  const code = b.getAttribute('href'); let ok = false;
  try {{ await navigator.clipboard.writeText(code); ok = true; }} catch (e) {{}}
  if (!ok) {{ const x = document.createElement('textarea'); x.value = code; document.body.append(x); x.select(); try {{ ok = document.execCommand('copy'); }} catch (e) {{}} x.remove(); }}
  msg.textContent = ok ? {json.dumps(t['copied'])} : {json.dumps(t['nocopy'])};
}});
</script></body></html>
"""


@app.post("/api/bookmark-page")
def bookmark_page_open():
    lang = str((request.json or {}).get("lang") or "en")
    p = os.path.join(P.DATA, "add-to-browser.html")
    with open(p, "w", encoding="utf-8") as f:
        f.write(bookmark_page(lang))
    open_path(p)
    return jsonify(ok=True)


on_fullscreen = None   # set by main.py: (on, which) -> new state
on_popout = None       # set by main.py: open the pop-out player window


@app.post("/api/winfs")
def winfs():
    d = request.json or {}
    which = "pop" if request.args.get("w") == "pop" else "main"
    on = on_fullscreen(None if d.get("query") else bool(d.get("on")), which) if on_fullscreen else False
    return jsonify(on=on)


@app.post("/api/popout")
def popout():
    d = request.json or {}
    r, p = find(str(d.get("id") or ""))
    if not p:
        return jsonify(error="That file isn't in your folder anymore."), 404
    if on_popout:
        q = urllib.parse.urlencode({"id": item_id(r), "t": f"{float(d.get('t') or 0):.2f}"})
        on_popout(f"/popout?{q}", str(d.get("title") or os.path.splitext(os.path.basename(p))[0])[:200])
    return jsonify(ok=True)


POPOUT = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>7ammly</title><style>
html,body{margin:0;height:100%;background:#000;overflow:hidden;font-family:"Segoe UI",system-ui,sans-serif;color:#fff}
video{width:100%;height:100%;object-fit:contain;display:block;background:#000}
.top{position:fixed;left:0;right:0;top:0;display:flex;align-items:center;gap:10px;padding:12px 14px 30px;
  background:linear-gradient(rgba(0,0,0,.7),transparent);transition:opacity .3s}
.top b{flex:1;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-shadow:0 1px 3px #000}
.top button{width:36px;height:36px;border-radius:50%;border:0;background:rgba(255,255,255,.16);color:#fff;display:grid;place-items:center;cursor:pointer;padding:0}
.top button:hover{background:rgba(255,255,255,.3)}
.top svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
body.idle .top{opacity:0}body.idle{cursor:none}
</style></head><body>
<div class="top"><b id="t"></b><button id="fs" title="Full screen (F)"><svg viewBox="0 0 24 24"><path d="M4 9V5.5A1.5 1.5 0 0 1 5.5 4H9M15 4h3.5A1.5 1.5 0 0 1 20 5.5V9M20 15v3.5a1.5 1.5 0 0 1-1.5 1.5H15M9 20H5.5A1.5 1.5 0 0 1 4 18.5V15"/></svg></button></div>
<video id="v" controls autoplay></video>
<script>
const q=new URLSearchParams(location.search),v=document.getElementById('v');
document.getElementById('t').textContent=q.get('title')||'';
v.src='/api/lib/file/'+q.get('id');v.addEventListener('loadedmetadata',()=>{v.currentTime=+q.get('t')||0;},{once:true});
v.playbackRate=+localStorage.getItem('speed')||1;
let fs=false,it;const setFs=async on=>{try{fs=(await (await fetch('/api/winfs?w=pop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on})})).json()).on;}catch{}};
document.getElementById('fs').onclick=()=>setFs(!fs);
document.addEventListener('fullscreenchange',()=>{if(document.fullscreenElement){document.exitFullscreen();setFs(!fs);}});
addEventListener('keydown',e=>{if(e.key==='f'||e.key==='F11'){e.preventDefault();setFs(!fs);}else if(e.key==='Escape'&&fs)setFs(false);
  else if(e.key===' '){e.preventDefault();v.paused?v.play():v.pause();}else if(e.key==='ArrowRight')v.currentTime+=10;else if(e.key==='ArrowLeft')v.currentTime-=10;});
const wake=()=>{document.body.classList.remove('idle');clearTimeout(it);it=setTimeout(()=>{if(!v.paused)document.body.classList.add('idle');},2500);};
addEventListener('pointermove',wake);addEventListener('pointerdown',wake);wake();
</script></body></html>"""


@app.get("/popout")
def popout_page():
    return Response(POPOUT, mimetype="text/html")


@app.post("/api/restart")
def restart():
    if on_restart:
        threading.Timer(0.3, on_restart).start()
    return jsonify(ok=True)


def clean_old_updates():
    v, _ = P.updated_ytdlp()
    try:
        for name in os.listdir(P.PYLIB):
            if name not in (v, "current.txt"):
                shutil.rmtree(os.path.join(P.PYLIB, name), ignore_errors=True)
    except OSError:
        pass


# ---------------------------------------------------------------- the page's own settings survive a restart
# (the window's storage belongs to its address, and the port changes on every launch)
KVFILE = os.path.join(P.DATA, "kv.json")
kv_lock = threading.Lock()


def kv_load():
    try:
        with open(KVFILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


@app.post("/api/kv")
def kv_save():
    b = request.get_json(silent=True) or {}
    with kv_lock:
        d = kv_load()
        for k, v in (b.get("set") or {}).items():
            if isinstance(k, str) and isinstance(v, str) and len(k) < 200 and len(v) < 200_000:
                d[k] = v
        for k in b.get("del") or []:
            d.pop(k, None)
        if b.get("clear"):
            d = {}
        tmp = KVFILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, KVFILE)
    return jsonify(ok=True)


# ---------------------------------------------------------------- downloads still running (closing the window hides it instead)
def busy():
    return sum(1 for j in list(core.jobs.values()) if j.get("status") in ("queued", "working")) + len(saving)


# ---------------------------------------------------------------- app updates (GitHub Releases of the public repo)
upd = {"state": "", "pct": 0, "file": "", "error": ""}


def latest_release():
    r = requests.get(RELEASES, timeout=15, headers={"Accept": "application/vnd.github+json"})
    if r.status_code == 404:          # no release published yet
        return None
    r.raise_for_status()
    j = r.json()
    ver = (j.get("tag_name") or "").lstrip("vV")
    exe = next((a for a in j.get("assets") or [] if re.fullmatch(r"7ammly-Setup-[\d.]+\.exe", a.get("name") or "")), None)
    if not ver or not exe:
        return None
    return {"version": ver, "url": exe["browser_download_url"], "size": exe.get("size") or 0, "notes": (j.get("body") or "")[:1500]}


@app.get("/api/app/check")
def app_check():
    try:
        rel = latest_release()
    except Exception as e:  # noqa: BLE001
        return jsonify(error="Couldn't check for updates. Check your internet and try again.", detail=str(e)[:200]), 502
    newer = bool(rel and P.vtuple(rel["version"]) > P.vtuple(VERSION))
    return jsonify(version=VERSION, latest=rel["version"] if rel else VERSION, newer=newer, notes=rel["notes"] if newer else "",
                   size=rel["size"] if newer else 0, state=upd["state"], pct=upd["pct"])


@app.post("/api/app/update")
def app_update():
    """Download the new installer (in the background), then run it: it closes 7ammly and installs over it."""
    if upd["state"] == "downloading":
        return jsonify(ok=True)
    if upd["state"] == "ready" and os.path.isfile(upd["file"]):
        if busy():
            return jsonify(error="Wait for your downloads to finish, then update."), 409
        if on_update:
            threading.Timer(0.3, on_update, args=(upd["file"],)).start()
        return jsonify(ok=True, installing=True)

    def work():
        upd.update(state="downloading", pct=0, error="")
        try:
            rel = latest_release()
            if not rel:
                raise RuntimeError("no release")
            folder = os.path.join(P.DATA, "update")
            shutil.rmtree(folder, ignore_errors=True)
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, f"7ammly-Setup-{rel['version']}.exe")
            with requests.get(rel["url"], stream=True, timeout=30) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length") or rel["size"] or 0)
                done = 0
                with open(dest + ".part", "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            upd["pct"] = int(done * 100 / total)
            os.replace(dest + ".part", dest)
            upd.update(state="ready", pct=100, file=dest)
        except Exception as e:  # noqa: BLE001
            upd.update(state="error", error=str(e)[:200])
    threading.Thread(target=work, daemon=True).start()
    return jsonify(ok=True, started=True)


@app.get("/api/app/update")
def app_update_state():
    return jsonify(state=upd["state"], pct=upd["pct"], error="Couldn't download the update. Try again later." if upd["state"] == "error" else "")


# ---------------------------------------------------------------- share: put the file on the clipboard (paste it into WhatsApp, Discord, an email...)
@app.post("/api/lib/copy")
def lib_copy():
    b = request.get_json(silent=True) or {}
    hit = find(b.get("id") or "")
    if not hit:
        return jsonify(error="That file isn't in the folder anymore."), 404
    if os.name != "nt":
        return jsonify(error="Only on Windows."), 400
    ps = "Set-Clipboard -LiteralPath $env:SEVEN_FILE"
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env={**os.environ, "SEVEN_FILE": hit[1]},
                       capture_output=True, timeout=20)
    if r.returncode:
        return jsonify(error="Couldn't copy the file."), 500
    return jsonify(ok=True)


# ---------------------------------------------------------------- YouTube sign-in: only offered, and only used, after a bot check
# The login is kept in cookies-youtube.txt in the app's data folder (never anywhere else) and is only sent to YouTube,
# for 6 hours after YouTube asks for a bot check. Without it, the Firefox login is borrowed as on the home server.
YT_COOKIES = os.path.join(P.DATA, "cookies-youtube.txt")
YT_FOR = 6 * 3600
yt_login = {"until": 0}
on_ytlogin = None     # set by main.py: open the sign-in window (note shown on top of it)
on_ytlogout = None    # set by main.py: sign that window's session out of Google
BOT_MSG = ("YouTube wants to check you're not a bot. Wait a bit and try again, or sign in to YouTube in 7ammly.\n"
           "A spare Google account is safest, but your own works too.")
BOT_MSG_IN = "YouTube still wants a bot check, even with your login. Wait a bit and try again, or sign in again."
_cookie_file, _bot_retry, _friendly = core.cookie_file, core.bot_retry, core.friendly_error


def yt_signed_in():
    return os.path.isfile(YT_COOKIES)


def yt_active(url):
    return bool(url) and core.is_youtube(url) and yt_signed_in() and time.time() < yt_login["until"]


def cookie_file(url=None):
    return _cookie_file(url) or (YT_COOKIES if yt_active(url) else None)


def bot_retry(url, e):
    if yt_signed_in() and core.is_youtube(url) and not _cookie_file(url) and core.BOT_CHECK.search(str(e)):
        if time.time() < yt_login["until"]:
            return False          # already using it, and it didn't help
        yt_login["until"] = time.time() + YT_FOR
        print("  [youtube] bot check: trying again with your YouTube login")
        return True
    return _bot_retry(url, e)


def friendly_error(e):
    if core.BOT_CHECK.search(re.sub(r"\x1b\[[0-9;]*m", "", str(e))):
        return BOT_MSG_IN if yt_signed_in() and time.time() < yt_login["until"] else BOT_MSG
    return _friendly(e)


core.cookie_file, core.bot_retry, core.friendly_error = cookie_file, bot_retry, friendly_error


def yt_save(cookies):
    """Called by main.py once the sign-in window reaches YouTube signed in: keep its YouTube cookies."""
    now = int(time.time())
    lines = ["# Netscape HTTP Cookie File", "# YouTube login made in 7ammly's sign-in window. Delete this file to sign out.", ""]
    for c in cookies:
        dom = c.get("domain") or ".youtube.com"
        if "youtube.com" not in dom:
            continue
        exp = int(c.get("expires") or 0) or now + 365 * 86400
        name = ("#HttpOnly_" if c.get("httponly") else "") + dom
        lines.append("\t".join([name, "TRUE" if dom.startswith(".") else "FALSE", c.get("path") or "/",
                                "TRUE" if c.get("secure") else "FALSE", str(exp), c["name"], c.get("value") or ""]))
    tmp = YT_COOKIES + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, YT_COOKIES)
    yt_login["until"] = time.time() + YT_FOR      # the retry right after signing in uses it
    print(f"  [youtube] signed in ({len(lines) - 3} cookies kept)")


@app.route("/api/yt/login", methods=["GET", "POST"])
def yt_login_route():
    if request.method == "GET":
        return jsonify(signed_in=yt_signed_in())
    b = request.get_json(silent=True) or {}
    if b.get("signup"):
        url = "https://accounts.google.com/signup"
        try:
            if os.name == "nt":
                os.startfile(url)  # noqa: S606
            else:
                import webbrowser
                webbrowser.open(url)
        except OSError:
            return jsonify(error="Couldn't open your browser."), 500
        return jsonify(ok=True)
    if not on_ytlogin:
        return jsonify(error="Signing in only works in the app."), 400
    threading.Thread(target=on_ytlogin, args=(str(b.get("note") or "")[:200],), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/yt/logout")
def yt_logout_route():
    try:
        os.remove(YT_COOKIES)
    except FileNotFoundError:
        pass
    except OSError:
        return jsonify(error="Couldn't sign out. Try again."), 500
    yt_login["until"] = 0
    if on_ytlogout:
        threading.Thread(target=on_ytlogout, daemon=True).start()
    print("  [youtube] signed out")
    return jsonify(ok=True, signed_in=False)


# ---------------------------------------------------------------- feedback: goes to the developer's Google Sheet (Apps Script web app)
# Anyone can add a report. Reading them / marking them done needs the key, which only the developer's PC has
# (%LOCALAPPDATA%\7ammly\feedback-key.txt). Without that file the inbox simply doesn't exist.
FEEDBACK_URL = "https://script.google.com/macros/s/AKfycbyUIQMpU-HWuJeewDz-3236iogb1uixz4iYJ5cfJWuy3uLZgNv7nE49yj_vY03rIvld/exec"
FEEDBACK_KEY = os.path.join(P.DATA, "feedback-key.txt")


def fb_key():
    try:
        with open(FEEDBACK_KEY, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def fb_call(body=None, query=None):
    """POST (body) or GET (query) the web app. Google answers a POST with a redirect, followed as a GET."""
    h = {"User-Agent": "7ammly"}
    if body is not None:
        r = requests.post(FEEDBACK_URL, data=json.dumps(body), headers={**h, "Content-Type": "text/plain;charset=utf-8"}, timeout=25)
    else:
        r = requests.get(FEEDBACK_URL, params=query, headers=h, timeout=25)
    r.raise_for_status()
    out = r.json()
    if out.get("error"):
        raise RuntimeError(out["error"])
    return out

CRASH = ("[crash]", "Traceback (most recent call last)", "Fatal Python error", "Error:")


NOISE = re.compile(r"Windows fatal exception: code 0x8001010d")   # WebView2 startup, handled by Windows (not a crash)
DUMP = re.compile(r"^(Thread 0x|Current thread 0x|Stack \(most recent|\s+File \")")


def drop_noise(lines):
    """faulthandler also reports exceptions Windows handles by itself; leave those (and their thread dumps) out."""
    out, skip = [], False
    for ln in lines:
        if NOISE.search(ln):
            skip = True
            continue
        if skip and DUMP.match(ln):
            continue
        skip = False
        out.append(ln)
    return out


def log_excerpt(limit=1800):
    """The end of this run's log, plus the last run's if it ended in an error. Links, the user name
    and the home folder are taken out (the person still sees all of it before pressing Submit)."""
    parts = []
    for name, label in (("7ammly.prev.log", "Last run"), ("7ammly.log", "This run")):
        try:
            with open(os.path.join(P.DATA, name), encoding="utf-8", errors="replace") as f:
                lines = [ln.rstrip() for ln in f if ln.strip()]
        except OSError:
            continue
        lines = drop_noise(lines)
        if name.startswith("7ammly.prev") and not any(c in ln for ln in lines for c in CRASH):
            continue
        parts.append(f"{label}:\n" + "\n".join(lines[-25:]))
    text = "\n\n".join(parts)
    home, user = os.path.expanduser("~"), os.environ.get("USERNAME") or os.environ.get("USER") or ""
    text = re.sub(r"https?://\S+", "<link>", text)
    text = text.replace(home, "~")
    if len(user) > 2:
        text = re.sub(re.escape(user), "<user>", text, flags=re.I)
    return text[-limit:]


@app.get("/api/feedback/log")
def feedback_log():
    return jsonify(log=log_excerpt())


@app.post("/api/feedback")
def feedback():
    b = request.get_json(silent=True) or {}
    kind = b.get("kind") if b.get("kind") in ("Bug", "Idea", "Other") else "Other"
    text = (b.get("text") or "").strip()[:4000]
    if len(text) < 3:
        return jsonify(error="Write a few words first."), 400
    try:
        fb_call({"kind": kind, "text": text, "version": VERSION, "ytdlp": yt_dlp.version.__version__,
                 "log": log_excerpt(3000) if b.get("log") else ""})
    except Exception as e:  # noqa: BLE001
        print(f"  [feedback] send failed: {e}")
        return jsonify(error="Couldn't send it. Check your internet and try again."), 502
    return jsonify(ok=True)


# The inbox itself is the live app's Dev-tab code (core /api/dev/feedback*); here its key comes from the app data folder.
if hasattr(core, "feedback_key"):
    core.feedback_key = fb_key


# ---------------------------------------------------------------- page + access
def page():
    with open(os.path.join(P.RES, "index.html"), encoding="utf-8") as f:
        html = f.read()
    kv = json.dumps(kv_load(), ensure_ascii=False).replace("</", "<\\/")
    html = html.replace("<head>", f"<head>\n<script>window.KV = {kv};</script>", 1)
    return Response(html, mimetype="text/html")


app.view_functions["index"] = page
app.view_functions["icon"] = lambda name: send_file(os.path.join(P.RES, "logo.svg" if name in ("favicon.ico",) else name)) \
    if os.path.isfile(os.path.join(P.RES, "logo.svg" if name in ("favicon.ico",) else name)) else ("", 404)


def wsgi(environ, start_response):
    """Only this app's own window gets in: right host (no DNS rebinding), and this run's secret."""
    host = environ.get("HTTP_HOST", "")
    cookie = environ.get("HTTP_COOKIE", "")
    qs = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
    ok_host = re.fullmatch(r"(127\.0\.0\.1|localhost):\d+", host)
    has = (f"k={TOKEN}" in [c.strip() for c in cookie.split(";")] or environ.get("HTTP_X_KEY") == TOKEN
           or (environ.get("PATH_INFO") in ("/", "/popout") and qs.get("k", [""])[0] == TOKEN))
    if not ok_host or not has:
        start_response("403 Forbidden", [("Content-Type", "text/plain")])
        return [b"Forbidden"]
    environ[core.HOME_KEY] = True

    def sr(status, headers, exc=None):
        headers.append(("Set-Cookie", f"k={TOKEN}; Path=/; HttpOnly; SameSite=Strict"))
        return start_response(status, headers, exc)
    return app(environ, sr)


def start(port=0):
    """Start serving on 127.0.0.1 in the background; returns the port."""
    from waitress.server import create_server
    shutil.rmtree(core.TMP, ignore_errors=True)
    os.makedirs(core.TMP, exist_ok=True)
    threading.Thread(target=core.cleaner, daemon=True).start()
    threading.Thread(target=clean_old_updates, daemon=True).start()
    srv = create_server(wsgi, host="127.0.0.1", port=port, threads=12, ident="7ammly",
                        max_request_body_size=core.BURN_PART + 1024, channel_timeout=300)
    threading.Thread(target=srv.run, daemon=True).start()
    return srv.effective_port


if __name__ == "__main__":   # dev: run without the window
    p = start(int(os.environ.get("PORT", "8770")))
    print(f"  http://127.0.0.1:{p}/?k={TOKEN}")
    while True:
        time.sleep(3600)

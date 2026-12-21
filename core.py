"""7ammly's download engine (YouTube and many other sites): Flask + yt-dlp + ffmpeg + gallery-dl.
Used by the Windows app through server.py. Personal use only."""
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

from flask import Flask, Response, g, jsonify, request, send_file
import requests
import yt_dlp
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError

BASE = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(BASE, "tmp_downloads")
COOKIES = os.path.join(BASE, "cookies.txt")  # optional: helps with bot checks / age limits
# PO token helper (set up by start.bat). YouTube wants these tokens on subtitle requests, or it answers 429 / empty.
POT_HOME = os.path.join(BASE, "pot-provider", "server")
PORT = int(os.environ.get("PORT", "8765"))
KEEP_AFTER_SERVE = 10 * 60   # seconds a file stays after first download (retries / iOS re-requests)
MAX_AGE = 60 * 60            # anything older than this is wiped regardless
PLAYLIST_MAX = 200
AUDIO = ("mp3", "m4a")       # audio-only kinds: MP3 320 kbps, or M4A (AAC, sounds better on iPhone at the same size)
KINDS = ("mp4",) + AUDIO           # most playlist items listed at once


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024   # requests are small JSON; nothing big is ever uploaded
jobs = {}
STARTED = time.time()


def note_error(job, err):
    pass


batches = {}   # playlist downloads: batch id -> {"jobs": [job ids], "created": t}
lock = threading.Lock()


# ---------------------------------------------------------------- helpers
def ydl_opts(**extra):
    opts = {
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "noplaylist": True,
        "concurrent_fragment_downloads": 4,
        "js_runtimes": {"deno": {}, "node": {}},  # YouTube needs a JS runtime; Node is on this PC
        "source_address": "0.0.0.0",  # force IPv4: YouTube bot-checks this PC's IPv6 address
    }
    if os.path.isfile(COOKIES):
        opts["cookiefile"] = COOKIES
    if os.path.isfile(os.path.join(POT_HOME, "build", "generate_once.js")):
        opts["extractor_args"] = {"youtubepot-bgutilscript": {"server_home": [POT_HOME]}}
    opts.update(extra)
    return opts


# A site can have its own cookies file next to app.py (e.g. a throwaway Instagram login in cookies-instagram.txt),
# so that login is only ever sent to that site. Without one, cookies.txt (if any) is used as before.
SITE_COOKIES = (("instagram", re.compile(r"instagram\.com", re.I)), ("threads", re.compile(r"threads\.(net|com)", re.I)))
COOKIE_STATE = {}   # site -> {"ok": time of the last post read with the login, "fail": time the login was last refused}


def cookie_site(url):
    return next((name for name, rx in SITE_COOKIES if rx.search(url or "")), None)


def cookie_file(url=None):
    """The cookies file to use for `url`: cookies-<site>.txt when that site has one, else cookies.txt, else None."""
    site = cookie_site(url)
    if site and os.path.isfile(os.path.join(BASE, f"cookies-{site}.txt")):
        return os.path.join(BASE, f"cookies-{site}.txt")
    return COOKIES if os.path.isfile(COOKIES) else None


def cookie_note(url, ok):
    """Remember whether a site's login worked, (noted in the log when it stops working)."""
    site = cookie_site(url)
    if not site or not cookie_file(url):
        return
    st = COOKIE_STATE.setdefault(site, {})
    was_ok = st.get("ok", 0) >= st.get("fail", 0)
    st["ok" if ok else "fail"] = time.time()
    if not ok and was_ok:
        print(f"  [cookies] the {site} login in {os.path.basename(cookie_file(url))} was refused: it may have expired")


# YouTube's bot check: borrow the YouTube login from Firefox (sign in there once; a spare Google account is best).
# Chrome/Edge/Brave lock their cookies (DPAPI), so only Firefox works. Used only for YouTube, only after a bot check, for 6 hours.
BOT_CHECK = re.compile(r"not a bot|confirm you.?re not", re.I)
BROWSER_LOGIN_FOR = 6 * 3600
browser_login = {"until": 0}


def has_firefox():
    return os.path.isdir(os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles"))


def bot_retry(url, e):
    """True when YouTube asked for a bot check and the Firefox login hasn't been tried yet: the caller retries once."""
    if not is_youtube(url) or cookie_file(url) or not BOT_CHECK.search(str(e)) or not has_firefox():
        return False
    if time.time() < browser_login["until"]:
        return False          # already using it, and it didn't help
    browser_login["until"] = time.time() + BROWSER_LOGIN_FOR
    print("  [youtube] bot check: trying again with the YouTube login from Firefox")
    return True


def new_ydl(url, opts):
    """A YoutubeDL for `url`. Outside YouTube, browser impersonation (curl_cffi) is switched off: on this PC its
    connections time out, and TikTok / Instagram work fine without it. Dailymotion insists on it, and there it works."""
    opts = dict(opts)
    opts.pop("cookiefile", None)
    if cookie_file(url):
        opts["cookiefile"] = cookie_file(url)
    if is_youtube(url) and not cookie_file(url) and time.time() < browser_login["until"] and has_firefox():
        opts["cookiesfrombrowser"] = ("firefox",)
    ydl = yt_dlp.YoutubeDL(opts)
    if not is_youtube(url) and not re.search(r"dailymotion\.com|dai\.ly", url or "", re.I):
        ydl._request_director.handlers.pop("CurlCFFI", None)
    return ydl


def friendly_error(e):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
    low = msg.lower()
    table = [
        ("private video", "This video is private."),
        ("confirm your age", "This video is age-restricted. Put a cookies.txt from a signed-in browser next to app.py to download it."),
        ("inappropriate for some users", "This video is age-restricted. Put a cookies.txt from a signed-in browser next to app.py to download it."),
        ("not a bot", "YouTube asked for a bot check. Sign in to YouTube once in Firefox on the server (a spare Google account is best) and 7ammly will use that login by itself. Or wait a bit and try again."),
        ("members-only", "This video is for channel members only."),
        ("join this channel", "This video is for channel members only."),
        ("premieres in", "This video hasn't premiered yet."),
        ("live event will begin", "This live stream hasn't started yet."),
        ("is live", "Live streams can't be downloaded while they are live."),
        ("not available in your country", "This video is blocked in your country."),
        ("ip address is blocked", "This video is blocked in your country."),
        ("copyright", "This video was removed for copyright reasons."),
        ("has been removed", "This video has been removed."),
        ("video unavailable", "This video is unavailable (deleted, wrong link, or region-blocked)."),
        ("is unavailable", "This video is unavailable (deleted, wrong link, or region-blocked)."),
        ("playlist does not exist", "That playlist doesn't exist or is private."),
        ("unsupported url", UNSUPPORTED),
        ("is not a valid url", "That doesn't look like a valid link."),
        # Instagram / Facebook / X / Snapchat often hide posts from signed-out visitors
        ("login required", NEEDS_LOGIN), ("log in", NEEDS_LOGIN), ("login", NEEDS_LOGIN), ("sign in", NEEDS_LOGIN),
        ("--cookies", NEEDS_LOGIN), ("authentication", NEEDS_LOGIN), ("rate-limit reached", NEEDS_LOGIN),
        ("empty media response", NEEDS_LOGIN), ("nsfw", NEEDS_LOGIN), ("protected", NEEDS_LOGIN),
        ("no video could be found", "There's no video in that post."),
        ("no video formats found", "There's no video in that post."),
        ("unable to download webpage", "Couldn't reach the site. Check the server's internet connection."),
        ("unable to extract", "Couldn't read that page. The link may be old, or the site changed. Try another link."),
        ("requested format is not available", "That quality isn't available for this video. Pick another one."),
    ]
    for key, text in table:
        if key in low:
            return text
    msg = re.sub(r"^(ERROR: )?(\[[\w:]+\] [\w-]+: )?", "", msg).strip()
    return msg[:300] or "Something went wrong."


UNSUPPORTED = "That site isn't supported. Use YouTube, TikTok, Instagram, Threads, X, Reddit, Facebook, Snapchat, Twitch, Kick or SoundCloud."
NEEDS_LOGIN = "This site only shows that to signed-in people. Put a cookies.txt from a browser signed in to it next to app.py, then try again."

# Sites the page accepts (yt-dlp knows many more; these are the ones 7ammly is meant for)
SITES = (r"youtube\.com|youtu\.be|youtube-nocookie\.com|tiktok\.com|instagram\.com|x\.com|twitter\.com|"
         r"reddit\.com|redd\.it|facebook\.com|fb\.watch|fb\.com|snapchat\.com|twitch\.tv|kick\.com|soundcloud\.com|"
         r"pinterest\.[a-z.]+|pin\.it|dailymotion\.com|dai\.ly|threads\.net|threads\.com")


def is_youtube(url):
    return bool(re.match(r"^https?://([\w-]+\.)?(youtube\.com|youtu\.be|youtube-nocookie\.com)/", url or ""))


def is_supported(url):
    return bool(re.match(rf"^https?://([\w-]+\.)*({SITES})(/|$)", url or "", re.I))


def safe_name(title):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title or "video")   # characters Windows/iOS won't take in a file name
    name = re.sub(r"\s+", " ", name).strip(" .")                      # "a? | b" -> "a b", not "a   b"
    return (name or "video")[:150].strip(" .") or "video"


def probe_codecs(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", path],
        capture_output=True, text=True,
    )
    v = a = None
    for s in json.loads(out.stdout or "{}").get("streams", []):
        if s.get("codec_type") == "video" and v is None:
            v = s.get("codec_name")
        if s.get("codec_type") == "audio" and a is None:
            a = s.get("codec_name")
    return v, a


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n:.0f} B"
        n /= 1024


def fmt_eta(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


# Burned-in subtitle look: white bold text, thin black outline + soft shadow, near the bottom.
# Segoe UI ships with Windows and has Arabic; libass (with HarfBuzz + FriBiDi) joins the letters and lays them out right-to-left.
SUB_STYLE = ("FontName=Segoe UI,Bold=1,FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
             "BackColour=&H80000000,BorderStyle=1,Outline=1.6,Shadow=0.8,MarginV=18,Alignment=2")
SUB_SIZES = {"s": 14, "m": 18, "l": 24}          # chosen on the page, remembered per device


def sub_style(job):
    """SUB_STYLE with the size and position picked for this download. Alignment uses the old SSA numbers
    here (force_style on an .srt): 2 is bottom centre, 6 is top centre."""
    size = SUB_SIZES.get(job.get("sub_size"), 18)
    top = job.get("sub_pos") == "top"
    return (SUB_STYLE.replace("FontSize=18", f"FontSize={size}")
            .replace("MarginV=18,Alignment=2", "MarginV=14,Alignment=6" if top else "MarginV=18,Alignment=2"))


def trim_args(trim):
    """ffmpeg input options that keep only start..end (seconds). Put them before each -i."""
    return ["-ss", f"{trim[0]:.3f}", "-t", f"{trim[1] - trim[0]:.3f}"] if trim else []


class Cancelled(Exception):
    """The person tapped Cancel."""


def check_cancel(job):
    if job.get("cancel"):
        raise Cancelled()


_NVENC = None


def has_nvenc():
    """True if ffmpeg can encode H.264 on the NVIDIA card (checked once with a tiny test encode)."""
    global _NVENC
    if _NVENC is None:
        r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=256x256:d=0.1",
                            "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True)
        _NVENC = r.returncode == 0
        print(f"  [encode] H.264 on the GPU (NVENC): {'yes' if _NVENC else 'no, using the CPU'}")
    return _NVENC


def video_pixels(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout
    try:
        w, h = (int(x) for x in out.strip().split(",")[:2])
        return w * h
    except ValueError:
        return 1920 * 1080


def h264_args(video, gpu):
    """Encoder settings. The GPU (NVENC p2) is ~2.5x faster than x264 veryfast at about the same picture quality;
    its bitrate is capped by resolution (14 Mbit/s at 1440p) so files don't balloon."""
    if gpu:
        cap = max(6, round(14 * video_pixels(video) / (2560 * 1440)))
        return ["-c:v", "h264_nvenc", "-preset", "p2", "-rc", "vbr", "-cq", "25", "-b:v", "0",
                "-maxrate", f"{cap}M", "-bufsize", f"{cap * 2}M", "-pix_fmt", "yuv420p", "-profile:v", "high"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-profile:v", "high"]


def merge_for_ios(job, video, audio, out, duration, burn_srt=None, trim=None, gpu=None):
    """One ffmpeg pass: merge video+audio into MP4, re-encoding only what isn't H.264/AAC.
    With burn_srt, the subtitles are drawn into the picture (so it's always H.264 re-encoded).
    With trim=(start, end), only that part is kept; it's re-encoded so the cut lands on the exact frame."""
    v, _ = probe_codecs(video)
    a = probe_codecs(audio)[1] if audio else probe_codecs(video)[1]
    convert = v != "h264" or bool(burn_srt) or bool(trim)
    if trim:
        duration = trim[1] - trim[0]
    job.update(stage="Adding subtitles to the video…" if burn_srt else
               "Cutting the clip…" if trim else
               "Converting for iPhone/iPad (H.264)…" if convert else "Merging video + audio…",
               percent=0, speed="", eta="")
    cmd = ["ffmpeg", "-y", "-v", "error", *trim_args(trim), "-i", video]
    if audio:
        cmd += [*trim_args(trim), "-i", audio]
    if gpu is None:
        gpu = convert and has_nvenc()
    cmd += ["-map", "0:v:0", "-map", ("1" if audio else "0") + ":a:0?",
            *(h264_args(video, gpu) if convert else ["-c:v", "copy"]),
            "-c:a", "copy" if a == "aac" else "aac", "-b:a", "192k",
            "-movflags", "+faststart", "-progress", "pipe:1", "-nostats"]
    if burn_srt:
        # ffmpeg runs inside the job folder, so the filter gets a bare file name (no Windows drive colon to escape)
        cmd += ["-vf", f"subtitles={os.path.basename(burn_srt)}:charenc=UTF-8:force_style='{sub_style(job)}'"]
    cmd.append(out)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", cwd=os.path.dirname(os.path.abspath(out)))
    start = time.time()
    for line in p.stdout:
        if job.get("cancel"):
            p.kill(); p.wait()
            raise Cancelled()
        if line.startswith("out_time_us=") and duration:
            try:
                done = int(line.split("=")[1]) / 1e6
            except ValueError:
                continue
            job["percent"] = min(99.0, done / duration * 100)
            if convert and done > 1:   # re-encodes can take minutes: show time left
                job["eta"] = fmt_eta((duration - done) * (time.time() - start) / done)
    if p.wait() != 0:
        err = p.stderr.read()[-300:]
        if gpu:   # GPU busy or driver trouble: do it on the CPU instead
            print(f"  [encode] NVENC failed, retrying on the CPU: {err}")
            return merge_for_ios(job, video, audio, out, duration, burn_srt, trim, gpu=False)
        raise RuntimeError("ffmpeg failed: " + err)
    return out


# ---------------------------------------------------------------- subtitles (Arabic / English, burned into the MP4)
SUB_LANGS = ("ar", "en")
SUB_WAIT = 60   # seconds to keep waiting for subtitles once the video is in; then save it without them


def sub_sources(i, lang):
    """Candidate subtitle tracks for `lang`, best first: uploader's, YouTube's own captions, auto-translation."""
    manual, auto = i.get("subtitles") or {}, i.get("automatic_captions") or {}
    spoken = (i.get("language") or "").lower()
    out = [("uploader", manual[k]) for k in manual if k == lang or k.startswith(lang + "-")]
    if f"{lang}-orig" in auto:
        out.append(("auto", auto[f"{lang}-orig"]))
    if lang in auto:
        out.append(("auto" if spoken.startswith(lang) else "translated", auto[lang]))
    return out


def sub_options(i):
    """What the picker can offer: {'ar': 'uploader'|'auto'|'translated', ...} (missing = not available)."""
    return {lang: src[0][0] for lang in SUB_LANGS if (src := sub_sources(i, lang))}


def _ts(t):
    t = t.strip().replace(",", ".")
    parts = t.split(":")
    if len(parts) == 2:
        parts.insert(0, "0")
    h, m, sec = parts
    return int(h) * 3600 + int(m) * 60 + float(sec)


def parse_cues(text):
    """Read SRT or WebVTT into [(start, end, text)], dropping styling tags and empty cues."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("﻿", "")):
        lines = [l for l in block.split("\n") if l.strip()]
        idx = next((n for n, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        a, b = lines[idx].split("-->")
        body = "\n".join(lines[idx + 1:])
        body = re.sub(r"<[^>]+>", "", body)            # <c>, <00:00:01.000>, <i> …
        body = "\n".join(l.strip() for l in body.split("\n") if l.strip())
        if body:
            cues.append([_ts(a), _ts(b.split()[0]), body])
    return cues


def write_srt(cues, path):
    """Tidy YouTube's rolling captions (repeats + overlapping times) and save as UTF-8 SRT."""
    clean = []
    for c in sorted(cues, key=lambda c: c[0]):
        if clean and c[2] == clean[-1][2]:
            clean[-1][1] = max(clean[-1][1], c[1]); continue   # same line repeated: extend it
        if clean and c[2].startswith(clean[-1][2] + "\n"):
            c[2] = c[2][len(clean[-1][2]) + 1:]                # rolling caption: keep only the new line
        clean.append(c)
    for n in range(len(clean) - 1):                            # no overlaps: end each line when the next starts
        clean[n][1] = max(clean[n][0] + 0.3, min(clean[n][1], clean[n + 1][0]))
    stamp = lambda t: f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d},{int(round(t % 1 * 1000)) % 1000:03d}"
    with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:   # BOM + CRLF: safest for Windows players
        for n, (a, b, t) in enumerate(clean, 1):
            f.write(f"{n}\n{stamp(a)} --> {stamp(b)}\n{t}\n\n")
    return len(clean)


def shift_srt(path, start, end):
    """Keep only the subtitles inside a trimmed clip, moved so the clip starts at 0. False if none are left."""
    with open(path, encoding="utf-8-sig") as f:
        cues = [[max(0.0, a - start), min(b, end) - start, t] for a, b, t in parse_cues(f.read()) if b > start and a < end]
    return bool(cues) and write_srt(cues, path) > 0


def srt_to_vtt(srt, vtt):
    """The .srt as WebVTT, for the gallery player's soft subtitles (a <track> the CC button switches)."""
    with open(srt, encoding="utf-8-sig") as f:
        cues = parse_cues(f.read())
    stamp = lambda t: f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}.{int(round(t % 1 * 1000)) % 1000:03d}"
    with open(vtt, "w", encoding="utf-8", newline="\n") as f:
        f.write("WEBVTT\n\n")
        for a, b, t in cues:
            f.write(f"{stamp(a)} --> {stamp(b)}\n{t}\n\n")
    return vtt


def media_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                         capture_output=True, text=True)
    try:
        return float(json.loads(out.stdout or "{}")["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        return None


def parse_time(v):
    """'1:23', '1.23', '83' or 83 -> seconds; '' / None -> None. Raises ValueError on anything else."""
    if v is None or str(v).strip() == "":
        return None
    parts = re.split(r"[:.]", str(v).strip())
    if len(parts) > 3 or not all(p.isdigit() for p in parts):
        raise ValueError(v)
    secs = 0
    for p in parts:
        secs = secs * 60 + int(p)
    return float(secs)


def sub_get(ydl, url, tries=3):
    """GET a subtitle URL: a plain request first (fast), browser impersonation only if YouTube answers 429.
    The impersonated (curl_cffi) connection to YouTube can hang for 20s+ per try, so it's the fallback, not the default."""
    target, _ = ydl._parse_impersonate_targets(True)    # needs curl_cffi
    routes = [{"timeout": 10}] + ([{"timeout": 10, "impersonate": target}] if target else [])
    err = None
    for n in range(tries):
        for ext in routes:
            try:
                return ydl.urlopen(Request(url, extensions=ext)).read().decode("utf-8", "replace")
            except HTTPError as e:
                if e.status != 429:
                    raise
                err = e
            except Exception as e:  # noqa: BLE001  timeouts / dropped connections: try the other route
                err = e
                if "impersonate" in ext:
                    routes.remove(ext)                  # don't wait on a dead route again
                    break
        if n < tries - 1:
            time.sleep(3 * (n + 1))                     # rate limited: back off 3s, then 6s
    raise err


def fetch_subtitles(ydl, i, lang, path):
    """Try each source and route (srt, vtt, then the HLS copy). Returns True if a non-empty .srt was written."""
    for src, fmts in sub_sources(i, lang):
        direct = [f for f in fmts if "manifest.googlevideo.com" not in f["url"]]
        routes = [f for ext in ("srt", "vtt") for f in direct if f.get("ext") == ext]
        routes += [f for f in fmts if "manifest.googlevideo.com" in f["url"]]
        for f in routes:
            try:
                data = sub_get(ydl, f["url"])
                if data.lstrip().startswith("#EXTM3U"):         # HLS playlist: join its pieces
                    segs = [l for l in data.splitlines() if l and not l.startswith("#")]
                    data = "\n\n".join(sub_get(ydl, u) for u in segs)
                if write_srt(parse_cues(data), path):
                    return True
                print(f"  [subtitles] {lang}/{src}/{f.get('ext')}: YouTube sent an empty file")
            except Exception as e:  # noqa: BLE001  (YouTube often answers 429 for auto-translations)
                print(f"  [subtitles] {lang}/{src}/{f.get('ext')}: {e}")
                continue
    print(f"  [subtitles] {lang}: all sources failed" if sub_sources(i, lang) else f"  [subtitles] {lang}: none offered")
    return False


def fetch_cover(ydl, info, workdir):
    """The video's thumbnail, saved for use as MP3 cover art (biggest YouTube JPG first). None if there isn't one."""
    urls = [f"https://i.ytimg.com/vi/{info['id']}/{n}.jpg" for n in ("maxresdefault", "sddefault", "hqdefault")
            if info.get("extractor_key") == "Youtube" and info.get("id")]
    urls += [info["thumbnail"]] if info.get("thumbnail") else []
    for u in urls:
        try:
            data = ydl.urlopen(Request(u, extensions={"timeout": 10})).read()
        except Exception:  # noqa: BLE001
            continue
        if len(data) > 2000:   # YouTube's "no image" placeholder is tiny
            path = os.path.join(workdir, "cover.img")
            with open(path, "wb") as f:
                f.write(data)
            return path
    return None


def notify(*a, **k):
    pass


def track(ok, error=""):
    pass


def make_audio(job, src, out, kind, info, cover, trim):
    """Audio download -> MP3 320 kbps or M4A (AAC 256 kbps), with title/artist tags and the cover art."""
    job.update(stage="Converting to MP3…" if kind == "mp3" else "Converting to M4A…", percent=0, speed="", eta="")
    tags = ["-metadata", f"title={info.get('title', '')}",
            "-metadata", f"artist={info.get('channel') or info.get('uploader') or ''}"]
    codec = (["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"] if kind == "mp3" else
             ["-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart"])
    base = ["ffmpeg", "-y", "-v", "error", *trim_args(trim), "-i", src]
    art = ["-i", cover, "-map", "0:a", "-map", "1:v", "-c:v", "mjpeg", "-vf", "crop='min(iw,ih)':'min(iw,ih)'",
           "-disposition:v", "attached_pic", "-metadata:s:v", "title=Album cover",
           "-metadata:s:v", "comment=Cover (front)"] if cover else ["-vn"]
    r = subprocess.run(base + art + codec + tags + [out], capture_output=True, text=True)
    if r.returncode != 0 and cover:   # a strange image shouldn't cost the song: retry without the art
        print(f"  [cover] couldn't add the cover art: {r.stderr[-200:]}")
        r = subprocess.run(base + ["-vn"] + codec + tags + [out], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + r.stderr[-300:])


# ---------------------------------------------------------------- worker
def run_job(job_id, url, kind, height, sub=None, trim=None, soft=False):
    """soft: the page keeps the file in its gallery, so subtitles stay a separate WebVTT track (burned in only on export)."""
    job = jobs[job_id]
    workdir = os.path.join(TMP, job_id)
    os.makedirs(workdir, exist_ok=True)
    progress = {}  # part name -> {done, total, speed}
    plock = threading.Lock()

    def make_hook(name):
        def hook(d):
            check_cancel(job)   # raising here stops yt-dlp mid-download
            if d["status"] not in ("downloading", "finished"):
                return
            with plock:
                p = progress.setdefault(name, {"done": 0, "total": 0, "speed": 0})
                p["done"] = d.get("downloaded_bytes") or p["done"]
                p["total"] = d.get("total_bytes") or d.get("total_bytes_estimate") or p["total"]
                p["speed"] = (d.get("speed") or 0) if d["status"] == "downloading" else 0
                done = sum(x["done"] for x in progress.values())
                total = sum(x["total"] for x in progress.values())
                speed = sum(x["speed"] for x in progress.values())
            job.update(percent=min(100.0, done / total * 100) if total else 0,
                       speed=f"{fmt_bytes(speed)}/s" if speed else "",
                       eta=fmt_eta((total - done) / speed) if speed and total > done else "")
        return hook

    def download(ydl, info, fmt, name):
        """Download one stream with the same yt-dlp session that extracted it (YouTube 403s otherwise)."""
        stream = dict(info)
        stream.pop("requested_formats", None)
        stream.update(fmt)
        path = os.path.join(workdir, f"{name}.{fmt['ext']}")
        ydl.dl(path, stream)
        if not os.path.isfile(path):
            raise RuntimeError("Download finished but no file was produced.")
        return path

    def hook(d):  # one hook for both streams, told apart by format id
        name = names_by_id.get((d.get("info_dict") or {}).get("format_id"))
        if name:
            make_hook(name)(d)

    try:
        check_cancel(job)
        job.update(status="working", stage="Fetching video info…")
        if kind in AUDIO:
            sel = ydl_opts(format="bestaudio/best")
        else:
            h = int(height or 1080)
            # closest res <= h, direct https over slow HLS, then H.264/AAC (no re-encode needed)
            sel = ydl_opts(format="bv*+ba/b", format_sort=[f"res:{h}", "proto:https", "vcodec:h264", "acodec:aac"])
        sel["progress_hooks"] = [hook]
        names_by_id = {}
        with new_ydl(url, sel) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
            except Exception as e:  # noqa: BLE001
                if not bot_retry(url, e):
                    raise
                ydl = new_ydl(url, sel)   # same options plus the Firefox login; the downloads below use this one
                info = ydl.extract_info(url, download=False)
            job["title"] = info.get("title")
            check_cancel(job)
            if trim:
                dur = info.get("duration") or 0
                start, end = trim[0] or 0.0, min(trim[1] or dur, dur) if dur else trim[1]
                if end is None or start >= end:
                    raise ValueError("The trim times don't fit this video.")
                trim = None if start <= 0 and dur and end >= dur else (start, end)   # whole video: no trim
            formats = info.get("requested_formats") or [info]
            names = ["video", "audio"] if len(formats) == 2 else ["media"]
            names_by_id = {f["format_id"]: n for f, n in zip(formats, names)}
            job.update(stage="Downloading video + audio…" if len(formats) == 2 else
                       "Downloading audio…" if kind in AUDIO else "Downloading…")
            # video and audio streams download at the same time
            sub_path = os.path.join(workdir, f"subs.{sub}.srt") if sub in SUB_LANGS else None
            pool = ThreadPoolExecutor(max_workers=3)
            try:
                futures = [pool.submit(download, ydl, info, f, n) for f, n in zip(formats, names)]
                sub_future = pool.submit(fetch_subtitles, ydl, info, sub, sub_path) if sub_path else None
                paths = [f.result() for f in futures]
                sub_ok = None
                if sub_future:
                    if not sub_future.done():   # video is in; say what we're still waiting on
                        job.update(stage="Getting subtitles…", percent=0, speed="", eta="")
                    try:
                        sub_ok = sub_future.result(timeout=SUB_WAIT)
                    except FuturesTimeout:
                        print(f"  [subtitles] {sub}: gave up after {SUB_WAIT}s, saving the video without them")
                        sub_ok = False
            finally:
                pool.shutdown(wait=False, cancel_futures=True)   # never wait on a stuck subtitle request
            cover = fetch_cover(ydl, info, workdir)   # MP3/M4A cover art, and the gallery's thumbnail
            job["cover"] = cover
        check_cancel(job)

        out = os.path.join(workdir, "final." + kind)
        if kind in AUDIO:
            make_audio(job, paths[0], out, kind, info, cover, trim)
        else:
            video, audio = (paths + [None])[:2]
            v, a = probe_codecs(video)
            have = bool(sub_ok) and not (trim and not shift_srt(sub_path, *trim))   # none left inside a clip: no subtitles
            burn = sub_path if have and not soft else None   # subtitles chosen and fetched: draw them into the video
            if have and soft:
                job["vtt"] = srt_to_vtt(sub_path, os.path.join(workdir, "subs.vtt"))
            if not burn and not trim and not audio and v == "h264" and a in ("aac", None) and video.endswith(".mp4"):
                out = video  # already iPhone-ready, nothing to do
            else:
                try:
                    merge_for_ios(job, video, audio, out, info.get("duration"), burn, trim)
                except RuntimeError as e:
                    if not burn:
                        raise
                    print(f"  [subtitles] burn-in failed, saving the video without it: {e}")
                    merge_for_ios(job, video, audio, out, info.get("duration"), None, trim)
        for p in paths:
            if p != out and os.path.exists(p):
                os.remove(p)
        check_cancel(job)
        if sub_ok:
            job.update(sub_status="ok")
        elif sub_path:
            job.update(sub_status="failed")   # video still downloads; the page explains subtitles are down
        job.update(status="done", stage="Ready", percent=100, path=out, ended=time.time(),
                   filename=f"{safe_name(info.get('title'))}{' (clip)' if trim else ''}.{kind}", size=os.path.getsize(out))
        track(True)
        if not job.get("batch"):
            notify(job, "one", f"/?done={job_id}", title=info.get("title") or job["filename"])
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(workdir, ignore_errors=True)   # partial files go straight away
        if job.get("cancel"):
            job.update(status="cancelled", stage="Cancelled", ended=time.time())
            return
        job.update(status="error", error=friendly_error(e), ended=time.time())
        note_error(job, e)
        track(False, job["error"])
        if not job.get("batch"):
            notify(job, "fail", f"/?done={job_id}", title=job.get("title") or job["error"])


TMP_MAX = 25 * 1024 ** 3      # temp folder cap: past this, finished downloads go early (oldest first)
DISK_MIN = 5 * 1024 ** 3      # ... and the same when the disk has less than this free
ORPHAN_AGE = 30 * 60          # leftovers no download claims (crashes, old runs) go once they're this old
cleaned = {"files": 0, "bytes": 0, "last": 0}


def _size_and_age(path):
    """Total bytes under path and the newest modification time in it."""
    size, newest = 0, 0
    for root, _, fs in os.walk(path) if os.path.isdir(path) else [(os.path.dirname(path), [], [os.path.basename(path)])]:
        for f in fs:
            try:
                st = os.stat(os.path.join(root, f))
                size += st.st_size; newest = max(newest, st.st_mtime)
            except OSError:
                pass
    try:
        newest = max(newest, os.stat(path).st_mtime)
    except OSError:
        pass
    return size, newest


def _remove(path, why):
    size, _ = _size_and_age(path)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.remove(path)
        except OSError:
            pass
    if not os.path.exists(path):
        cleaned["files"] += 1; cleaned["bytes"] += size; cleaned["last"] = time.time()
        print(f"  [cleanup] removed {os.path.basename(path)} ({fmt_bytes(size)}): {why}")
    return size


def sweep_tmp():
    """Leftovers in tmp_downloads that no download owns, and finished downloads early when space runs low.
    Never touches a download that's queued or still working."""
    now = time.time()
    with lock:
        known = set(jobs) | set(batches)
        busy = {jid for jid, j in jobs.items() if j["status"] not in ("done", "error", "cancelled")}
        busy |= {bid for bid, b in batches.items() if any(jid in busy for jid in b["jobs"])}
    try:
        names = os.listdir(TMP)
    except OSError:
        return
    sizes = {}
    for name in names:
        path = os.path.join(TMP, name)
        size, newest = _size_and_age(path)
        sizes[name] = size
        if name not in known and now - newest > ORPHAN_AGE:
            _remove(path, "left over")
            sizes.pop(name)
    total = sum(sizes.values())
    try:
        free = shutil.disk_usage(TMP).free
    except OSError:
        free = DISK_MIN
    if total <= TMP_MAX and free >= DISK_MIN:
        return
    with lock:   # oldest finished first (served ones before unsaved ones)
        done = sorted((jid for jid in sizes if jid in jobs and jid not in busy),
                      key=lambda jid: (not jobs[jid].get("served"), jobs[jid].get("ended") or jobs[jid]["created"]))
    for jid in done:
        if total <= TMP_MAX and free >= DISK_MIN:
            break
        freed = _remove(os.path.join(TMP, jid), "running out of space")
        total -= freed; free += freed
        with lock:
            jobs.pop(jid, None)


def cleaner():
    n = 0
    while True:
        time.sleep(60)
        n += 1
        if n % 5 == 0:   # every 5 minutes
            try:
                sweep_tmp()
            except Exception as e:  # noqa: BLE001
                print(f"  [cleanup] failed: {e}")
        for pid, p in list(PHOTOS.items()):   # photo sets live in memory: forget them after an hour
            if time.time() - p["created"] > MAX_AGE:
                PHOTOS.pop(pid, None)
        now = time.time()
        with lock:
            for jid, j in list(jobs.items()):
                if j["status"] in ("queued", "working"):   # playlist items wait their turn: never expire those
                    continue
                ended = j.get("ended") or j["created"]
                expired = now - ended > MAX_AGE
                served = j.get("served") and now - j["served"] > KEEP_AFTER_SERVE
                if expired or served or (j["status"] == "error" and now - ended > 300):
                    shutil.rmtree(os.path.join(TMP, jid), ignore_errors=True)
                    jobs.pop(jid, None)
            for bid, b in list(batches.items()):
                if not any(jid in jobs for jid in b["jobs"]):
                    shutil.rmtree(os.path.join(TMP, bid), ignore_errors=True)
                    batches.pop(bid, None)



# ---------------------------------------------------------------- one person on one PC
HOME_KEY = "sevenammly.home"


def usage_log(*a, **k):
    return None


def usage_set(*a, **k):
    pass


def usage_after_job(*a, **k):
    pass


def mine(j):
    return True


def busy_check():
    return None


@app.before_request
def gate():
    g.home, g.device = True, "home"
    if (request.content_length or 0) > 2 * 1024 * 1024 and not (request.method == "PUT" and request.path.startswith("/api/burn/")):
        return jsonify(error="Bad request."), 413
    return None


@app.after_request
def headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


@app.get("/api/me")
def me():
    return jsonify(home=True, signed_in=True)


# ---------------------------------------------------------------- routes
@app.get("/")
def index():
    return send_file(os.path.join(BASE, "index.html"))


@app.get("/<any('logo.svg', 'apple-touch-icon.png', 'icon-192.png', 'icon-512.png', 'favicon.ico'):name>")
def icon(name):
    return send_file(os.path.join(BASE, "logo.svg" if name == "favicon.ico" else name))


@app.post("/api/info")
def info():
    url = (request.json or {}).get("url", "").strip()
    if not is_supported(url):
        return jsonify(error=UNSUPPORTED), 400
    if THREADS.search(url):   # yt-dlp can't read Threads: 7ammly's own reader
        try:
            found = threads_post(url)
        except ValueError as e:
            track(False, str(e))
            return jsonify(error=str(e)), 400
        track(True)
        return photo_reply(url, found)
    for attempt in (1, 2):
        try:
            # a playlist is only listed (fast); a single video is read in full. A video link with &list= stays one video.
            with new_ydl(url, ydl_opts(skip_download=True, extract_flat="in_playlist", playlistend=PLAYLIST_MAX)) as ydl:
                i = ydl.extract_info(url, download=False)
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 1 and bot_retry(url, e):
                continue
            if PHOTO_TRY.search(url):   # no video there? it may be a photo post
                try:
                    found = gallery(url)
                except ValueError as ge:
                    return jsonify(error=str(ge)), 400
                if found and found[0]:
                    track(True)
                    return photo_reply(url, found)
            track(False, friendly_error(e))
            return jsonify(error=friendly_error(e)), 400
    if i.get("_type") in ("playlist", "multi_video") and PHOTO_TRY.search(url) and not re.search(r"youtube|youtu\.be", url):
        try:   # a carousel: yt-dlp lists only its videos, gallery-dl gets the photos too
            found = gallery(url)
            if found and found[0] and any(not x["video"] for x in found[0]):
                return photo_reply(url, found)
        except ValueError:
            pass
    if i.get("_type") in ("playlist", "multi_video"):
        return playlist_info(i, url)
    if i.get("is_live"):
        return jsonify(error="Live streams can't be downloaded while they are live."), 400
    heights, formats = {}, i.get("formats") or [i]
    audio_only = all(f.get("vcodec") == "none" or f.get("ext") in ("mp3", "m4a", "opus", "ogg", "wav", "flac", "aac")
                     for f in formats)   # SoundCloud etc.: MP3 is the only choice
    for f in formats:
        vc = f.get("vcodec")
        h = f.get("height")
        if not h or vc == "none":
            continue
        native = vc is None or vc.startswith(("avc1", "h264"))   # codec not given (some sites): don't warn
        heights[h] = heights.get(h, False) or native
    qualities = [{"height": h, "native": heights[h]} for h in sorted(heights, reverse=True) if h >= 144]
    return jsonify(id=i.get("id"), title=i.get("title") or i.get("id"),
                   channel=i.get("channel") or i.get("uploader") or i.get("uploader_id"),
                   duration=i.get("duration"), thumbnail=i.get("thumbnail"), youtube=is_youtube(url),
                   audio_only=audio_only, site=i.get("extractor_key"),
                   url=i.get("webpage_url") or url, qualities=qualities, subs=sub_options(i), storyboard=storyboard(i))


# ---------------------------------------------------------------- photos
# Image posts and carousels (Instagram, X, Pinterest, TikTok photo mode...) come from gallery-dl: yt-dlp only does video.
PHOTOS = {}   # photo set id -> {"items": [...], "title", "owner", "created"}
PHOTO_TRY = re.compile(r"instagram\.com|x\.com|twitter\.com|pinterest\.|pin\.it|tiktok\.com|reddit\.com|redd\.it|facebook\.com", re.I)
PHOTO_EXT = {"jpg", "jpeg", "png", "webp", "gif", "heic", "avif"}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def gallery(url):
    """The photos (and any videos) in a post, via gallery-dl. [] if it has none; raises with a friendly message."""
    cmd = [sys.executable, "-m", "gallery_dl", "-j", "-q"]
    if cookie_file(url):
        cmd += ["--cookies", cookie_file(url)]
    try:
        r = subprocess.run(cmd + [url], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        data = json.loads(r.stdout or "[]")
    except (subprocess.TimeoutExpired, ValueError):
        return []
    items, title, login = [], "", False
    for e in data:
        if not isinstance(e, list) or not e:
            continue
        if e[0] == -1 or (isinstance(e[-1], dict) and e[-1].get("error")):   # gallery-dl reports errors this way
            msg = str(e[-1]).lower()
            login = login or any(k in msg for k in ("401", "403", "login", "cookies", "unauthorized"))
            continue
        if e[0] != 3 or len(e) < 3 or not isinstance(e[2], dict):
            continue
        kw, link = e[2], e[1]
        if link.startswith("ytdl:"):
            continue
        ext = (kw.get("extension") or "jpg").lower()
        if ext in ("mp3", "m4a", "aac", "opus", "ogg", "wav"):   # TikTok slideshows carry their music track: skip it
            continue
        title = (title or kw.get("content") or kw.get("description") or kw.get("title")
                 or (kw.get("author") or {}).get("nick") or (kw.get("author") or {}).get("name") or "")
        items.append({"url": link, "fallback": [x for x in kw.get("_fallback") or [] if isinstance(x, str)][:3],
                      "ext": "jpg" if ext == "jpeg" else ext, "w": kw.get("width"), "h": kw.get("height"),
                      "video": ext not in PHOTO_EXT})
    if not items and (login or "401" in r.stderr or "login" in r.stderr.lower()):
        cookie_note(url, False)
        found = instagram_embed(url)   # without a login, Instagram still shows the first photo
        if found:
            return found
        raise ValueError(NEEDS_LOGIN)
    if items:
        cookie_note(url, True)
    return items, " ".join(str(title).split())[:120]


def instagram_embed(url):
    """Instagram wants a login for its API, but the public embed page still shows a post's (first) photo."""
    m = re.search(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|tv)/([\w-]+)", url)
    if not m:
        return None
    try:
        r = requests.get(f"https://www.instagram.com/p/{m.group(1)}/embed/captioned/", timeout=20,
                         headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"})
    except requests.RequestException:
        return None
    tag = re.search(r'<img class="EmbeddedMediaImage"[^>]*>', r.text)
    if not tag:
        return None
    import html as _html
    srcset = re.search(r'srcset="([^"]+)"', tag.group(0))
    cands = [c.strip().rsplit(" ", 1) for c in _html.unescape(srcset.group(1)).split(",")] if srcset else []
    cands = [(int(w[:-1]) if w[:-1].isdigit() else 0, u) for u, w in cands if len((u, w)) == 2]
    best = max(cands)[1] if cands else _html.unescape(re.search(r'src="([^"]+)"', tag.group(0)).group(1))
    return [{"url": best, "fallback": [], "ext": "jpg", "w": max(cands)[0] if cands else None, "h": None, "video": False,
             "partial": True}], ""


def photo_reply(url, found):
    items, title = found
    pid = uuid.uuid4().hex
    PHOTOS[pid] = {"items": items, "title": title, "owner": g.device, "created": time.time(), "site": url}
    usage_log("photos", url=url[:500], title=(title or "")[:200], count=len(items), status="done")
    return jsonify(photos=True, id=pid, title=title or "Photos", url=url, partial=any(x.get("partial") for x in items),
                   items=[{"n": n, "ext": x["ext"], "w": x["w"], "h": x["h"], "video": x["video"]} for n, x in enumerate(items)])


def fetch_media(x, referer):
    """Bytes of one photo/video from the site's CDN (the first link that works)."""
    last = None
    for link in [x["url"]] + x["fallback"]:
        try:
            r = requests.get(link, headers={"User-Agent": UA, "Referer": referer}, timeout=60)
            if r.ok and r.content:
                return r.content, r.headers.get("Content-Type", "")
            last = r.status_code
        except requests.RequestException as e:
            last = e
    raise RuntimeError(f"couldn't fetch {x['url'][:80]}: {last}")


def photo_name(p, n):
    base = safe_name(p["title"])[:60] if p["title"] else "photo"
    return f"{base} {n + 1}.{p['items'][n]['ext']}" if len(p["items"]) > 1 else f"{base}.{p['items'][n]['ext']}"


@app.get("/api/photo/<pid>/<int:n>")
def photo_file(pid, n):
    p = PHOTOS.get(pid)
    if not p or not mine(p) or not 0 <= n < len(p["items"]):
        return "This file has expired. Go back and get it again. / انتهت صلاحية هذا الملف. ارجع وجِبه مرة أخرى.", 404, {"Content-Type": "text/plain; charset=utf-8"}
    x = p["items"][n]
    cache = x.get("_data")
    if cache is None:
        try:
            cache = x["_data"] = fetch_media(x, p["site"])
        except RuntimeError as e:
            print(f"  [photos] {e}")
            return "Couldn't get that file from the site. / تعذّر جلب هذا الملف من الموقع.", 502, {"Content-Type": "text/plain; charset=utf-8"}
    data, ctype = cache
    mime = ctype.split(";")[0] if ctype.startswith(("image/", "video/")) else ("video/mp4" if x["video"] else f"image/{x['ext']}")
    resp = Response(data, mimetype=mime)
    if not request.args.get("view"):
        resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + requests.utils.quote(photo_name(p, n))
    return resp


@app.get("/api/photozip/<pid>")
def photo_zip(pid):
    p = PHOTOS.get(pid)
    if not p or not mine(p):
        return "This file has expired. Go back and get it again. / انتهت صلاحية هذا الملف. ارجع وجِبه مرة أخرى.", 404, {"Content-Type": "text/plain; charset=utf-8"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for n, x in enumerate(p["items"]):
            try:
                if x.get("_data") is None:
                    x["_data"] = fetch_media(x, p["site"])
                z.writestr(f"{n + 1:02d} - {photo_name(p, n)}", x["_data"][0])
            except RuntimeError as e:
                print(f"  [photos] {e}")
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name=(safe_name(p["title"])[:60] if p["title"] else "photos") + ".zip")


# ---------------------------------------------------------------- Threads (no yt-dlp or gallery-dl support)
# A Threads post page carries the post as JSON in <script type="application/json" data-sjs> tags; each piece of media
# has image_versions2.candidates (sizes) or video_versions, and carousels list them in carousel_media. If that JSON
# isn't there (Threads changed, or wants a login), the page's og:video / og:image tags give at least the first item.
# Untested against a live post yet: written from how Threads pages are known to look.
THREADS = re.compile(r"^https?://([\w-]+\.)*threads\.(net|com)/", re.I)
THREADS_NO_POST = "That Threads link doesn't point to a post."
THREADS_EMPTY = "That Threads post has no photos or videos."
THREADS_FAIL = "Couldn't read that Threads post. It may be private or deleted, or Threads changed its page."


def _threads_media(p):
    """Items (gallery() format) for one Threads post object."""
    if p.get("carousel_media"):
        return [x for c in p["carousel_media"] if isinstance(c, dict) for x in _threads_media(c)]
    w, h = p.get("original_width"), p.get("original_height")
    vids = [v for v in p.get("video_versions") or [] if isinstance(v, dict) and v.get("url")]
    if vids:
        vids.sort(key=lambda v: -((v.get("width") or 0) * (v.get("height") or 0)))
        return [{"url": vids[0]["url"], "fallback": [v["url"] for v in vids[1:3]], "ext": "mp4", "w": w, "h": h, "video": True}]
    cands = [c for c in (p.get("image_versions2") or {}).get("candidates") or [] if isinstance(c, dict) and c.get("url")]
    if not cands:
        return []
    cands.sort(key=lambda c: -((c.get("width") or 0) * (c.get("height") or 0)))
    m = re.search(r"\.(jpe?g|png|webp|heic)(\?|$)", cands[0]["url"].split("?")[0] + "?", re.I)
    ext = (m.group(1).lower() if m else "jpg").replace("jpeg", "jpg")
    return [{"url": cands[0]["url"], "fallback": [c["url"] for c in cands[1:3]], "ext": ext,
             "w": cands[0].get("width") or w, "h": cands[0].get("height") or h, "video": False}]


def _threads_find(node, code, depth=0):
    """The post object with this shortcode, anywhere in a JSON tree."""
    if depth > 60:
        return None
    if isinstance(node, dict):
        if node.get("code") == code and any(k in node for k in ("image_versions2", "video_versions", "carousel_media", "caption")):
            return node
        node = list(node.values())
    if isinstance(node, list):
        for x in node:
            if isinstance(x, (dict, list)):
                hit = _threads_find(x, code, depth + 1)
                if hit is not None:
                    return hit
    return None


def threads_post(url):
    """(items, title) for a Threads post, like gallery(). Raises ValueError with a message for the page."""
    import html as _html
    from http.cookiejar import MozillaCookieJar
    m = re.search(r"threads\.(?:net|com)/(?:@([\w.]+)/)?(?:post|t)/([\w-]+)", url, re.I)
    if not m:
        raise ValueError(THREADS_NO_POST)
    user, code = m.group(1), m.group(2)
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Sec-Fetch-Mode": "navigate"})
    if cookie_file(url):
        jar = MozillaCookieJar()
        try:
            jar.load(cookie_file(url), ignore_discard=True, ignore_expires=True)
            s.cookies.update(jar)
        except (OSError, ValueError) as e:
            print(f"  [threads] couldn't read the cookies file: {e}")
    page = f"https://www.threads.com/{'@' + user + '/' if user else ''}post/{code}"
    try:
        r = s.get(page, timeout=25)
    except requests.RequestException as e:
        print(f"  [threads] {e}")
        raise ValueError("Couldn't reach the site. Check the server's internet connection.")
    if r.status_code == 404:
        raise ValueError(THREADS_FAIL)
    text = r.text
    post = None
    for blob in re.findall(r'<script type="application/json"[^>]*data-sjs[^>]*>(.*?)</script>', text, re.S):
        if code not in blob:
            continue
        try:
            post = _threads_find(json.loads(blob), code)
        except ValueError:
            continue
        if post:
            break
    if post:
        items = _threads_media(post)
        if not items:   # a quote or repost: the photos/videos belong to the post inside it
            share = (post.get("text_post_app_info") or {}).get("share_info") or {}
            for inner in (share.get("quoted_post"), share.get("reposted_post")):
                if isinstance(inner, dict) and not items:
                    items = _threads_media(inner)
                    if items:
                        print(f"  [threads] {code}: media taken from the {'quoted' if inner is share.get('quoted_post') else 'reposted'} post")
        title = ((post.get("caption") or {}).get("text") or (post.get("user") or {}).get("username") or "")
        if not items:
            raise ValueError(THREADS_EMPTY)
        print(f"  [threads] {code}: {len(items)} item(s) from the page data")
        return items, " ".join(str(title).split())[:120]
    # plan B: the share preview tags (first photo or video only)
    meta = {k.lower(): _html.unescape(v) for k, v in re.findall(
        r'<meta[^>]+(?:property|name)="((?:og|twitter):[\w:]+)"[^>]+content="([^"]*)"', text)}
    title = meta.get("og:description") or meta.get("og:title") or ""
    vid = meta.get("og:video:secure_url") or meta.get("og:video")
    img = meta.get("og:image")
    print(f"  [threads] {code}: no page data (HTTP {r.status_code}), share tags: {'video' if vid else 'image' if img else 'none'}")
    if vid:
        return [{"url": vid, "fallback": [], "ext": "mp4", "w": None, "h": None, "video": True, "partial": True}], title[:120]
    if img and "/static" not in img:   # the static Threads logo means there's no media
        return [{"url": img, "fallback": [], "ext": "jpg", "w": None, "h": None, "video": False, "partial": True}], title[:120]
    # a real post page without media still has its text in the tags; a login wall or error page doesn't
    raise ValueError(THREADS_EMPTY if r.status_code == 200 and "login" not in r.url and meta.get("og:description") else THREADS_FAIL)


def storyboard(i):
    """YouTube's preview sprite sheets (the frames you see when scrubbing), for the trim filmstrip. None elsewhere."""
    sbs = [f for f in i.get("formats") or [] if f.get("format_note") == "storyboard"
           and f.get("fragments") and f.get("rows") and f.get("columns") and f.get("fps")]
    if not sbs:
        return None
    f = min(sbs, key=lambda f: abs((f.get("width") or 0) - 160))   # 160x90 frames: sharp enough, few sheets
    return {"w": f["width"], "h": f["height"], "rows": f["rows"], "cols": f["columns"], "fps": f["fps"],
            "sheets": [x["url"] for x in f["fragments"]]}


def playlist_info(i, url):
    items = []
    for e in i.get("entries") or []:
        if not e or e.get("title") in ("[Private video]", "[Deleted video]"):
            continue
        vid, link = e.get("id"), e.get("url") or e.get("webpage_url")
        if e.get("ie_key") == "Youtube" and vid:
            link = f"https://www.youtube.com/watch?v={vid}"
        if not link:
            continue
        thumbs = e.get("thumbnails") or []
        thumb = (f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg" if e.get("ie_key") == "Youtube"
                 else e.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None))
        items.append({"url": link, "title": e.get("title") or vid or link, "duration": e.get("duration"), "thumbnail": thumb})
    if not items:
        return jsonify(error="This playlist is empty or private."), 400
    return jsonify(playlist=True, title=i.get("title") or "Playlist", channel=i.get("channel") or i.get("uploader"),
                   url=i.get("webpage_url") or url, items=items)


def run_batch(bid, job_ids, urls, kind, height):
    for jid, url in zip(job_ids, urls):   # one at a time: kinder to YouTube, and the first ones are ready sooner
        if jid in jobs:
            jobs[jid]["created"] = time.time()
            run_job(jid, url, kind, height)
    b = batches.get(bid)
    if b:
        ready = sum(1 for j in job_ids if jobs.get(j, {}).get("status") == "done")
        notify(b, "batch", f"/?batch={bid}", n=ready, t=len(job_ids))


@app.post("/api/cancel/<job_id>")
def cancel_job(job_id):
    j = jobs.get(job_id)
    if not j or not mine(j):
        return jsonify(error="That download has already gone."), 404
    if j.get("status") in ("queued", "working"):
        j["cancel"] = True
        if j.get("status") == "queued":
            j.update(status="cancelled", stage="Cancelled", ended=time.time())
    return jsonify(ok=True)


@app.post("/api/batch/<bid>/cancel")
def cancel_batch(bid):
    b = batches.get(bid)
    if not b or not mine(b):
        return jsonify(error="That download has already gone."), 404
    for jid in b["jobs"]:
        cancel_job(jid)
    return jsonify(ok=True)


@app.post("/api/batch")
def start_batch():
    d = request.json or {}
    items = [x for x in (d.get("items") or []) if isinstance(x, dict)][:PLAYLIST_MAX]
    urls, kind = [str(x.get("url", "")).strip() for x in items], d.get("kind", "mp4")
    kind = "m4a" if kind == "mp3" and d.get("audio") == "m4a" else kind
    if not urls or kind not in KINDS or not all(is_supported(u) for u in urls):
        return jsonify(error="Bad request."), 400
    if why := busy_check():
        return jsonify(error=why), 429
    bid, ids = uuid.uuid4().hex, [uuid.uuid4().hex for _ in urls]
    with lock:
        for jid, x in zip(ids, items):
            jobs[jid] = {"status": "queued", "stage": "Queued…", "percent": 0, "created": time.time(), "batch": bid, "owner": g.device,
                         "title": str(x.get("title") or "")[:300], "thumb": str(x.get("thumbnail") or "")[:1000]}
        batches[bid] = {"jobs": ids, "created": time.time(), "owner": g.device, "lang": d.get("lang"),
                        "seen": time.time(), "name": str(d.get("name") or "")[:200]}
    uid = usage_log(kind, url=str(d.get("url") or urls[0])[:500], title=str(d.get("name") or "")[:200] or None,
                    count=len(urls), playlist=True, height=d.get("height") if kind == "mp4" else None)

    def work():
        run_batch(bid, ids, urls, kind, d.get("height"))
        st = [jobs.get(j, {}).get("status") for j in ids]
        usage_set(uid, status="cancelled" if "cancelled" in st and "done" not in st else
                  "done" if "done" in st else "error", done=st.count("done"))
    threading.Thread(target=work, daemon=True).start()
    return jsonify(id=bid, jobs=ids)


@app.get("/api/batch/<bid>")
def batch_progress(bid):
    b = batches.get(bid)
    if not b or not mine(b):
        return jsonify(error="This download expired. Start it again."), 404
    b["seen"] = time.time()   # the page is watching: no notification needed
    keys = ("status", "stage", "percent", "speed", "eta", "error", "filename", "size", "title", "thumb")
    items = [dict({k: jobs[j].get(k) for k in keys}, id=j) if j in jobs else {"id": j, "status": "error",
             "error": "This download expired. Start it again."} for j in b["jobs"]]
    return jsonify(items=items, name=b.get("name"))


@app.get("/api/zip/<bid>")
def batch_zip(bid):
    """Every finished item of a playlist in one .zip (stored, not compressed: video doesn't shrink)."""
    b = batches.get(bid)
    b = b if b and mine(b) else None
    done = [jobs[j] for j in (b or {}).get("jobs", []) if j in jobs and jobs[j]["status"] == "done"
            and os.path.isfile(jobs[j].get("path", ""))]
    if not done:
        return "This file has expired. Go back and download it again. / انتهت صلاحية هذا الملف. ارجع وحمّله مرة أخرى.", 404, {"Content-Type": "text/plain; charset=utf-8"}
    os.makedirs(os.path.join(TMP, bid), exist_ok=True)
    path = os.path.join(TMP, bid, "playlist.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        for n, j in enumerate(done, 1):
            z.write(j["path"], f"{n:02d} - {j['filename']}")
            j.setdefault("served", time.time())
    return send_file(path, mimetype="application/zip", as_attachment=True,
                     download_name=f"{safe_name(request.args.get('name') or 'playlist')}.zip")


@app.post("/api/download")
def start_download():
    d = request.json or {}
    url, kind = d.get("url", "").strip(), d.get("kind", "mp4")
    kind = "m4a" if kind == "mp3" and d.get("audio") == "m4a" else kind
    if not is_supported(url) or kind not in KINDS:
        return jsonify(error="Bad request."), 400
    if why := busy_check():
        return jsonify(error=why), 429
    job_id = uuid.uuid4().hex
    with lock:
        jobs[job_id] = {"status": "queued", "stage": "Queued…", "percent": 0, "created": time.time(), "owner": g.device,
                        "lang": d.get("lang"), "seen": time.time()}
    sub = d.get("sub") if d.get("sub") in SUB_LANGS and kind == "mp4" else None   # subtitles go into the picture
    try:
        start, end = parse_time(d.get("start")), parse_time(d.get("end"))
    except ValueError:
        return jsonify(error="Use times like 1:30 or 90."), 400
    if start is not None and end is not None and start >= end:
        return jsonify(error="The end time must be after the start time."), 400
    trim = (start, end) if start or end else None
    jobs[job_id].update(sub_size=d.get("sub_size") if d.get("sub_size") in SUB_SIZES else "m",
                        sub_pos="top" if d.get("sub_pos") == "top" else "bottom")
    uid = usage_log(kind, url=url[:500], height=d.get("height") if kind == "mp4" else None,
                    trim=bool(trim), sub=sub, title=str(d.get("title") or "")[:200])

    def work():
        run_job(job_id, url, kind, d.get("height"), sub, trim, bool(d.get("soft")))
        usage_after_job(uid, job_id)
    threading.Thread(target=work, daemon=True).start()
    return jsonify(id=job_id)


@app.get("/api/progress/<job_id>")
def progress(job_id):
    j = jobs.get(job_id)
    if not j or not mine(j):
        return jsonify(status="error", error="This download expired. Start it again."), 404
    j["seen"] = time.time()   # the page is watching: no notification needed
    keys = ("status", "stage", "percent", "speed", "eta", "error", "filename", "size", "sub_status", "title")
    return jsonify(dict({k: j.get(k) for k in keys}, subs=bool(j.get("vtt")), cover=bool(j.get("cover"))))


# ---------------------------------------------------------------- gallery: soft subtitles, thumbnails, burn-in on export
def job_file(job_id, key):
    j = jobs.get(job_id)
    path = j and mine(j) and j.get(key)
    return path if path and os.path.isfile(path) else None


@app.get("/api/subs/<job_id>")
def job_subs(job_id):
    """The download's subtitles as WebVTT (the page stores them with the video in its gallery)."""
    path = job_file(job_id, "vtt")
    if not path:
        return jsonify(error="This download expired. Start it again."), 404
    return send_file(path, mimetype="text/vtt", max_age=0)


@app.get("/api/cover/<job_id>")
def job_cover(job_id):
    path = job_file(job_id, "cover")
    if not path:
        return jsonify(error="This download expired. Start it again."), 404
    return send_file(path, mimetype="image/jpeg", max_age=0)


BURN_MAX = 8 * 1024 ** 3   # biggest video the page may send back to have its subtitles drawn in
BURN_PART = 8 * 1024 * 1024


@app.post("/api/burn")
def burn_start():
    """Step 1 of "Save to Photos" for a gallery video with subtitles: the page sends the WebVTT and the style.
    Step 2 (PUT) sends the video itself; then it's a normal job: /api/progress, /api/file."""
    d = request.json or {}
    src = d.get("job") and job_file(str(d["job"]), "path")   # a download still on the PC: burn from its copy, no upload
    vtt = job_file(str(d["job"]), "vtt") if src else None
    if vtt:
        with open(vtt, encoding="utf-8") as f:
            cues = parse_cues(f.read())
    else:
        cues = parse_cues(str(d.get("vtt") or "")[:5_000_000].encode("utf-8", "replace").decode("utf-8"))   # no stray surrogates
    if not cues:
        return jsonify(error="Bad request."), 400
    if why := busy_check():
        return jsonify(error=why), 429
    job_id = uuid.uuid4().hex
    workdir = os.path.join(TMP, job_id)
    os.makedirs(workdir, exist_ok=True)
    write_srt(cues, os.path.join(workdir, "subs.srt"))
    name = safe_name(str(d.get("name") or "video")[:150])
    with lock:
        jobs[job_id] = {"status": "waiting", "stage": "Uploading…", "percent": 0, "created": time.time(), "owner": g.device,
                        "sub_size": d.get("sub_size") if d.get("sub_size") in SUB_SIZES else "m",
                        "sub_pos": "top" if d.get("sub_pos") == "top" else "bottom", "filename": name + ".mp4", "title": name}
    if src:
        shutil.copyfile(src, os.path.join(workdir, "in.mp4"))
        jobs[job_id].update(status="working", stage="Adding subtitles to the video…")
        threading.Thread(target=run_burn, args=(job_id,), daemon=True).start()
    return jsonify(id=job_id, started=bool(src))


def run_burn(job_id):
    job, workdir = jobs[job_id], os.path.join(TMP, job_id)
    try:
        src, out = os.path.join(workdir, "in.mp4"), os.path.join(workdir, "final.mp4")
        merge_for_ios(job, src, None, out, media_duration(src), os.path.join(workdir, "subs.srt"))
        os.remove(src)
        job.update(status="done", stage="Ready", percent=100, path=out, ended=time.time(), size=os.path.getsize(out))
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(workdir, ignore_errors=True)
        if job.get("cancel"):
            job.update(status="cancelled", stage="Cancelled", ended=time.time())
        else:
            print(f"  [burn] {e}")
            job.update(status="error", error=friendly_error(e), ended=time.time())
            note_error(job, e)


@app.put("/api/burn/<job_id>")
def burn_upload(job_id):
    """The video comes in pieces of up to BURN_PART (each one passes the sign-in check before waitress takes more),
    in order: ?at=<bytes so far>. ?last=1 on the final piece starts the burn."""
    j = jobs.get(job_id)
    if not j or not mine(j) or j.get("status") != "waiting":
        return jsonify(error="This download expired. Start it again."), 404
    path = os.path.join(TMP, job_id, "in.mp4")
    have = os.path.getsize(path) if os.path.exists(path) else 0
    if request.args.get("at", type=int) != have:
        return jsonify(error="Bad request.", at=have), 409
    data = request.get_data(cache=False)
    if have + len(data) > BURN_MAX:
        j.update(status="error", error="Bad request.", ended=time.time())
        return jsonify(error="Bad request."), 400
    with open(path, "ab") as f:
        f.write(data)
    j["percent"] = 0
    if request.args.get("last") == "1":
        if not have + len(data):
            return jsonify(error="Bad request."), 400
        j.update(status="working", stage="Adding subtitles to the video…")
        threading.Thread(target=run_burn, args=(job_id,), daemon=True).start()
    return jsonify(ok=True, at=have + len(data))


@app.get("/api/thumb/<vid>")
def thumbnail(vid):
    # the video's thumbnail as a full-size JPG download (biggest one YouTube has)
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
        return jsonify(error="Bad request."), 400
    with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
        for size in ("maxresdefault", "sddefault", "hqdefault"):
            try:
                data = ydl.urlopen(f"https://i.ytimg.com/vi/{vid}/{size}.jpg").read()
            except Exception:  # noqa: BLE001 - not every video has every size
                continue
            if len(data) > 2000:  # YouTube's "no image" placeholder is tiny
                name = f"{safe_name(request.args.get('name') or vid)}.jpg"
                return send_file(io.BytesIO(data), mimetype="image/jpeg", as_attachment=True, download_name=name)
    return "Couldn't get this thumbnail. / تعذّر جلب الصورة المصغّرة.", 404, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/api/file/<job_id>")
def get_file(job_id):
    j = jobs.get(job_id)
    if not j or not mine(j) or j.get("status") != "done" or not os.path.isfile(j.get("path", "")):
        return "This file has expired. Go back and download it again. / انتهت صلاحية هذا الملف. ارجع وحمّله مرة أخرى.", 404, {"Content-Type": "text/plain; charset=utf-8"}
    j.setdefault("served", time.time())
    mime = {"mp3": "audio/mpeg", "m4a": "audio/mp4"}.get(j["filename"].rsplit(".", 1)[-1], "video/mp4")
    name = j["filename"]
    if request.args.get("name", "").strip():   # renamed on the done screen
        name = safe_name(request.args["name"][:150]) + "." + j["filename"].rsplit(".", 1)[-1]
    return send_file(j["path"], mimetype=mime, as_attachment=True, download_name=name)


def serve(port=PORT):
    from waitress import serve as wserve
    wserve(app, host="127.0.0.1", port=port, threads=12, ident="7ammly", max_request_body_size=BURN_PART + 1024,
           channel_timeout=300)


if __name__ == "__main__":
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    threading.Thread(target=cleaner, daemon=True).start()
    print(f"\n  7ammly engine on http://127.0.0.1:{PORT}  (Ctrl+C to stop)\n")
    serve()

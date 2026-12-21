"""Where the Windows app keeps things. Imported first: it also puts the bundled tools on PATH and picks
the newest yt-dlp (the one shipped inside the app, or a newer one fetched by "Update yt-dlp")."""
import json
import os
import subprocess
import sys

FROZEN = getattr(sys, "frozen", False)
RES = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))     # bundled read-only files
DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share"), "7ammly")
PYLIB = os.path.join(DATA, "pylib")          # yt-dlp updates: pylib/<version>/, pylib/current.txt names the one in use
BIN = os.path.join(RES, "bin")               # ffmpeg.exe, ffprobe.exe, deno.exe
SETTINGS = os.path.join(DATA, "settings.json")


def downloads_dir():
    """The user's real Downloads folder (it can be moved to another drive), else ~/Downloads."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import uuid
            guid = uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}")   # FOLDERID_Downloads

            class GUID(ctypes.Structure):
                _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]
            g = GUID(guid.fields[0], guid.fields[1], guid.fields[2], (ctypes.c_ubyte * 8)(*guid.bytes[8:]))
            p = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p)) == 0:
                path = p.value
                ctypes.windll.ole32.CoTaskMemFree(p)
                return path
        except Exception:  # noqa: BLE001
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("out", os.path.join(downloads_dir(), "7ammly"))
    s.setdefault("clip", True)
    s.setdefault("h264", False)   # convert 1440p/4K (VP9/AV1) to H.264: only needed for phones and some editors
    return s


def save_settings(s):
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SETTINGS)


def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).strip().split("."))
    except ValueError:
        return (0,)


def bundled_ytdlp():
    try:
        with open(os.path.join(RES, "ytdlp_bundled.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        try:
            from importlib.metadata import version
            return version("yt-dlp")
        except Exception:  # noqa: BLE001
            return "0"


def updated_ytdlp():
    """(version, folder) of a downloaded yt-dlp update, or (None, None)."""
    try:
        with open(os.path.join(PYLIB, "current.txt"), encoding="utf-8") as f:
            v = f.read().strip()
    except OSError:
        return None, None
    d = os.path.join(PYLIB, v)
    return (v, d) if v and os.path.isdir(os.path.join(d, "yt_dlp")) else (None, None)


def _no_console_windows():
    """The app has no console, so every ffmpeg/ffprobe/deno it starts would flash a black window. Stop that."""
    if os.name != "nt":
        return
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    orig = subprocess.Popen.__init__

    def init(self, *a, **kw):
        kw["creationflags"] = kw.get("creationflags", 0) | flag
        orig(self, *a, **kw)
    subprocess.Popen.__init__ = init


def setup():
    os.makedirs(DATA, exist_ok=True)
    if os.path.isdir(BIN):
        os.environ["PATH"] = BIN + os.pathsep + os.environ.get("PATH", "")
    v, d = updated_ytdlp()
    if v and vtuple(v) > vtuple(bundled_ytdlp()):
        sys.path.insert(0, d)
        # the packaged app imports from its own archive first: point yt-dlp's imports at the update instead
        from importlib.machinery import PathFinder

        class _Update:
            @staticmethod
            def find_spec(name, path=None, target=None):
                if name.split(".")[0] not in ("yt_dlp", "yt_dlp_ejs"):
                    return None
                return PathFinder.find_spec(name, [d] if path is None else path)
        sys.meta_path.insert(0, _Update)
    _no_console_windows()

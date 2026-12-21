"""7ammly for Windows: starts the local server and opens it in an app window.

7ammly.exe                         open the app (or bring the open one to the front)
7ammly.exe <link>                  open the app with that link in the box
7ammly.exe sevenammly://download?url=<link>   the same, from the browser extension
7ammly.exe -m gallery_dl ...       used by the app itself to run gallery-dl (photos)"""
import sys

if sys.argv[1:3] == ["-m", "gallery_dl"]:      # the packaged app has no python.exe: it runs gallery-dl itself
    import paths
    paths.setup()
    sys.argv = ["gallery-dl"] + sys.argv[3:]
    if sys.stdout is None:   # no console: write to the pipes the app gave us
        sys.stdout = open(1, "w", encoding="utf-8", closefd=False)  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(2, "w", encoding="utf-8", closefd=False)  # noqa: SIM115
    from gallery_dl import main as _gdl
    sys.exit(_gdl())

import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402

import paths as P  # noqa: E402

INSTANCE = os.path.join(P.DATA, "instance.json")
AUMID = "7ammly.Desktop"   # the Start menu shortcut carries the same id, so notifications show as 7ammly


# ---------------------------------------------------------------- real full screen (edge to edge, no frame, no gaps)
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.windll.user32
    u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    u32.MonitorFromWindow.restype = wintypes.HMONITOR
    u32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    def _dwm(h, attr, val):
        try:
            v = ctypes.c_int(val)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(wintypes.HWND(h), attr, ctypes.byref(v), ctypes.sizeof(v))
        except Exception:  # noqa: BLE001
            pass

_saved = {}


def hwnd_of(w):
    return int(w.native.Handle.ToInt64())


def set_fullscreen(w, on):
    """Like a browser's F11: drop the frame and cover the whole monitor, then put everything back."""
    h = hwnd_of(w)
    GWL_STYLE, WS_CAPTION, WS_THICKFRAME = -16, 0x00C00000, 0x00040000
    flags = 0x0004 | 0x0200 | 0x0020          # SWP_NOZORDER | SWP_NOOWNERZORDER | SWP_FRAMECHANGED
    if on:
        if h in _saved:
            return
        zoomed = bool(u32.IsZoomed(h))
        if zoomed:
            u32.ShowWindow(h, 9)              # SW_RESTORE: a maximized window won't cover the taskbar
        style = u32.GetWindowLongPtrW(h, GWL_STYLE)   # read after restoring, or it still says "maximized"
        r = wintypes.RECT()
        u32.GetWindowRect(h, ctypes.byref(r))
        _saved[h] = (style, (r.left, r.top, r.right - r.left, r.bottom - r.top), zoomed)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(mi)
        u32.GetMonitorInfoW(u32.MonitorFromWindow(h, 2), ctypes.byref(mi))
        m = mi.rcMonitor
        u32.SetWindowLongPtrW(h, GWL_STYLE, style & ~(WS_CAPTION | WS_THICKFRAME))
        _dwm(h, 33, 1)                        # square corners
        _dwm(h, 34, -2)                       # no border colour line
        u32.SetWindowPos(h, None, m.left, m.top, m.right - m.left, m.bottom - m.top, flags)
    else:
        if h not in _saved:
            return
        style, (x, y, cx, cy), zoomed = _saved.pop(h)
        u32.SetWindowLongPtrW(h, GWL_STYLE, style)
        _dwm(h, 33, 0)
        _dwm(h, 34, -1)
        u32.SetWindowPos(h, None, x, y, cx, cy, flags)
        if zoomed:
            u32.ShowWindow(h, 3)              # SW_MAXIMIZE


# ---------------------------------------------------------------- the window opens where it was last closed (same monitor, size, maximized)
PLACE = os.path.join(P.DATA, "window.json")

if os.name == "nt":
    class WINDOWPLACEMENT(ctypes.Structure):
        _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                    ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT), ("rcNormalPosition", wintypes.RECT)]


def save_place(w):
    try:
        h = hwnd_of(w)
        wp = WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(wp)
        if not u32.GetWindowPlacement(h, ctypes.byref(wp)):
            return
        r = wp.rcNormalPosition
        rect, zoomed = [r.left, r.top, r.right, r.bottom], wp.showCmd == 3
        if h in _saved:                       # closed while full screen: keep the size it had before
            _, (x, y, cx, cy), zoomed = _saved[h]
            rect = [x, y, x + cx, y + cy]
        with open(PLACE, "w", encoding="utf-8") as f:
            json.dump({"rect": rect, "max": zoomed}, f)
    except Exception as e:  # noqa: BLE001
        print(f"  [window] {e}")


def load_place(w):
    try:
        with open(PLACE, encoding="utf-8") as f:
            d = json.load(f)
        r = wintypes.RECT(*d["rect"])
        if r.right - r.left < 300 or r.bottom - r.top < 300:
            return
        u32.MonitorFromRect.restype = wintypes.HMONITOR
        if not u32.MonitorFromRect(ctypes.byref(r), 0):     # that monitor isn't connected anymore
            return
        wp = WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(wp)
        u32.GetWindowPlacement(hwnd_of(w), ctypes.byref(wp))
        wp.rcNormalPosition = r
        wp.showCmd = 3 if d.get("max") else 1
        u32.SetWindowPlacement(hwnd_of(w), ctypes.byref(wp))
    except Exception:  # noqa: BLE001  (first launch: no file yet)
        pass


def toast(title, text):
    """A Windows notification (7ammly's own when installed, else it shows under Windows PowerShell)."""
    if os.name != "nt":
        return
    lnk = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\7ammly.lnk")
    app_id = AUMID if os.path.isfile(lnk) else r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$t = $x.GetElementsByTagName('text'); $t.Item(0).AppendChild($x.CreateTextNode($env:T_TITLE)) > $null;"
        "$t.Item(1).AppendChild($x.CreateTextNode($env:T_TEXT)) > $null;"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:T_APP).Show([Windows.UI.Notifications.ToastNotification]::new($x))"
    )
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         env={**os.environ, "T_TITLE": title, "T_TEXT": text, "T_APP": app_id})
    except OSError:
        pass


def link_from_args(args):
    for a in args:
        if a.lower().startswith("sevenammly:"):
            q = urllib.parse.urlparse(a).query
            return (urllib.parse.parse_qs(q).get("url") or [""])[0]
        if a.lower().startswith(("http://", "https://")):
            return a
    return ""


def hand_to_running(url):
    """If 7ammly is already open, give it the link (or just bring it forward) and return True."""
    try:
        with open(INSTANCE, encoding="utf-8") as f:
            inst = json.load(f)
        if os.name == "nt":       # let the open window come to the front (Windows only allows that to the app the user just started)
            ctypes.windll.user32.AllowSetForegroundWindow(int(inst.get("pid") or -1))
        req = urllib.request.Request(f"http://127.0.0.1:{inst['port']}/api/handoff", data=json.dumps({"url": url}).encode(),
                                     headers={"Content-Type": "application/json", "X-Key": inst["token"]}, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def start_log():
    """Only the window that stays open writes the log (a second launch used to wipe it).
    The last run's log is kept as 7ammly.prev.log, so feedback can include what went wrong before a crash."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    import faulthandler
    import traceback
    cur, prev = os.path.join(P.DATA, "7ammly.log"), os.path.join(P.DATA, "7ammly.prev.log")
    try:
        if os.path.exists(cur):
            os.replace(cur, prev)
    except OSError:
        pass
    log = open(cur, "w", encoding="utf-8", buffering=1)  # noqa: SIM115
    sys.stdout = sys.stdout or log
    sys.stderr = sys.stderr or log
    print(f"  [start] {time.strftime('%Y-%m-%d %H:%M:%S')}")
    faulthandler.enable(log)          # a hard crash still leaves its traceback in the log

    def hook(kind, tb):
        print(f"  [crash] {kind}")
        print("".join(tb), end="")
    sys.excepthook = lambda t, v, b: hook("unhandled error", traceback.format_exception(t, v, b))
    threading.excepthook = lambda a: hook(f"in thread {a.thread.name if a.thread else '?'}",
                                          traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback))


def register_link():
    """Make sevenammly:// links (the browser button) open this copy, also when it was not installed (portable / dist)."""
    if os.name != "nt" or not P.FROZEN:
        return
    try:
        import winreg
        exe = os.path.abspath(sys.executable)
        cmd = f'"{exe}" "%1"'
        base = r"Software\Classes\sevenammly"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as k:
                if winreg.QueryValueEx(k, "")[0] == cmd:
                    return
        except OSError:
            pass
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:7ammly")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\DefaultIcon") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, exe + ",0")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
        print(f"  [link] sevenammly:// now opens {exe}")
    except Exception as e:  # noqa: BLE001
        print(f"  [link] could not register sevenammly://: {e}")


def main():
    os.makedirs(P.DATA, exist_ok=True)
    url = link_from_args(sys.argv[1:])
    if "--restarted" in sys.argv:
        time.sleep(1.0)            # let the old window close first
    else:
        # one 7ammly at a time: a second launch (double-click, a link) hands over to the open one and quits
        running = False
        if os.name == "nt":
            ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\7ammly.single")
            running = ctypes.windll.kernel32.GetLastError() == 183      # ERROR_ALREADY_EXISTS
        for _ in range(16 if running else 1):
            if hand_to_running(url):
                return
            if not running:
                break
            time.sleep(0.5)        # the open one may still be starting up
        if running:
            return

    start_log()
    register_link()
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(AUMID)
        except Exception:  # noqa: BLE001
            pass
    import webview
    import server

    port = server.start()
    with open(INSTANCE, "w", encoding="utf-8") as f:
        json.dump({"port": port, "token": server.TOKEN, "pid": os.getpid()}, f)

    start_url = f"http://127.0.0.1:{port}/?k={server.TOKEN}" + (f"&url={urllib.parse.quote(url, safe='')}" if url else "")
    window = webview.create_window("7ammly", start_url, width=1120, height=820, min_size=(420, 560),
                                   background_color="#ecdcbd", text_select=True)

    bg = {"hidden": False, "quitting": False}

    def show_link(link):
        bg["hidden"] = False
        try:
            if os.name == "nt":       # plain Win32: pywebview's restore/on_top from this thread can hang the window
                h = hwnd_of(window)
                if not u32.IsWindowVisible(h):
                    u32.ShowWindow(h, 5)          # SW_SHOW (it was hidden while downloading in the background)
                if u32.IsIconic(h):
                    u32.ShowWindow(h, 9)          # SW_RESTORE, only when minimized (keeps maximized windows maximized)
                u32.SetForegroundWindow(h)
            else:
                window.show()
            if link:
                window.evaluate_js(f"window.desktopLink && window.desktopLink({json.dumps(link)})")
        except Exception as e:  # noqa: BLE001
            print(f"  [window] {e}")

    def restart():
        bg["quitting"] = True
        args = [sys.executable] + ([] if P.FROZEN else [os.path.abspath(__file__)]) + ["--restarted"]
        subprocess.Popen(args, close_fds=True)
        window.destroy()

    def pick_folder():
        r = window.create_file_dialog(webview.FOLDER_DIALOG)
        return r[0] if r else None

    fs = {"main": False, "pop": False}
    pop = {"win": None}

    def fullscreen(on, which):
        w = window if which == "main" else pop["win"]
        if w is not None and on is not None and on != fs[which]:
            try:
                set_fullscreen(w, on)
            except Exception as e:  # noqa: BLE001  (fall back to pywebview's own)
                print(f"  [fullscreen] {e}")
                w.toggle_fullscreen()
            fs[which] = on
        return fs[which]

    # closing while something downloads: hide instead, finish in the background, then quit
    def closing():
        if os.name == "nt":
            save_place(window)
        if bg["quitting"] or not server.busy():
            return True
        bg["hidden"] = True
        try:
            if fs["main"]:
                fullscreen(False, "main")
            window.hide()
        except Exception:  # noqa: BLE001
            return True
        toast("7ammly is still downloading", "It keeps going in the background and closes by itself when it's done.")

        def wait():
            while server.busy():
                time.sleep(2)
            if bg["hidden"]:
                toast("Downloads finished", "They're in your Downloads tab and the 7ammly folder.")
                bg["quitting"] = True
                window.destroy()
        threading.Thread(target=wait, daemon=True).start()
        return False

    window.events.closing += closing
    if os.name == "nt":
        window.events.shown += lambda: load_place(window)

    def run_update(setup):
        bg["quitting"] = True
        subprocess.Popen([setup, "/SP-", "/SILENT", "/NOCANCEL", "/CLOSEAPPLICATIONS"], close_fds=True)
        window.destroy()

    def popout(path, title):
        url = f"http://127.0.0.1:{port}{path}&title={urllib.parse.quote(title)}&k={server.TOKEN}"
        w = pop["win"]
        if w is not None:
            try:
                w.load_url(url)
                w.set_title(title)
                w.restore()
                return
            except Exception:  # noqa: BLE001  (it was closed)
                pop["win"] = None
        w = webview.create_window(title, url, width=720, height=430, min_size=(320, 200), on_top=True,
                                  background_color="#000000")

        def closed():
            pop["win"] = None
            fs["pop"] = False
        w.events.closed += closed
        pop["win"] = w

    # ---- YouTube sign-in window (offered only after a bot check). Its YouTube cookies are kept by server.yt_save.
    yt = {"win": None}
    YT_URL = "https://accounts.google.com/ServiceLogin?service=youtube&continue=" + urllib.parse.quote("https://www.youtube.com/", safe="")

    def yt_tell(state):
        try:
            window.evaluate_js(f"window.ytDone && window.ytDone({json.dumps(state)})")
        except Exception:  # noqa: BLE001
            pass

    def yt_cookies(w):
        from email.utils import parsedate_to_datetime
        out = []
        for c in w.get_cookies() or []:
            for name, m in c.items():
                try:
                    exp = int(parsedate_to_datetime(m["expires"]).timestamp()) if m["expires"] else 0
                except Exception:  # noqa: BLE001  (session cookie)
                    exp = 0
                out.append({"name": name, "value": m.value, "domain": m["domain"], "path": m["path"] or "/",
                            "secure": bool(m["secure"]), "httponly": bool(m["httponly"]), "expires": max(exp, 0)})
        return out

    def ytlogin(note):
        w = yt["win"]
        if w is not None:
            try:
                h = hwnd_of(w)
                if u32.IsIconic(h):
                    u32.ShowWindow(h, 9)
                u32.SetForegroundWindow(h)
                return
            except Exception:  # noqa: BLE001
                yt["win"] = None
        w = webview.create_window("Sign in to YouTube", YT_URL, width=520, height=720, min_size=(400, 520))
        yt["win"], done = w, {"v": False}
        banner = ("(()=>{if(document.getElementById('sevenNote'))return;const d=document.createElement('div');d.id='sevenNote';"
                  f"d.textContent={json.dumps(note)};"
                  "d.style.cssText='position:fixed;left:0;right:0;bottom:0;z-index:2147483647;background:#22252b;color:#fff;"
                  "font:600 13px Segoe UI,system-ui,sans-serif;padding:10px 14px;text-align:center;pointer-events:none';"
                  "document.documentElement.appendChild(d);})()") if note else ""

        def loaded():
            if banner:
                try:
                    w.evaluate_js(banner)
                except Exception:  # noqa: BLE001
                    pass

        def closed():
            yt["win"] = None
            if not done["v"]:
                yt_tell("closed")

        def watch():
            while yt["win"] is w and not done["v"]:
                time.sleep(1.5)
                try:
                    host = urllib.parse.urlparse(w.get_current_url() or "").hostname or ""
                    if not host.endswith("youtube.com"):
                        continue
                    cs = yt_cookies(w)
                    if any(c["name"] in ("SAPISID", "__Secure-3PAPISID") for c in cs):
                        server.yt_save(cs)
                        done["v"] = True
                        yt_tell("ok")
                        w.destroy()
                except Exception as e:  # noqa: BLE001
                    print(f"  [youtube] sign-in window: {e}")
        w.events.loaded += loaded
        w.events.closed += closed
        threading.Thread(target=watch, daemon=True).start()

    def ytlogout():
        # end the sign-in window's Google session too, so the saved cookies stop working everywhere
        try:
            w = webview.create_window("7ammly", "https://accounts.google.com/Logout", hidden=True)
            time.sleep(12)
            w.destroy()
        except Exception as e:  # noqa: BLE001
            print(f"  [youtube] sign out: {e}")

    server.on_ytlogin, server.on_ytlogout = ytlogin, ytlogout
    server.on_fullscreen, server.on_popout = fullscreen, popout
    server.on_link, server.on_restart, server.on_pick_folder = show_link, restart, pick_folder
    server.on_update = run_update
    webview.start(private_mode=False, storage_path=os.path.join(P.DATA, "webview"), debug="--debug" in sys.argv)
    try:
        with open(INSTANCE, encoding="utf-8") as f:
            if json.load(f).get("pid") == os.getpid():
                os.remove(INSTANCE)
    except (OSError, ValueError):
        pass
    os._exit(0)   # stop the server threads too


if __name__ == "__main__":
    main()

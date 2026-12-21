# PyInstaller recipe for 7ammly.exe (one folder, no console window). Run through build.ps1.
from PyInstaller.utils.hooks import collect_all, collect_submodules, collect_data_files

datas, binaries, hidden = [], [], ["core", "server", "paths"]
for pkg in ("webview", "curl_cffi", "yt_dlp_ejs"):
    try:
        d, b, h = collect_all(pkg)
        datas += d; binaries += b; hidden += h
    except Exception:
        pass
hidden += collect_submodules("yt_dlp") + collect_submodules("gallery_dl") + collect_submodules("waitress")
for f in ("index.html", "logo.svg", "icon-192.png", "7ammly.ico", "ytdlp_bundled.txt"):
    datas.append((f, "."))
datas.append(("bin", "bin"))

a = Analysis(["main.py"], pathex=["."], binaries=binaries, datas=datas, hiddenimports=hidden,
             excludes=["tkinter", "matplotlib", "numpy", "PIL", "pywebpush", "py_vapid"], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="7ammly", icon="7ammly.ico", console=False,
          version="version.txt", upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="7ammly", upx=False)

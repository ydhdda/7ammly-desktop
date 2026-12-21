# 7ammly for Windows

A free video downloader for YouTube, TikTok, Instagram, X, Threads, SoundCloud and many more sites. It runs on your own PC, with no account and no ads. Personal use only: download only what you have the right to.

## Install

1. Download `7ammly-Setup-x.y.z.exe` from [Releases](../../releases/latest) and run it.
2. Windows may say **"Windows protected your PC"** because the app isn't signed (signing costs money). Click **More info**, then **Run anyway**.

Prefer no installer? Use the portable `.zip`: unzip it anywhere and run `7ammly.exe`.

7ammly checks this page for new versions and offers to update itself (Settings, **App updates**).

## Using it

- Paste a link, press **Ctrl+V** anywhere on the start screen, or **drag a link** from your browser onto the window.
- **Copy a link** anywhere, come back to 7ammly, and it offers to download it.
- On a page with videos that isn't a known site, 7ammly lists the videos it finds so you can pick.
- Trim, playlists, photos, MP3 or M4A audio, and subtitles burned into the video.
- Pick a **default quality** (Best, 1440p, 1080p, 720p, or the last one you used on each site).
- Downloads go to `Downloads\7ammly` (change it in Settings, the gear icon). The **Downloads** tab shows them with search and sort (**Ctrl+F**), and plays them right there, with a pop-out player and fullscreen (**F11**).
- English and Arabic, and a few colour schemes.
- If a site stops working, open Settings and press **Check for update** next to Downloader. That updates yt-dlp, the part that talks to the sites.

## YouTube's bot check

Sometimes YouTube asks to confirm you're not a bot. 7ammly then tries again with your YouTube login from Firefox, if you're signed in there. If that isn't possible, it offers **Sign in to YouTube**: a small sign-in window inside 7ammly. A spare Google account is safest, but your own works too. The login stays on your PC (in `%LOCALAPPDATA%\7ammly`), is only sent to YouTube, and only after a bot check. Sign out any time in Settings.

## Browser button

A bookmark that sends the video you're watching to 7ammly. Works in every browser.

1. In 7ammly, open Settings and press **Add to browser**. A page opens in your browser.
2. Drag **Send to 7ammly** onto your bookmarks bar (**Ctrl+Shift+B** shows it).
3. On any video, click it. The first time, tick **Always allow** and press **Open**.

## Feedback

Found a bug or have an idea? Open Settings and press **Send feedback**. It goes straight to the developer, no account needed, and can include the app's log (links and your user name are taken out, and you can see exactly what's sent). You can also [open an issue](../../issues/new).

## Privacy

Everything runs on your PC. 7ammly only talks to the sites you download from, to PyPI when you update yt-dlp, to this GitHub page to check for app updates, and to the developer's feedback form when you press Send feedback. No tracking.

## Building it yourself

`powershell -ExecutionPolicy Bypass -File build.ps1` makes `dist\7ammly\7ammly.exe`, a portable zip, and the installer (needs Inno Setup 6). It downloads its own Python 3.13, ffmpeg and Deno. Pushing a tag like `v1.0.1` builds and publishes a release through GitHub Actions.

`core.py` is the download engine and `index.html` the app's page; `server.py` adds the Windows parts (downloads folder, updates, sign-in, feedback) and `main.py` the window.

## Credits and licence

Made with [yt-dlp](https://github.com/yt-dlp/yt-dlp), [gallery-dl](https://github.com/mikf/gallery-dl), [ffmpeg](https://ffmpeg.org) ([gyan.dev](https://www.gyan.dev/ffmpeg/builds/) build), [Deno](https://deno.com), Flask and pywebview.

7ammly is free software under the [GNU GPL v3](LICENSE).

# Builds 7ammly for Windows: dist\7ammly\7ammly.exe, dist\7ammly-Setup-<ver>.exe and dist\7ammly-portable-<ver>.zip
# Run from this folder:  powershell -ExecutionPolicy Bypass -File build.ps1
# Needs internet. Uses its own Python 3.13 (through uv), so the PC's Python is untouched.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-Location $PSScriptRoot
$ver = if ($env:APP_VERSION) { $env:APP_VERSION } else { "1.0.2" }
$cache = Join-Path $PSScriptRoot ".build"
New-Item -ItemType Directory -Force $cache | Out-Null

# 1. the page (index.html) and the download engine (core.py) are committed here
foreach ($f in "index.html", "core.py") { if (-not (Test-Path $f)) { throw "$f is missing" } }

# 2. uv + Python 3.13 + libraries
$uv = Join-Path $cache "uv.exe"
if (-not (Test-Path $uv)) {
  Write-Host "Getting uv..."
  Invoke-WebRequest "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip" -OutFile "$cache\uv.zip"
  Expand-Archive "$cache\uv.zip" -DestinationPath $cache -Force
}
$env:UV_PYTHON_INSTALL_DIR = Join-Path $cache "python"
if (-not (Test-Path "$cache\venv\Scripts\python.exe")) { & $uv venv --python 3.13 "$cache\venv" }
$py = "$cache\venv\Scripts\python.exe"
Write-Host "Installing libraries..."
& $uv pip install --python $py -U -r requirements.txt
if ($LASTEXITCODE) { throw "pip failed" }

# 3. ffmpeg + ffprobe (gyan.dev essentials build: includes NVIDIA encoding) and Deno (YouTube needs a JS runtime)
New-Item -ItemType Directory -Force "bin" | Out-Null
if (-not (Test-Path "bin\ffmpeg.exe")) {
  Write-Host "Getting ffmpeg..."
  Invoke-WebRequest "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip" -OutFile "$cache\ffmpeg.zip"
  Expand-Archive "$cache\ffmpeg.zip" -DestinationPath "$cache\ffmpeg" -Force
  Get-ChildItem "$cache\ffmpeg" -Recurse -Include ffmpeg.exe, ffprobe.exe | Copy-Item -Destination "bin" -Force
}
if (-not (Test-Path "bin\deno.exe")) {
  Write-Host "Getting Deno..."
  Invoke-WebRequest "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip" -OutFile "$cache\deno.zip"
  Expand-Archive "$cache\deno.zip" -DestinationPath "bin" -Force
}

# 4. the bundled yt-dlp version, the exe
& $py -c "import yt_dlp.version as v; print(v.__version__)" | Out-File -Encoding ascii -NoNewline "ytdlp_bundled.txt"
Write-Host "Packing the app..."
& $py -m PyInstaller --noconfirm --clean 7ammly.spec
if ($LASTEXITCODE) { throw "PyInstaller failed" }

Copy-Item "extension" "dist\7ammly\browser-extension" -Recurse -Force

# 5. portable zip + installer (Inno Setup 6, if installed)
Compress-Archive -Path "dist\7ammly\*" -DestinationPath "dist\7ammly-portable-$ver.zip" -Force
$iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($iscc) { & $iscc "/DAppVer=$ver" installer.iss } else { Write-Host "Inno Setup not found: skipped the installer (winget install JRSoftware.InnoSetup)" }
Write-Host "Done. See the dist folder."

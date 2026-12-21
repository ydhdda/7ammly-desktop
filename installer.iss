; Inno Setup script: 7ammly-Setup.exe. Installs for the current user only (no admin prompt).
#ifndef AppVer
#define AppVer "1.0.0"
#endif
[Setup]
AppId=7ammly-desktop
AppName=7ammly
AppVersion={#AppVer}
AppPublisher=7ammly
DefaultDirName={localappdata}\Programs\7ammly
DefaultGroupName=7ammly
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=7ammly-Setup-{#AppVer}
SetupIconFile=7ammly.ico
UninstallDisplayIcon={app}\7ammly.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "dist\7ammly\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "extension\*"; DestDir: "{app}\browser-extension"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\7ammly"; Filename: "{app}\7ammly.exe"; AppUserModelID: "7ammly.Desktop"
Name: "{autodesktop}\7ammly"; Filename: "{app}\7ammly.exe"; Tasks: desktopicon

[Registry]
; sevenammly:// links (the browser button) open 7ammly
Root: HKCU; Subkey: "Software\Classes\sevenammly"; ValueType: string; ValueName: ""; ValueData: "URL:7ammly"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\sevenammly"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\sevenammly\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\7ammly.exe,0"
Root: HKCU; Subkey: "Software\Classes\sevenammly\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\7ammly.exe"" ""%1"""

[Run]
Filename: "{app}\7ammly.exe"; Description: "Open 7ammly"; Flags: nowait postinstall skipifsilent
; an update (run silently by the app itself) opens 7ammly again when it's done
Filename: "{app}\7ammly.exe"; Flags: nowait; Check: WizardSilent

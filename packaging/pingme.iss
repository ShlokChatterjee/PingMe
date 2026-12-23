; Inno Setup script: PingMe-Setup-<version>.exe from the PyInstaller folder dist\PingMe.
;
;   iscc /DAppVersion=0.2.0 packaging\pingme.iss
;
; A per-user install (no admin prompt) into %LOCALAPPDATA%\Programs\PingMe. PingMe's
; own data stays in %LOCALAPPDATA%\PingMe and is kept on uninstall; the student can
; delete it from Settings first. PingMe registers start at login itself on first run.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
; Never change AppId: Windows uses it to recognise an upgrade of the same app.
AppId={{5B0C8F43-7E2A-4C55-9C51-2F6C8D1A7E90}
AppName=PingMe
AppVersion={#AppVersion}
AppVerName=PingMe {#AppVersion}
AppPublisher=PingMe
AppPublisherURL=https://github.com/ShlokChatterjee/PingMe
AppSupportURL=https://github.com/ShlokChatterjee/PingMe/issues
AppUpdatesURL=https://github.com/ShlokChatterjee/PingMe/releases
DefaultDirName={autopf}\PingMe
DefaultGroupName=PingMe
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist\installer
OutputBaseFilename=PingMe-Setup-{#AppVersion}
SetupIconFile=..\build\pingme\pingme.ico
UninstallDisplayIcon={app}\PingMe.exe
UninstallDisplayName=PingMe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; Close a running PingMe before files are replaced (Restart Manager).
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\PingMe\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; An upgrade replaces the whole bundle, so files a new version no longer ships do not linger.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{autoprograms}\PingMe"; Filename: "{app}\PingMe.exe"
Name: "{autodesktop}\PingMe"; Filename: "{app}\PingMe.exe"; Tasks: desktopicon

[Registry]
; PingMe writes this start-at-login value itself; the uninstaller removes it.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "PingMe"; Flags: uninsdeletevalue dontcreatekey

[Run]
Filename: "{app}\PingMe.exe"; Description: "{cm:LaunchProgram,PingMe}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; Quit a running PingMe (it lives in the tray) so its files can be removed.
Filename: "{sys}\taskkill.exe"; Parameters: "/im PingMe.exe /f"; Flags: runhidden; RunOnceId: "StopPingMe"

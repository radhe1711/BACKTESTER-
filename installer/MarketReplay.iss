; Inno Setup script for Market Replay.  Compiled by .github/workflows/release.yml.
;   iscc /DAppVersion=0.3.0 installer\MarketReplay.iss
;
; It installs the folder the workflow put together: the program and a Python of
; its own for the strategies, so the machine needs neither.  AppId is a fixed GUID: keep it, because it is how Windows knows an
; install is an upgrade of the same program and not a second copy.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName    "Market Replay"
#define AppExe     "MarketReplay.exe"

[Setup]
AppId={{FC771DF6-9D9B-502B-982F-630DC3A5FA2C}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=radhe1711
AppSupportURL=https://github.com/radhe1711/BACKTESTER-
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputDir=..\installer_out
OutputBaseFilename=MarketReplay-Setup-{#AppVersion}
SetupIconFile=..\marketreplay.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName} {#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Let the user install without an admin password if they want to.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"

; 0.7.0 and before were Python programs with a different folder inside.
[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\Lib"

[Files]
Source: "..\dist\MarketReplay\*"; DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}";        Filename: "{app}\{#AppExe}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}";  Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "Start {#AppName} now"; \
    Flags: nowait postinstall skipifsilent

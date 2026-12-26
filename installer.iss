
#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

[Setup]
AppId={{8F9D7A21-6B42-4A91-9C52-1D4B7E3A6F10}
AppName=KOPOL RENT
AppVersion={#MyAppVersion}
AppPublisher=KOPOL RENT

DefaultDirName={autopf}\KOPOL RENT
DefaultGroupName=KOPOL RENT

OutputDir=installer-output
OutputBaseFilename=KOPOL-RENT-Setup

ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64

MinVersion=6.1sp1

PrivilegesRequired=admin

Compression=lzma2
SolidCompression=yes
WizardStyle=classic

Uninstallable=yes
UninstallDisplayIcon={app}\KOPOL-RENT.exe

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Files]
Source: "dist\KOPOL-RENT\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\KOPOL RENT"; Filename: "{app}\KOPOL-RENT.exe"
Name: "{autodesktop}\KOPOL RENT"; Filename: "{app}\KOPOL-RENT.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\KOPOL-RENT.exe"; Description: "Launch KOPOL RENT"; Flags: nowait postinstall skipifsilent

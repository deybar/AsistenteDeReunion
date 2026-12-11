#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif

[Setup]
AppId={{8D5357F0-A101-4E21-9A01-100000000004}
AppName=Asistente de Reunión Local (Suite IA)
AppVersion={#AppVersion}
AppPublisher=Suite IA Local (@deybar)
AppPublisherURL=https://deybar.github.io/Suite-IA-Local/
DefaultDirName={localappdata}\SuiteIALocal\apps\AsistenteDeReunion
DefaultGroupName=Suite IA Local
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename=AsistenteDeReunion-Setup-{#AppVersion}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Crear acceso directo en el Escritorio"; GroupDescription: "Accesos directos:"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Asistente de Reunión"; Filename: "{app}\AsistenteDeReunion.exe"
Name: "{group}\Desinstalar Asistente de Reunión"; Filename: "{uninstallexe}"
Name: "{userdesktop}\Asistente de Reunión"; Filename: "{app}\AsistenteDeReunion.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\AsistenteDeReunion.exe"; Description: "Ejecutar Asistente de Reunión"; Flags: nowait postinstall skipifsilent

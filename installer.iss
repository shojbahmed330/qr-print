; FormPilot AI / QR Print installer (Inno Setup 6)
; Build exe first (build_windows.bat), then compile this file.
; Version single source = VERSION in desktop_app.py.
; build_windows.bat passes it: ISCC /DMyAppVersion=x.y.z installer.iss
; The default below is only a fallback — keep it in sync.
#ifndef MyAppVersion
  #define MyAppVersion "1.2.0"
#endif
#define MyAppName "FormPilot AI"
[Setup]
; Pkg2/Pkg4: stable AppId -> installing a newer Setup over an old
; one is an in-place UPGRADE (same folder, shortcuts kept).
; Shop data lives in %APPDATA%\PhotoPrintQR, untouched by upgrade.
AppId={{42B831D4-ACF1-4F3D-9919-E1E16871268B}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}
DefaultDirName={autopf}\FormPilotAI
DefaultGroupName={#MyAppName}
OutputBaseFilename=FormPilotAI-Setup-{#MyAppVersion}
Compression=lzma
SolidCompression=yes
PrivilegesRequired=lowest
SetupIconFile=assets\logo.ico
; Never downgrade silently over a newer install.
[Files]
Source: "dist\PhotoPrintQR\*"; DestDir: "{app}"; Flags: recursesubdirs
; Pkg2: SumatraPDF is REQUIRED for exact-size printing. It must
; already be in dist\PhotoPrintQR (build_windows.bat copies it and
; fails the build without it). A missing Sumatra must
; fail this compile loudly, not install a
; silently broken print path.
Source: "dist\PhotoPrintQR\SumatraPDF.exe"; DestDir: "{app}"
[Icons]
Name: "{autodesktop}\FormPilot AI"; Filename: "{app}\PhotoPrintQR.exe"; IconFilename: "{app}\PhotoPrintQR.exe"
Name: "{group}\FormPilot AI"; Filename: "{app}\PhotoPrintQR.exe"; IconFilename: "{app}\PhotoPrintQR.exe"
[Run]
Filename: "{app}\PhotoPrintQR.exe"; Description: "FormPilot AI চালু করুন"; Flags: nowait postinstall skipifsilent

[Code]
{ Pkg2 prerequisite checks: WebView2 + VC++ on the SHOP pc.
  Without them the window never opens / DLL errors appear, so
  stop the install with a clear message instead. }
function WebView2Installed: Boolean;
var
  V: String;
begin
  Result :=
    (RegQueryStringValue(HKLM,
       'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\' +
       '{F3017226-FE2C-4295-8BDF-00C3A9A7E4C5}', 'pv', V)
     and (V <> '') and (V <> '0.0.0.0'))
    or (RegQueryStringValue(HKLM,
       'SOFTWARE\Microsoft\EdgeUpdate\Clients\' +
       '{F3017226-FE2C-4295-8BDF-00C3A9A7E4C5}', 'pv', V)
     and (V <> '') and (V <> '0.0.0.0'))
    or (RegQueryStringValue(HKCU,
       'SOFTWARE\Microsoft\EdgeUpdate\Clients\' +
       '{F3017226-FE2C-4295-8BDF-00C3A9A7E4C5}', 'pv', V)
     and (V <> '') and (V <> '0.0.0.0'));
end;

function VCRuntimeInstalled: Boolean;
var
  Installed: Cardinal;
begin
  Result :=
    (RegQueryDWordValue(HKLM,
       'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64',
       'Installed', Installed) and (Installed = 1))
    or FileExists(ExpandConstant('{sys}\vcruntime140.dll'));
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  if not WebView2Installed then
  begin
    MsgBox('WebView2 Runtime এই computer-এ নেই — app-এর window ' +
      'খুলবে না। Microsoft-এর site থেকে "WebView2 Runtime" ' +
      'বসিয়ে আবার Setup চালান।', mbError, MB_OK);
    Result := False;
    Exit;
  end;
  if not VCRuntimeInstalled then
  begin
    MsgBox('Visual C++ Runtime এই computer-এ নেই — app চালু ' +
      'নাও হতে পারে। Microsoft-এর "Visual C++ ' +
      'Redistributable (x64)" বসিয়ে আবার Setup চালান।',
      mbError, MB_OK);
    Result := False;
    Exit;
  end;
end;

{ Pkg2: uninstall must ASK about shop data (PIN/key/token in
  %APPDATA%\PhotoPrintQR). Default No = keep, so reinstalling
  or upgrading never loses the shop setup. }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{userappdata}\PhotoPrintQR');
    if DirExists(DataDir) then
      if MsgBox('দোকানের data (PIN, AI key, cloud token, দাম) ' +
          'মুছে ফেলবেন?' + #13#10 +
          'No চাপলে data থেকে যাবে — আবার install করলে আগের ' +
          'setting-ই পাবেন।' + #13#10 + DataDir,
          mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;

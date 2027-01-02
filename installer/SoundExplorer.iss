#ifndef SourceExe
  #define SourceExe "..\staging\SoundExplorer.exe"
#endif
#ifndef OutputDir
  #define OutputDir "..\release"
#endif
#ifndef AppVersion
  #define AppVersion "3.6.22"
#endif
#ifndef AppVersionNumber
  #define AppVersionNumber "3.6.22.65535"
#endif
#define AppUserModelID "SoundExplorer"

[Setup]
AppId={{E19335C1-3565-4A8F-AC0C-8A0D5AE7C1E0}
AppName=SoundExplorer
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersionNumber}
VersionInfoTextVersion={#AppVersion}
VersionInfoProductVersion={#AppVersionNumber}
VersionInfoProductTextVersion={#AppVersion}
AppPublisher=SoundExplorer
DefaultDirName={localappdata}\Programs\SoundExplorer
DefaultGroupName=SoundExplorer
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=SoundExplorer-{#AppVersion}-Setup
SetupIconFile=..\icon.ico
UninstallDisplayIcon={app}\SoundExplorer.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupMutex=SoundExplorer.Setup
CloseApplications=yes
CloseApplicationsFilterExcludes=SoundExplorer.MCP.exe
RestartApplications=no
DisableProgramGroupPage=yes

[Files]
; Keep MCP first so ExtractTemporaryFile doesn't decompress the GUI on upgrades.
Source: "{#ExtractFileDir(SourceExe)}\SoundExplorer.MCP.exe"; DestDir: "{app}"; Flags: onlyifdoesntexist
Source: "{#ExtractFileDir(SourceExe)}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs
Source: "{#SourceExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#ExtractFileDir(SourceExe)}\SoundExplorer_Bridge.lua"; DestDir: "{app}\integrations\reaper"; Flags: ignoreversion
Source: "{#ExtractFileDir(SourceExe)}\licenses\LICENSE"; DestDir: "{app}\licenses"; Flags: ignoreversion
Source: "{#ExtractFileDir(SourceExe)}\licenses\THIRD_PARTY_NOTICES.md"; DestDir: "{app}\licenses"; Flags: ignoreversion
Source: "{#ExtractFileDir(SourceExe)}\licenses\THIRD_PARTY_LICENSES.txt"; DestDir: "{app}\licenses"; Flags: ignoreversion
Source: "{#ExtractFileDir(SourceExe)}\licenses\SOURCE.txt"; DestDir: "{app}\licenses"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\SoundExplorer"; Filename: "{app}\SoundExplorer.exe"; IconFilename: "{app}\SoundExplorer.exe"; AppUserModelID: "{#AppUserModelID}"
Name: "{autodesktop}\SoundExplorer"; Filename: "{app}\SoundExplorer.exe"; IconFilename: "{app}\SoundExplorer.exe"; AppUserModelID: "{#AppUserModelID}"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Run]
Filename: "{app}\SoundExplorer.exe"; Description: "Launch SoundExplorer"; Flags: nowait postinstall skipifsilent

; Runtime data lives outside {app}, so uninstall preserves user libraries and exports.

[Code]
const
  McpName = 'SoundExplorer.MCP.exe';
  McpHash = '{#GetSHA256OfFile(ExtractFileDir(SourceExe) + "\SoundExplorer.MCP.exe")}';
  ERROR_SHARING_VIOLATION = 32;
  MOVEFILE_REPLACE_EXISTING = 1;

var
  McpBackup, PreviousHash: String;

function ReplaceFile(Destination, Replacement, Backup: String;
  Flags: Cardinal; Exclude, Reserved: THandle): BOOL;
  external 'ReplaceFileW@kernel32.dll stdcall setuponly';

function MoveFileEx(Source, Destination: String; Flags: Cardinal): BOOL;
  external 'MoveFileExW@kernel32.dll stdcall setuponly';

function McpPath: String;
begin
  Result := ExpandConstant('{app}\') + McpName;
end;

function BackupPrefix(const Digest: String): String;
begin
  Result := McpName + '.previous-' + Lowercase(Copy(Digest, 1, 16)) + '.';
end;

function SwapMcp(const Source, NewHash, OldHash: String): String;
var
  Suffix, Staged, Backup: String;
  Attempt, ErrorCode: Integer;
begin
  // Keep all three names on the installation volume. Windows can move a
  // running image aside while new clients continue to use the original path.
  Suffix := ExtractFileName(ExpandConstant('{tmp}'));
  Staged := McpPath + '.' + Suffix;
  Backup := ExpandConstant('{app}\') + BackupPrefix(OldHash) + Suffix;
  if not CopyFile(Source, Staged, True) then
    RaiseException('Could not stage ' + McpName + '. ' + SysErrorMessage(DLLGetLastError));
  try
    if FileExists(Backup) or (CompareText(GetSHA256OfFile(Staged), NewHash) <> 0) then
      RaiseException('Could not verify the staged ' + McpName + '.');
    // A newly starting server may still have its archive open for reading.
    for Attempt := 1 to 5 do begin
      if ReplaceFile(McpPath, Staged, Backup, 0, 0, 0) then begin
        Result := Backup;
        Exit;
      end;
      ErrorCode := DLLGetLastError;
      if (ErrorCode <> ERROR_SHARING_VIOLATION) or FileExists(Backup) then Break;
      if Attempt < 5 then Sleep(250);
    end;
    // ERROR_UNABLE_TO_MOVE_REPLACEMENT_2 can leave only the backup.
    if not FileExists(McpPath) and FileExists(Backup) then
      if not RenameFile(Backup, McpPath) then
        RaiseException('Could not restore ' + McpName + ' from ' + Backup);
    RaiseException('Could not update ' + McpName + '. ' + SysErrorMessage(ErrorCode));
  finally
    if FileExists(Staged) then DeleteFile(Staged);
  end;
end;

procedure UpdateMcp;
begin
  // A fresh install uses the normal file entry and its uninstall record.
  if not FileExists(McpPath) then Exit;
  PreviousHash := GetSHA256OfFile(McpPath);
  if CompareText(PreviousHash, McpHash) = 0 then Exit;

  ExtractTemporaryFile(McpName);
  McpBackup := SwapMcp(ExpandConstant('{tmp}\') + McpName, McpHash, PreviousHash);
  Log('Updated ' + McpName + ' in place.');
end;

procedure CleanMcpBackups;
var
  Entry: TFindRec;
  Path, Prefix: String;
begin
  // A running copy stays mapped until its client exits. Retry on the next
  // successful installation or uninstall, only for our retired images.
  if FindFirst(McpPath + '.previous-*.is-*.tmp', Entry) then begin
    try
      repeat
        Path := ExpandConstant('{app}\') + Entry.Name;
        try
          Prefix := BackupPrefix(GetSHA256OfFile(Path));
          if Pos(Prefix, Entry.Name) = 1 then
            if not DeleteFile(Path) then Log('Keeping busy MCP backup: ' + Entry.Name);
        except
          Log('Skipping inaccessible MCP backup: ' + Entry.Name);
        end;
      until not FindNext(Entry);
    finally
      FindClose(Entry);
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  // Abort here before any other payload changes if Windows denies the swap.
  if CurStep = ssInstall then begin
    try
      UpdateMcp;
    except
      Log(GetExceptionMessage);
      SuppressibleMsgBox(GetExceptionMessage + #13#10 +
        'Close any application locking SoundExplorer.MCP.exe and run Setup again.',
        mbError, MB_OK, IDOK);
      Abort;
    end;
  end;
  if CurStep = ssPostInstall then begin
    McpBackup := '';
    CleanMcpBackups;
  end;
end;

procedure DeinitializeSetup;
begin
  if McpBackup = '' then Exit;
  try
    if FileExists(McpPath) and (CompareText(GetSHA256OfFile(McpPath), McpHash) <> 0) then Exit;
    // Prefer a rename in case the install failed due to low disk space.
    // If a client already mapped the new image, swap a copy of the old one.
    if not MoveFileEx(McpBackup, McpPath, MOVEFILE_REPLACE_EXISTING) then
      SwapMcp(McpBackup, PreviousHash, McpHash);
    Log('Restored ' + McpName + ' after interrupted installation.');
    CleanMcpBackups;
  except
    Log('Could not restore MCP from ' + McpBackup + '. ' + GetExceptionMessage);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then CleanMcpBackups;
end;

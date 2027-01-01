; YB-Distill Inno Setup 6 Standard Installer Script (UTF-8 with BOM)
; Version is passed from app/corpus_factory/__init__.py via scripts/build_installer.ps1.
; Zero Unicode Emoji, zero hardcoded host drive paths.

#ifndef MyAppVersion
  #define MyAppVersion "1.1.3"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\_build_tmp\installer_stage"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef IconFile
  #define IconFile "..\app\assets\yb_distill.ico"
#endif
#ifndef LicenseFile
  #define LicenseFile "..\LICENSE"
#endif

#define MyAppName "YB-Distill"
#define MyAppPublisher "D² Lab"
#define MyAppURL "https://github.com/D2-Lab7/YB-Distill"
#define MyAppExeName "YB-Distill.exe"

[Setup]
AppId={{8D27B110-D207-4B7A-9E11-D2LAB7YBDIST}
AppName={#MyAppName}
AppVerName={#MyAppName} v{#MyAppVersion}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=
DefaultDirName={autopf}\YB-Distill
UsePreviousAppDir=yes
DisableDirPage=no
DisableProgramGroupPage=yes
DefaultGroupName=YB-Distill
AllowNoIcons=yes
LicenseFile={#LicenseFile}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
Compression=lzma2/fast
SolidCompression=no
LZMAUseSeparateProcess=yes
DiskSpanning=no
OutputDir={#OutputDir}
OutputBaseFilename=YB-Distill-v{#MyAppVersion}-win64-setup
WizardStyle=modern
ShowLanguageDialog=auto
UsePreviousLanguage=yes
ChangesEnvironment=no

[Languages]
Name: "chinesesimplified"; MessagesFile: "installer_zh_CN.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
english.CreateDesktopIcon=Create a &desktop shortcut
english.UninstallProgramShortcut=Uninstall YB-Distill
english.LaunchAfterInstall=Launch YB-Distill now
english.DirNotWritableMsg=The current user account does not have write permission for the selected folder:%1%n%nYB-Distill stores configuration and your knowledge base in user_data inside the installation directory. Please choose the default user folder or another writable data folder (for example <drive>/YB-Distill), rather than a protected Program Files directory.
english.AppRunningInstallMsg=YB-Distill in the target directory is currently running (or minimized in the system tray).%n%nPlease close the YB-Distill window or right-click its system tray icon and choose Quit, wait until it exits completely, then click Retry.
english.AppRunningUninstallMsg=YB-Distill in the target directory is currently running (or minimized in the system tray).%n%nPlease close the YB-Distill window or right-click its system tray icon and choose Quit, wait until it exits completely, then click Retry.
english.KeepUserDataQuestion=Keep your local knowledge base and settings (the user_data folder)?%n%nChoose Yes (recommended): Remove only the application and shortcuts while keeping settings, capture history, and notes for future reinstalls.%nChoose No: Permanently delete the user_data folder under the installation directory (custom external library folders outside this directory will not be touched).

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
Type: filesandordirs; Name: "{app}\app"

[Dirs]
Name: "{app}\user_data"; Flags: uninsneveruninstall

[Files]
Source: "{#SourceDir}\YB-Distill.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\THIRD_PARTY_NOTICES.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\ai.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\README_EN.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\首次使用必读（1分钟上手）.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\docs\*"; DestDir: "{app}\docs"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#SourceDir}\app\*"; DestDir: "{app}\app"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\YB-Distill\YB-Distill"; Filename: "{app}\{#MyAppExeName}"; Check: ShouldCreateStartMenuIcons
Name: "{autoprograms}\YB-Distill\{cm:UninstallProgramShortcut}"; Filename: "{uninstallexe}"; Check: ShouldCreateStartMenuIcons
Name: "{autodesktop}\YB-Distill"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchAfterInstall}"; Flags: nowait postinstall skipifsilent

[Code]
const
  YB_GENERIC_READ = $80000000;
  YB_GENERIC_WRITE = $40000000;
  YB_FILE_SHARE_READ = $00000001;
  YB_FILE_SHARE_WRITE = $00000002;
  YB_OPEN_EXISTING = 3;
  YB_FILE_ATTR_READONLY = $00000001;
  YB_FILE_ATTR_DIRECTORY = $00000010;
  YB_FILE_ATTR_NORMAL = $00000080;
  YB_FILE_ATTR_REPARSE_POINT = $00000400;
  YB_INVALID_FILE_ATTRIBUTES = $FFFFFFFF;
  YB_INVALID_HANDLE_VALUE = $FFFFFFFF;
  YB_ERROR_SHARING_VIOLATION = 32;
  YB_ERROR_LOCK_VIOLATION = 33;
  WAIT_HANDLE_MAX_MS = 5000;
  WAIT_HANDLE_STEP_MS = 250;

function WinCreateFileW(
  lpFileName: string;
  dwDesiredAccess: Cardinal;
  dwShareMode: Cardinal;
  lpSecurityAttributes: Cardinal;
  dwCreationDisposition: Cardinal;
  dwFlagsAndAttributes: Cardinal;
  hTemplateFile: Cardinal
): THandle;
external 'CreateFileW@kernel32.dll stdcall';

function WinCloseHandle(hObject: THandle): Boolean;
external 'CloseHandle@kernel32.dll stdcall';

function WinLockFile(
  hFile: THandle;
  dwFileOffsetLow: Cardinal;
  dwFileOffsetHigh: Cardinal;
  nNumberOfBytesToLockLow: Cardinal;
  nNumberOfBytesToLockHigh: Cardinal
): Boolean;
external 'LockFile@kernel32.dll stdcall';

function WinUnlockFile(
  hFile: THandle;
  dwFileOffsetLow: Cardinal;
  dwFileOffsetHigh: Cardinal;
  nNumberOfBytesToUnlockLow: Cardinal;
  nNumberOfBytesToUnlockHigh: Cardinal
): Boolean;
external 'UnlockFile@kernel32.dll stdcall';

function WinGetFileAttributesW(lpFileName: string): Cardinal;
external 'GetFileAttributesW@kernel32.dll stdcall';

function WinSetFileAttributesW(lpFileName: string; dwFileAttributes: Cardinal): Boolean;
external 'SetFileAttributesW@kernel32.dll stdcall';

function WinRemoveDirectoryW(lpPathName: string): Boolean;
external 'RemoveDirectoryW@kernel32.dll stdcall';

function WinDeleteFileW(lpFileName: string): Boolean;
external 'DeleteFileW@kernel32.dll stdcall';

function WinGetCurrentProcessId(): Cardinal;
external 'GetCurrentProcessId@kernel32.dll stdcall';

var
  ShouldWipeUserData: Boolean;

function IsPathWritable(TargetDir: string): Boolean;
var
  ProbeDir, ParentDir, ProbeFile: string;
begin
  Result := False;
  ProbeDir := RemoveBackslashUnlessRoot(Trim(TargetDir));
  if ProbeDir = '' then
    Exit;

  while (ProbeDir <> '') and (not DirExists(ProbeDir)) do
  begin
    ParentDir := ExtractFileDir(ProbeDir);
    if (ParentDir = '') or (CompareText(ParentDir, ProbeDir) = 0) then
      Break;
    ProbeDir := ParentDir;
  end;

  if not DirExists(ProbeDir) then
    Exit;

  ProbeFile := AddBackslash(ProbeDir) + '.yb_write_probe_' + IntToStr(WinGetCurrentProcessId()) + '.tmp';
  if SaveStringToFile(ProbeFile, 'ok', False) then
  begin
    Result := True;
    DeleteFile(ProbeFile);
  end;
end;

function IsLockFileHeld(FilePath: string): Boolean;
var
  H: THandle;
  LastErr: Cardinal;
begin
  Result := False;
  if not FileExists(FilePath) then
    Exit;

  H := WinCreateFileW(
    FilePath,
    YB_GENERIC_READ or YB_GENERIC_WRITE,
    YB_FILE_SHARE_READ or YB_FILE_SHARE_WRITE,
    0,
    YB_OPEN_EXISTING,
    YB_FILE_ATTR_NORMAL,
    0
  );
  if H = YB_INVALID_HANDLE_VALUE then
  begin
    LastErr := DLLGetLastError;
    if (LastErr = YB_ERROR_SHARING_VIOLATION) or (LastErr = YB_ERROR_LOCK_VIOLATION) then
      Result := True;
    Exit;
  end;

  if not WinLockFile(H, 0, 0, 1, 0) then
  begin
    Result := True;
  end
  else
  begin
    WinUnlockFile(H, 0, 0, 1, 0);
  end;
  WinCloseHandle(H);
end;

function IsBinaryInUse(FilePath: string): Boolean;
var
  H: THandle;
  LastErr: Cardinal;
begin
  Result := False;
  if not FileExists(FilePath) then
    Exit;

  H := WinCreateFileW(
    FilePath,
    YB_GENERIC_WRITE,
    YB_FILE_SHARE_READ,
    0,
    YB_OPEN_EXISTING,
    YB_FILE_ATTR_NORMAL,
    0
  );
  if H = YB_INVALID_HANDLE_VALUE then
  begin
    LastErr := DLLGetLastError;
    if LastErr = YB_ERROR_SHARING_VIOLATION then
      Result := True;
    Exit;
  end;
  WinCloseHandle(H);
end;

function IsPrimaryAppRunning(AppDir: string): Boolean;
var
  Base: string;
begin
  Result := False;
  Base := RemoveBackslashUnlessRoot(AppDir);
  if not DirExists(Base) then
    Exit;

  if IsLockFileHeld(Base + '\user_data\tmp\.data_dir.lock') then
  begin
    Log('Active lock detected: user_data\tmp\.data_dir.lock');
    Result := True;
    Exit;
  end;
  if IsLockFileHeld(Base + '\user_data\.data_dir.lock') then
  begin
    Log('Active lock detected: user_data\.data_dir.lock');
    Result := True;
    Exit;
  end;
  if IsLockFileHeld(Base + '\user_data\.local_profile\webview2\.webview2_profile.lock') then
  begin
    Log('Active lock detected: .webview2_profile.lock');
    Result := True;
    Exit;
  end;
  if IsLockFileHeld(Base + '\user_data\.local_profile\webview2\EBWebView\lockfile') then
  begin
    Log('Active lock detected: EBWebView\lockfile');
    Result := True;
    Exit;
  end;
  if IsLockFileHeld(Base + '\user_data\.local_profile\youtube_browser\lockfile') then
  begin
    Log('Active lock detected: youtube_browser\lockfile');
    Result := True;
    Exit;
  end;

  if IsBinaryInUse(Base + '\YB-Distill.exe') then
  begin
    Log('Binary in use: YB-Distill.exe');
    Result := True;
    Exit;
  end;
  if IsBinaryInUse(Base + '\app\python\pythonw.exe') then
  begin
    Log('Binary in use: pythonw.exe');
    Result := True;
    Exit;
  end;
  if IsBinaryInUse(Base + '\app\python\python.exe') then
  begin
    Log('Binary in use: python.exe');
    Result := True;
    Exit;
  end;
  if IsBinaryInUse(Base + '\app\python\python312.dll') then
  begin
    Log('Binary in use: python312.dll');
    Result := True;
    Exit;
  end;
end;

function HasLockedFileInDir(DirPath: string; Pattern: string; DepthLeft: Integer): Boolean;
var
  FindRec: TFindRec;
  FullPath: string;
  Attrs: Cardinal;
begin
  Result := False;
  if (DepthLeft < 0) or (not DirExists(DirPath)) then
    Exit;

  Attrs := WinGetFileAttributesW(DirPath);
  if (Attrs <> YB_INVALID_FILE_ATTRIBUTES) and ((Attrs and YB_FILE_ATTR_REPARSE_POINT) <> 0) then
    Exit;

  if FindFirst(AddBackslash(DirPath) + Pattern, FindRec) then
  begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
        begin
          FullPath := AddBackslash(DirPath) + FindRec.Name;
          if (FindRec.Attributes and YB_FILE_ATTR_DIRECTORY) = 0 then
          begin
            if IsBinaryInUse(FullPath) then
            begin
              Log('Handle still held: ' + FullPath);
              Result := True;
              Exit;
            end;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;

  if DepthLeft > 0 then
  begin
    if FindFirst(AddBackslash(DirPath) + '*', FindRec) then
    begin
      try
        repeat
          if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
          begin
            if ((FindRec.Attributes and YB_FILE_ATTR_DIRECTORY) <> 0) and
               ((FindRec.Attributes and YB_FILE_ATTR_REPARSE_POINT) = 0) then
            begin
              if HasLockedFileInDir(AddBackslash(DirPath) + FindRec.Name, Pattern, DepthLeft - 1) then
              begin
                Result := True;
                Exit;
              end;
            end;
          end;
        until not FindNext(FindRec);
      finally
        FindClose(FindRec);
      end;
    end;
  end;
end;

function HasTrailingHandles(AppDir: string): Boolean;
var
  Base: string;
begin
  Result := False;
  Base := RemoveBackslashUnlessRoot(AppDir);
  if not DirExists(Base) then
    Exit;

  if IsBinaryInUse(Base + '\app\python\Lib\site-packages\webview\lib\runtimes\win-x64\native\WebView2Loader.dll') or
     IsBinaryInUse(Base + '\app\python\Lib\site-packages\pythonnet\runtime\Python.Runtime.dll') or
     IsBinaryInUse(Base + '\app\python\Lib\site-packages\clr_loader\ffi\dlls\amd64\ClrLoader.dll') then
  begin
    Result := True;
    Exit;
  end;

  if HasLockedFileInDir(Base + '\app\python', '*.dll', 0) then
  begin
    Result := True;
    Exit;
  end;
  if HasLockedFileInDir(Base + '\app\bin', '*.exe', 0) then
  begin
    Result := True;
    Exit;
  end;
  if HasLockedFileInDir(Base + '\user_data\.local_profile\webview2', '*', 4) then
  begin
    Result := True;
    Exit;
  end;
  if HasLockedFileInDir(Base + '\user_data\.local_profile\youtube_browser', '*', 4) then
  begin
    Result := True;
    Exit;
  end;
end;

function WaitForHandlesReleased(AppDir: string): Boolean;
var
  WaitedMs: Integer;
begin
  Result := False;
  WaitedMs := 0;
  while WaitedMs <= WAIT_HANDLE_MAX_MS do
  begin
    if (not IsPrimaryAppRunning(AppDir)) and (not HasTrailingHandles(AppDir)) then
    begin
      Result := True;
      Exit;
    end;
    if WaitedMs >= WAIT_HANDLE_MAX_MS then
      Break;
    Sleep(WAIT_HANDLE_STEP_MS);
    WaitedMs := WaitedMs + WAIT_HANDLE_STEP_MS;
  end;
end;

function EnsureAppStoppedAndReleased(AppDir: string; IsUninstall: Boolean): Boolean;
var
  PromptMsg: string;
  Silent: Boolean;
begin
  Result := True;
  if IsUninstall then
    Silent := UninstallSilent()
  else
    Silent := WizardSilent();

  if not DirExists(AppDir) then
    Exit;

  if IsPrimaryAppRunning(AppDir) then
  begin
    if Silent then
    begin
      Log('Refusing silent operation because YB-Distill is actively running in: ' + AppDir);
      Result := False;
      Exit;
    end;

    if IsUninstall then
      PromptMsg := CustomMessage('AppRunningUninstallMsg')
    else
      PromptMsg := CustomMessage('AppRunningInstallMsg');

    while True do
    begin
      if MsgBox(PromptMsg, mbError, MB_RETRYCANCEL) <> IDRETRY then
      begin
        Result := False;
        Exit;
      end;
      if WaitForHandlesReleased(AppDir) then
      begin
        Result := True;
        Exit;
      end;
    end;
  end;

  if HasTrailingHandles(AppDir) then
  begin
    if WaitForHandlesReleased(AppDir) then
    begin
      Result := True;
      Exit;
    end;
    if Silent then
    begin
      Log('Refusing silent operation because trailing WebView2/Python handles were not released within 5000ms.');
      Result := False;
      Exit;
    end;
    if IsUninstall then
      PromptMsg := CustomMessage('AppRunningUninstallMsg')
    else
      PromptMsg := CustomMessage('AppRunningInstallMsg');
    while True do
    begin
      if MsgBox(PromptMsg, mbError, MB_RETRYCANCEL) <> IDRETRY then
      begin
        Result := False;
        Exit;
      end;
      if WaitForHandlesReleased(AppDir) then
      begin
        Result := True;
        Exit;
      end;
    end;
  end;
end;

function HasCliFlag(FlagName: string): Boolean;
var
  I: Integer;
  Arg, Prefix, Value: string;
begin
  Result := False;
  Prefix := '/' + Uppercase(FlagName) + '=';
  for I := 1 to ParamCount do
  begin
    Arg := Trim(ParamStr(I));
    if Pos(Prefix, Uppercase(Arg)) = 1 then
    begin
      Value := Uppercase(Copy(Arg, Length(Prefix) + 1, Length(Arg)));
      if (Value = '1') or (Value = 'TRUE') or (Value = 'YES') then
      begin
        Result := True;
        Exit;
      end;
    end;
  end;
end;

function ShouldCreateStartMenuIcons(): Boolean;
var
  I: Integer;
  Arg: string;
begin
  Result := True;
  for I := 1 to ParamCount do
  begin
    Arg := Uppercase(Trim(ParamStr(I)));
    if (Arg = '/NOICONS') or (Arg = '/NOICONS=1') then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

function SafeDeleteTreeNoFollowReparse(RootPath: string): Boolean;
var
  CleanPath, ChildPath: string;
  Attrs: Cardinal;
  FindRec: TFindRec;
begin
  Result := True;
  CleanPath := RemoveBackslashUnlessRoot(RootPath);
  Attrs := WinGetFileAttributesW(CleanPath);
  if Attrs = YB_INVALID_FILE_ATTRIBUTES then
    Exit;

  { Never recurse across symlinks or NTFS directory junctions (FILE_ATTRIBUTE_REPARSE_POINT). }
  if (Attrs and YB_FILE_ATTR_REPARSE_POINT) <> 0 then
  begin
    Log('Removing reparse point without recursing into target: ' + CleanPath);
    if (Attrs and YB_FILE_ATTR_DIRECTORY) <> 0 then
    begin
      if (Attrs and YB_FILE_ATTR_READONLY) <> 0 then
        WinSetFileAttributesW(CleanPath, Attrs and (not YB_FILE_ATTR_READONLY));
      Result := WinRemoveDirectoryW(CleanPath);
    end
    else
    begin
      if (Attrs and YB_FILE_ATTR_READONLY) <> 0 then
        WinSetFileAttributesW(CleanPath, Attrs and (not YB_FILE_ATTR_READONLY));
      Result := WinDeleteFileW(CleanPath);
    end;
    Exit;
  end;

  if (Attrs and YB_FILE_ATTR_DIRECTORY) <> 0 then
  begin
    if FindFirst(AddBackslash(CleanPath) + '*', FindRec) then
    begin
      try
        repeat
          if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
          begin
            ChildPath := AddBackslash(CleanPath) + FindRec.Name;
            if not SafeDeleteTreeNoFollowReparse(ChildPath) then
              Result := False;
          end;
        until not FindNext(FindRec);
      finally
        FindClose(FindRec);
      end;
    end;
    if (Attrs and YB_FILE_ATTR_READONLY) <> 0 then
      WinSetFileAttributesW(CleanPath, Attrs and (not YB_FILE_ATTR_READONLY));
    if not WinRemoveDirectoryW(CleanPath) then
    begin
      Log('Failed to remove directory: ' + CleanPath);
      Result := False;
    end;
  end
  else
  begin
    if (Attrs and YB_FILE_ATTR_READONLY) <> 0 then
      WinSetFileAttributesW(CleanPath, Attrs and (not YB_FILE_ATTR_READONLY));
    if not WinDeleteFileW(CleanPath) then
    begin
      Log('Failed to delete file: ' + CleanPath);
      Result := False;
    end;
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  TargetDir: string;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    TargetDir := WizardDirValue();
    if not IsPathWritable(TargetDir) then
    begin
      MsgBox(FmtMessage(CustomMessage('DirNotWritableMsg'), [TargetDir]), mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  TargetDir: string;
begin
  Result := '';
  TargetDir := ExpandConstant('{app}');

  if not IsPathWritable(TargetDir) then
  begin
    Result := FmtMessage(CustomMessage('DirNotWritableMsg'), [TargetDir]);
    Log('Target directory is not writable: ' + TargetDir);
    Exit;
  end;

  if not EnsureAppStoppedAndReleased(TargetDir, False) then
  begin
    Result := CustomMessage('AppRunningInstallMsg');
    Exit;
  end;
end;

function InitializeUninstall(): Boolean;
var
  TargetDir: string;
begin
  ShouldWipeUserData := False;
  TargetDir := ExpandConstant('{app}');
  Result := EnsureAppStoppedAndReleased(TargetDir, True);
  if not Result then
    Log('Uninstall aborted because YB-Distill is still running or handles are locked.');
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  UserDataDir, AppRootDir: string;
  Choice: Integer;
begin
  UserDataDir := ExpandConstant('{app}\user_data');
  AppRootDir := ExpandConstant('{app}');

  if CurUninstallStep = usUninstall then
  begin
    ShouldWipeUserData := False;
    if not DirExists(UserDataDir) then
      Exit;

    if HasCliFlag('KEEPUSERDATA') then
    begin
      Log('Uninstall flag /KEEPUSERDATA=1 -> preserving user_data.');
      ShouldWipeUserData := False;
    end
    else if HasCliFlag('WIPEUSERDATA') then
    begin
      Log('Uninstall flag /WIPEUSERDATA=1 -> wiping user_data.');
      ShouldWipeUserData := True;
    end
    else if UninstallSilent() then
    begin
      Log('Silent uninstall without wipe flag -> preserving user_data by default.');
      ShouldWipeUserData := False;
    end
    else
    begin
      Choice := MsgBox(CustomMessage('KeepUserDataQuestion'), mbConfirmation, MB_YESNO or MB_DEFBUTTON1);
      if Choice = IDNO then
        ShouldWipeUserData := True
      else
        ShouldWipeUserData := False;
    end;
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    if ShouldWipeUserData and DirExists(UserDataDir) then
    begin
      Log('Safely removing user_data (no reparse-point recursion): ' + UserDataDir);
      SafeDeleteTreeNoFollowReparse(UserDataDir);
    end;
  end
  else if CurUninstallStep = usDone then
  begin
    if ShouldWipeUserData and DirExists(AppRootDir) then
    begin
      WinRemoveDirectoryW(AppRootDir);
    end;
  end;
end;

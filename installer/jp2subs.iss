; Inno Setup script for Nishizumi Translations.
;
; Build the app first, then compile this script:
;   uv run --no-sync python build_executable.py --clean
;   iscc /DMyAppVersion=3.0.0 installer\jp2subs.iss
;
; Installs per-user by default so updating never needs an admin prompt, which
; is what lets the in-app updater run the installer unattended.
;
; Two folders are chosen by the user: the program itself (the standard
; destination page) and the folder the multi-gigabyte Whisper models download
; into. The second one is written to %APPDATA%\jp2subs\data_location.json,
; which is the same pointer file the app writes when the folder is changed from
; the Settings page.

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif

; VersionInfoVersion only accepts a numeric version, so strip any pre-release
; suffix: "2.1.0-rc1" becomes "2.1.0".
#if Pos("-", MyAppVersion) > 0
  #define MyNumericVersion Copy(MyAppVersion, 1, Pos("-", MyAppVersion) - 1)
#else
  #define MyNumericVersion MyAppVersion
#endif

#define MyAppName "Nishizumi Translations"
#define MyAppShortName "jp2subs"
#define MyAppPublisher "nishizumi-maho"
#define MyAppURL "https://github.com/nishizumi-maho/Nishizumi-Translations"
#define MyAppExeName "NishizumiTranslations.exe"
#define MyBuildDir "..\dist\NishizumiTranslations"

[Setup]
AppId={{8F3C2A64-6D51-4E7B-9C0A-2E1B4D7F5A93}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
VersionInfoVersion={#MyNumericVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
OutputDir=..\dist\installer
OutputBaseFilename=Nishizumi-Translations-Setup-{#MyAppVersion}
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
; Follows the light or dark mode of Windows. Needs Inno Setup 6.6 or later.
WizardStyle=modern dynamic windows11
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
; Shut the app down cleanly when updating over a running copy.
CloseApplications=yes
RestartApplications=no
AppMutex=NishizumiTranslationsSingleInstance

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"

[InstallDelete]
; The libraries of the previous version. Installing over them would leave the
; ones this version no longer uses, and mixed versions of the ones it does.
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\licenses"

[Files]
Source: "{#MyBuildDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#MyBuildDir}\*"; DestDir: "{app}"; Excludes: "{#MyAppExeName}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; PyInstaller leaves __pycache__ folders behind on first run.
Type: filesandordirs; Name: "{app}\__pycache__"

[Code]
// The program folder comes from the standard destination page; this extra page
// picks where the downloaded models, FFmpeg and the engine live, so a small
// system drive never has to hold several gigabytes of models.
var
  DataDirPage: TInputDirWizardPage;
  ShownDataDir: String;

function DefaultDataDir(): String;
begin
  Result := ExpandConstant('{localappdata}\jp2subs');
end;

function PointerFile(): String;
begin
  Result := ExpandConstant('{userappdata}\jp2subs\data_location.json');
end;

// Undoes the escapes of a JSON string. False when it holds a \uXXXX, which is
// how versions before 3.0 wrote letters outside ASCII and is not decoded here.
function JsonUnescape(var Value: String): Boolean;
var
  Source: String;
  I: Integer;
begin
  Source := Value;
  Value := '';
  Result := True;
  I := 1;
  while I <= Length(Source) do
  begin
    if (Source[I] = '\') and (I < Length(Source)) then
    begin
      I := I + 1;
      if Source[I] = 'u' then
        Result := False;
    end;
    Value := Value + Source[I];
    I := I + 1;
  end;
end;

// Reads the folder the app is using today. The app writes this same file when
// the location is changed from its Settings page, so an unattended update
// carries that choice forward instead of resetting it.
function ConfiguredDataDir(): String;
var
  Lines: TArrayOfString;
  I, Position: Integer;
  Line, Value: String;
begin
  Result := DefaultDataDir();
  if not LoadStringsFromFile(PointerFile(), Lines) then
    Exit;
  for I := 0 to GetArrayLength(Lines) - 1 do
  begin
    Line := Lines[I];
    Position := Pos('"data_dir"', Line);
    if Position = 0 then
      Continue;
    Line := Copy(Line, Position + Length('"data_dir"'), Length(Line));
    Position := Pos('"', Line);
    if Position = 0 then
      Continue;
    Line := Copy(Line, Position + 1, Length(Line));
    Position := Pos('"', Line);
    if Position = 0 then
      Continue;
    Value := Trim(Copy(Line, 1, Position - 1));
    if JsonUnescape(Value) and (Value <> '') then
      Result := Value;
    Exit;
  end;
end;

// Whether something in one of the app's folders is its own: a name in Known, as
// |a|b|, a component on the app's list, or a download that says it is ours.
function IsOurs(const Folder, Name, Known, Listed, List: String): Boolean;
var
  Component, Ending: String;
begin
  Component := Name;
  Ending := ExtractFileExt(Name);
  // A download that is not finished, or a copy that was replaced.
  if (Ending = '.incomplete') or (Ending = '.old') then
    Component := ChangeFileExt(Name, '');
  Result := (Name = '.') or (Name = '..') or
    (Pos('|' + Name + '|', Known) > 0) or
    (Pos(Listed + Component + '"', List) > 0) or
    ((Ending = '.incomplete') and FileExists(Folder + Name + '\.jp2subs-download'));
end;

// Whether one of the app's folders, such as models\ggml, holds anything else.
function HasStrangers(const DataDir, Place, Known, List: String): Boolean;
var
  Found: TFindRec;
  Folder, Listed: String;
begin
  Result := False;
  Folder := AddBackslash(AddBackslash(DataDir) + Place);
  // As the list spells it: "D:\\jp2subs\\models\\ggml\\small"
  Listed := '\' + Place + '\';
  StringChangeEx(Listed, '\', '\\', True);
  if FindFirst(Folder + '*', Found) then
  begin
    try
      repeat
        if not IsOurs(Folder, Lowercase(Found.Name), Known, Listed, List) then
          Result := True;
      until not FindNext(Found);
    finally
      FindClose(Found);
    end;
  end;
end;

// Whether a folder holds things that the app did not put there. Plenty of
// programs call a folder "models" or "tools", so what is in them counts, and
// only the app's list of what it installed makes it ours.
function HoldsOtherFiles(const Folder: String): Boolean;
var
  Raw: AnsiString;
  List: String;
begin
  List := '';
  if LoadStringFromFile(AddBackslash(Folder) + 'components.json', Raw) then
    List := Lowercase(String(Raw));
  Result := HasStrangers(Folder, '', '|components.json|components.json.tmp|models|tools|cache|desktop.ini|', '') or
    HasStrangers(Folder, 'models', '|ggml|translation|', List) or
    HasStrangers(Folder, 'models\ggml', '', List) or
    HasStrangers(Folder, 'models\translation', '', List) or
    HasStrangers(Folder, 'tools', '', List) or
    HasStrangers(Folder, 'cache', '|asr|updates|', '');
end;

procedure InitializeWizard;
begin
  DataDirPage := CreateInputDirPage(wpSelectDir,
    'Select Model Folder',
    'Where should the models and FFmpeg be stored?',
    'Nishizumi Translations downloads models of up to several gigabytes when it is first used.' + #13#10 +
    'Pick any drive with room to spare - it does not have to be the drive the program is installed on.' + #13#10 + #13#10 +
    'Click Next to continue.',
    False, '');
  DataDirPage.Add('');
  // Not GetPreviousData: that is the folder picked when the program was first
  // installed, and would undo a change made in the app since.
  ShownDataDir := ConfiguredDataDir();
  DataDirPage.Values[0] := ShownDataDir;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Chosen: String;
begin
  Result := True;
  if (DataDirPage <> nil) and (CurPageID = DataDirPage.ID) then
  begin
    Chosen := Trim(DataDirPage.Values[0]);
    if Chosen = '' then
    begin
      MsgBox('Choose a folder for the models and tools.', mbError, MB_OK);
      Result := False;
      Exit;
    end;
    // Left as it was. An unattended update must not stop here because the
    // drive with the models is not plugged in today.
    if CompareText(Chosen, ShownDataDir) = 0 then
      Exit;
    // Nobody but the app uses the standard folder, whatever is left in it.
    if (CompareText(Chosen, DefaultDataDir()) <> 0) and HoldsOtherFiles(Chosen) then
    begin
      Chosen := AddBackslash(Chosen) + 'jp2subs';
      if MsgBox('That folder already holds other files. Setup will use a new one inside it, ' +
                'so that removing models later never touches them:' + #13#10 + #13#10 + Chosen,
                mbConfirmation, MB_OKCANCEL) <> IDOK then
      begin
        Result := False;
        Exit;
      end;
      DataDirPage.Values[0] := Chosen;
    end;
    // Creating it now surfaces a wrong drive letter here rather than halfway
    // through a 3 GB download.
    if not ForceDirectories(Chosen) then
    begin
      MsgBox('Setup could not create:' + #13#10 + Chosen + #13#10 + #13#10 +
             'Choose another folder.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function JsonEscape(const Value: String): String;
begin
  Result := Value;
  StringChangeEx(Result, '\', '\\', True);
  StringChangeEx(Result, '"', '\"', True);
end;

procedure SaveDataLocation();
var
  Chosen: String;
  Lines: TArrayOfString;
begin
  Chosen := Trim(DataDirPage.Values[0]);
  // Nothing was changed, so neither is the file. An update must never lose the
  // folder, least of all one this script could not read.
  if CompareText(Chosen, ShownDataDir) = 0 then
    Exit;
  // No pointer file means "use the standard per-user folder", so choosing the
  // default is recorded by removing any pointer an earlier run left behind.
  if CompareText(RemoveBackslashUnlessRoot(Chosen), RemoveBackslashUnlessRoot(DefaultDataDir())) = 0 then
  begin
    DeleteFile(PointerFile());
    Exit;
  end;
  ForceDirectories(ExpandConstant('{userappdata}\jp2subs'));
  // As UTF-8: SaveStringToFile would write Japanese letters as question marks.
  SetArrayLength(Lines, 3);
  Lines[0] := '{';
  Lines[1] := '  "data_dir": "' + JsonEscape(Chosen) + '"';
  Lines[2] := '}';
  SaveStringsToUTF8File(PointerFile(), Lines, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    SaveDataLocation();
end;

// Downloaded models and ffmpeg live outside {app} - wherever the user put them
// - so offer to remove them too, since they can be several gigabytes.
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if (CurUninstallStep = usPostUninstall) and not UninstallSilent() then
  begin
    DataDir := ConfiguredDataDir();
    if DirExists(DataDir) and HoldsOtherFiles(DataDir) then
      MsgBox('The downloaded models and FFmpeg are still in' + #13#10 + #13#10 + DataDir + #13#10 + #13#10 +
             'That folder holds other files too, so nothing was deleted there. ' +
             'Look through it and delete what you no longer need.',
             mbInformation, MB_OK)
    else if DirExists(DataDir) then
    begin
      if MsgBox('Also delete the downloaded models and FFmpeg?' + #13#10 + #13#10 +
                DataDir + #13#10 + #13#10 +
                'Choose No to keep them for a future install.',
                mbConfirmation, MB_YESNO) = IDYES then
      begin
        DelTree(DataDir, True, True, True);
        DeleteFile(PointerFile());
      end;
    end;
  end;
end;

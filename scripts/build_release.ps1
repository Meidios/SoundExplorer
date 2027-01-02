param([string]$Version = "3.6.22", [switch]$SkipInstaller, [switch]$Isolated, [switch]$VerifyOnly)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
# Fail before cleaning or creating any output. The version also enters the
# PyInstaller resource expression and the installer filename.
$VersionNumber = & $Python -B (Join-Path $PSScriptRoot "check_frozen.py") --version-check $Version
if ($LASTEXITCODE -ne 0) { throw "Version check failed." }
$VersionTuple = $VersionNumber.Replace('.', ',')
$VersionFlags = if ($Version -cmatch 'rc') { '0x2' } else { '0x0' }
$Notes = Join-Path $ProjectRoot "docs\release-notes-$Version.md"
if (-not (Test-Path -LiteralPath $Notes -PathType Leaf)) { throw "Release notes are missing: $Notes" }
if ($VerifyOnly) {
    $Isolated = $true
    Write-Host "Local verification only. No application or installer will be launched."
}
$OutputRoot = $ProjectRoot
if ($Isolated) {
    $OutputRoot = Join-Path ([IO.Path]::GetTempPath()) ("SoundExplorer-check-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $OutputRoot | Out-Null
    Write-Host "Isolated output $OutputRoot"
}
$BuildDir = Join-Path $OutputRoot "build"
$DistDir = Join-Path $OutputRoot "dist"
$StageDir = Join-Path $OutputRoot "staging"
$ReleaseDir = Join-Path $OutputRoot "release"

foreach ($Target in @($BuildDir, $DistDir, $StageDir, $ReleaseDir)) {
    $Absolute = [System.IO.Path]::GetFullPath($Target)
    if (-not $Absolute.StartsWith($OutputRoot + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to clean a path outside the build root: $Absolute"
    }
    if (-not $Isolated -and (Test-Path -LiteralPath $Absolute)) { Remove-Item -LiteralPath $Absolute -Recurse -Force }
    New-Item -ItemType Directory -Path $Absolute | Out-Null
}

$Commit = "uncommitted-working-tree"
$PreviousErrorAction = $ErrorActionPreference
$ErrorActionPreference = "SilentlyContinue"
$CandidateCommit = (git -C $ProjectRoot rev-parse --verify HEAD 2>$null)
$GitExitCode = $LASTEXITCODE
$ErrorActionPreference = $PreviousErrorAction
if ($GitExitCode -eq 0 -and $CandidateCommit) {
    $Dirty = git -C $ProjectRoot status --porcelain
    if ($LASTEXITCODE -eq 0) {
        $Commit = $CandidateCommit
        if ($Dirty) { $Commit = "$Commit-dirty" }
    }
}
$VersionFile = Join-Path $BuildDir "windows_version_info.txt"
$UpdateVersionFile = Join-Path $BuildDir "update_windows_version_info.txt"
$McpVersionFile = Join-Path $BuildDir "mcp_windows_version_info.txt"
function Write-SoundExplorerVersionFile([string]$BinaryName, [string]$Destination) {
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($VersionTuple), prodvers=($VersionTuple), mask=0x3f, flags=$VersionFlags, OS=0x40004, fileType=0x1, subtype=0x0, date=(0,0)),
  kids=[StringFileInfo([StringTable('040904B0', [StringStruct('CompanyName','SoundExplorer'), StringStruct('FileDescription','$BinaryName'), StringStruct('FileVersion','$Version'), StringStruct('InternalName','$BinaryName'), StringStruct('OriginalFilename','$BinaryName.exe'), StringStruct('ProductName','SoundExplorer'), StringStruct('ProductVersion','$Version'), StringStruct('SpecialBuild','$Commit')])]), VarFileInfo([VarStruct('Translation',[1033,1200])])]
)
"@ | Set-Content -LiteralPath $Destination -Encoding UTF8
}
Write-SoundExplorerVersionFile 'SoundExplorer' $VersionFile
Write-SoundExplorerVersionFile 'SoundExplorer.Update' $UpdateVersionFile
Write-SoundExplorerVersionFile 'SoundExplorer.MCP' $McpVersionFile

Push-Location $ProjectRoot
try {
    & $Python -B -m scripts.build_source $Version $OutputRoot
    if ($LASTEXITCODE -ne 0) { throw "Source and license packaging failed." }
    & $Python -B -m pytest -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { throw "Tests failed." }
    $PreviousVersionFile = $env:SOUNDEXPLORER_VERSION_FILE
    $PreviousUpdateVersionFile = $env:SOUNDEXPLORER_UPDATE_VERSION_FILE
    $PreviousPyInstallerConfig = $env:PYINSTALLER_CONFIG_DIR
    $env:SOUNDEXPLORER_VERSION_FILE = $VersionFile
    $env:SOUNDEXPLORER_UPDATE_VERSION_FILE = $UpdateVersionFile
    if ($Isolated) { $env:PYINSTALLER_CONFIG_DIR = Join-Path $OutputRoot "pyinstaller" }
    $OriginalPath = $env:Path
    try {
        # Dependency discovery must not see unrelated DLLs from developer tools.
        # In particular, Poppler ships an incompatible icuuc.dll that has the
        # same filename as the Windows ICU compatibility library used by Qt.
        $env:Path = @(
            (Join-Path $ProjectRoot ".venv\Scripts")
            (Join-Path $env:WINDIR "System32")
            $env:WINDIR
            (Join-Path $env:WINDIR "System32\Wbem")
        ) -join [System.IO.Path]::PathSeparator
        $CleanArgs = if ($Isolated) { @() } else { @("--clean") }
        $GuiBuild = Join-Path $BuildDir "gui"
        & $Python -B -m PyInstaller --noconfirm @CleanArgs --distpath $GuiBuild --workpath $BuildDir "SoundExplorer.spec"
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }
        $GuiBundle = Join-Path $GuiBuild "SoundExplorer"
        Copy-Item -LiteralPath (Join-Path $GuiBundle "SoundExplorer.exe") -Destination $DistDir
        Copy-Item -LiteralPath (Join-Path $GuiBundle "_internal") -Destination $DistDir -Recurse
        & $Python -B -m PyInstaller --noconfirm @CleanArgs --distpath $DistDir --workpath $BuildDir --specpath $BuildDir --paths (Join-Path $ProjectRoot "src") --onefile --console --noupx --name "SoundExplorer.MCP" --version-file $McpVersionFile --exclude-module PySide6 --exclude-module numpy --exclude-module sounddevice --exclude-module soundfile --exclude-module pytest --exclude-module lupa --copy-metadata mcp --icon (Join-Path $ProjectRoot "icon.ico") (Join-Path $ProjectRoot "mcp_stdio.py")
        if ($LASTEXITCODE -ne 0) { throw "MCP server build failed." }
        $BridgeDir = Join-Path $DistDir "integrations\reaper"
        New-Item -ItemType Directory -Path $BridgeDir -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $ProjectRoot "integrations\reaper\SoundExplorer_Bridge.lua") -Destination $BridgeDir
    } finally {
        $env:Path = $OriginalPath
        $env:SOUNDEXPLORER_VERSION_FILE = $PreviousVersionFile
        $env:SOUNDEXPLORER_UPDATE_VERSION_FILE = $PreviousUpdateVersionFile
        $env:PYINSTALLER_CONFIG_DIR = $PreviousPyInstallerConfig
    }
} finally { Pop-Location }

$Analyses = @(Get-ChildItem -LiteralPath (Join-Path $BuildDir "SoundExplorer") -Filter "Analysis-*.toc" -File)
if ($Analyses.Count -lt 2) { throw "PyInstaller analysis manifest is missing." }
foreach ($Analysis in $Analyses) {
    $AnalysisText = Get-Content -LiteralPath $Analysis.FullName -Raw
    if ($AnalysisText -match '(?i)\\.cache\\codex-runtimes|[\\/]poppler[\\/].*icu(?:dt|in|uc)\d*\.dll') {
        throw "Release dependency analysis contains a DLL from the developer toolchain."
    }
}

$Exe = Join-Path $DistDir "SoundExplorer.exe"
if (-not (Test-Path -LiteralPath $Exe)) { throw "PyInstaller did not produce SoundExplorer.exe." }

& $Python -B (Join-Path $PSScriptRoot "check_frozen.py") $Exe
if ($LASTEXITCODE -ne 0) { throw "Frozen archive check failed." }

function Assert-SoundExplorerVersion([string]$File, [string]$ExpectedVersion) {
    $Info = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($File)
    $FileNumber = @($Info.FileMajorPart, $Info.FileMinorPart, $Info.FileBuildPart, $Info.FilePrivatePart) -join "."
    $ProductNumber = @($Info.ProductMajorPart, $Info.ProductMinorPart, $Info.ProductBuildPart, $Info.ProductPrivatePart) -join "."
    # Inno Setup pads its string resources to a fixed width.
    if ($Info.FileVersion.TrimEnd() -ne $ExpectedVersion -or $Info.ProductVersion.TrimEnd() -ne $ExpectedVersion -or
        $FileNumber -ne $VersionNumber -or $ProductNumber -ne $VersionNumber -or
        $Info.ProductName.TrimEnd() -ne 'SoundExplorer') {
        throw "Version or product identity does not match for $File"
    }
}
Assert-SoundExplorerVersion $Exe $Version
$UpdateExe = Join-Path $DistDir "_internal\SoundExplorer.Update.exe"
Assert-SoundExplorerVersion $UpdateExe $Version
if ([System.Diagnostics.FileVersionInfo]::GetVersionInfo($UpdateExe).OriginalFilename -ne 'SoundExplorer.Update.exe') {
    throw "Frozen update helper filename does not match."
}
$McpExe = Join-Path $DistDir "SoundExplorer.MCP.exe"
Assert-SoundExplorerVersion $McpExe $Version
if ([System.Diagnostics.FileVersionInfo]::GetVersionInfo($McpExe).OriginalFilename -ne 'SoundExplorer.MCP.exe') {
    throw "Frozen MCP executable filename does not match."
}
if ([System.Diagnostics.FileVersionInfo]::GetVersionInfo($Exe).IsPreRelease -ne ($Version -cmatch 'rc')) {
    throw "Frozen executable prerelease flag does not match."
}
if ([System.Diagnostics.FileVersionInfo]::GetVersionInfo($Exe).OriginalFilename -ne 'SoundExplorer.exe') {
    throw "Frozen executable filename does not match."
}
Write-Host "Verified SoundExplorer $Version ($Commit)."

if (-not $VerifyOnly) {
# A PyInstaller exception dialog also keeps the process alive, so checking only
# the process state is a false positive. Enumerate hidden Win32 windows so the
# smoke test does not flash a visible application window during a release build.
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public sealed class SoundExplorerWindowInfo
{
    public string Title { get; set; }
    public bool HasIcon { get; set; }
}

public static class SoundExplorerWindowProbe
{
    private delegate bool EnumWindowsProc(IntPtr window, IntPtr parameter);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc callback, IntPtr parameter);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowTextLength(IntPtr window);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder title, int maximum);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr SendMessage(IntPtr window, uint message, IntPtr parameter, IntPtr value);

    public static SoundExplorerWindowInfo[] Find(int[] processIds)
    {
        var wanted = new HashSet<uint>();
        foreach (var processId in processIds) wanted.Add((uint)processId);
        var result = new List<SoundExplorerWindowInfo>();
        EnumWindows(delegate(IntPtr window, IntPtr parameter)
        {
            uint processId;
            GetWindowThreadProcessId(window, out processId);
            if (!wanted.Contains(processId)) return true;
            var length = GetWindowTextLength(window);
            if (length <= 0) return true;
            var title = new StringBuilder(length + 1);
            GetWindowText(window, title, title.Capacity);
            var bigIcon = SendMessage(window, 0x007F, IntPtr.Zero, IntPtr.Zero);
            var smallIcon = SendMessage(window, 0x007F, new IntPtr(1), IntPtr.Zero);
            result.Add(new SoundExplorerWindowInfo {
                Title = title.ToString(),
                HasIcon = bigIcon != IntPtr.Zero || smallIcon != IntPtr.Zero
            });
            return true;
        }, IntPtr.Zero);
        return result.ToArray();
    }
}
"@

$SmokeDataHome = Join-Path $BuildDir "smoke-runtime"
New-Item -ItemType Directory -Path $SmokeDataHome -Force | Out-Null
$SmokeProcess = $null
try {
    $PreviousDataHome = $env:SOUNDEXPLORER_DATA_HOME
    $PreviousLegacyHome = $env:SOUNDEXPLORER_LEGACY_HOME
    $PreviousTransferHome = $env:SOUNDEXPLORER_TRANSFER_HOME
    $env:SOUNDEXPLORER_DATA_HOME = $SmokeDataHome
    $env:SOUNDEXPLORER_LEGACY_HOME = Join-Path $SmokeDataHome "legacy"
    $env:SOUNDEXPLORER_TRANSFER_HOME = Join-Path $SmokeDataHome "transfer"
    $SmokeProcess = Start-Process -FilePath $Exe -PassThru -WindowStyle Hidden
    $SmokeDeadline = (Get-Date).AddSeconds(30)
    $SmokePassed = $false
    do {
        Start-Sleep -Milliseconds 500
        $ProcessSnapshot = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
        $SmokeIds = [System.Collections.Generic.HashSet[int]]::new()
        [void]$SmokeIds.Add([int]$SmokeProcess.Id)
        do {
            $Added = $false
            foreach ($Candidate in $ProcessSnapshot) {
                if ($SmokeIds.Contains([int]$Candidate.ParentProcessId) -and $SmokeIds.Add([int]$Candidate.ProcessId)) {
                    $Added = $true
                }
            }
        } while ($Added)
        $Windows = [SoundExplorerWindowProbe]::Find([int[]]@($SmokeIds))
        if ($Windows.Title -contains "Unhandled exception in script") {
            throw "Frozen application opened the PyInstaller exception dialog."
        }
        $MainWindow = $Windows | Where-Object { $_.Title -eq "SoundExplorer" } | Select-Object -First 1
        if ($MainWindow) {
            if (-not $MainWindow.HasIcon) { throw "Frozen application main window has no Windows icon handle." }
            $SmokePassed = $true
        }
    } while (-not $SmokePassed -and (Get-Date) -lt $SmokeDeadline -and -not $SmokeProcess.HasExited)
    if (-not $SmokePassed) { throw "Frozen application did not open its main window within 30 seconds." }
    $SmokeWindow = Get-Process -Id ([int[]]@($SmokeIds)) -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $Exe -and $_.MainWindowTitle -eq "SoundExplorer" } |
        Select-Object -First 1
    if (-not $SmokeWindow -or -not $SmokeWindow.CloseMainWindow() -or -not $SmokeProcess.WaitForExit(10000)) {
        throw "Frozen application did not close normally."
    }
    if ($SmokeProcess.ExitCode -ne 0) { throw "Frozen application exited with $($SmokeProcess.ExitCode)." }
    Write-Host "Smoke test passed. The main window closed normally."
} finally {
    if ($null -ne $SmokeProcess -and -not $SmokeProcess.HasExited) {
        $ProcessSnapshot = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
        $IdsToStop = [System.Collections.Generic.HashSet[int]]::new()
        [void]$IdsToStop.Add([int]$SmokeProcess.Id)
        do {
            $Added = $false
            foreach ($Candidate in $ProcessSnapshot) {
                if ($IdsToStop.Contains([int]$Candidate.ParentProcessId) -and $IdsToStop.Add([int]$Candidate.ProcessId)) {
                    $Added = $true
                }
            }
        } while ($Added)
        foreach ($ProcessId in $IdsToStop) { Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue }
    }
    $env:SOUNDEXPLORER_DATA_HOME = $PreviousDataHome
    $env:SOUNDEXPLORER_LEGACY_HOME = $PreviousLegacyHome
    $env:SOUNDEXPLORER_TRANSFER_HOME = $PreviousTransferHome
}
}

Copy-Item -LiteralPath $Exe -Destination (Join-Path $StageDir "SoundExplorer.exe")
Copy-Item -LiteralPath (Join-Path $DistDir "_internal") -Destination $StageDir -Recurse
Copy-Item -LiteralPath (Join-Path $DistDir "SoundExplorer.MCP.exe") -Destination $StageDir
Copy-Item -LiteralPath (Join-Path $BridgeDir "SoundExplorer_Bridge.lua") -Destination $StageDir
$RuntimeDir = Join-Path $StageDir "_internal"
& $Python -B (Join-Path $PSScriptRoot "check_frozen.py") (Join-Path $StageDir "SoundExplorer.exe")
if ($LASTEXITCODE -ne 0) { throw "Staged application check failed." }
$Forbidden = Get-ChildItem -LiteralPath $StageDir -Recurse -File | Where-Object {
    -not $_.FullName.StartsWith($RuntimeDir + '\', [StringComparison]::OrdinalIgnoreCase) -and (
    $_.Extension -in @('.db','.sqlite','.sqlite3','.wav','.flac','.mp3','.aif','.aiff','.json') -or $_.FullName -match '(?i)[\\/](cache|caches|transfer|data|config|logs)[\\/]'
    )
}
if ($Forbidden) { throw "Release staging contains forbidden user data: $($Forbidden.FullName -join ', ')" }

if (-not $VerifyOnly) {
    Copy-Item -LiteralPath $Notes -Destination (Join-Path $ReleaseDir "Release-Notes-$Version.md")
}
if (-not $SkipInstaller) {
    $Candidates = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")
    $Iscc = $Candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $Iscc) { throw "Inno Setup 6 was not found. Install it or pass -SkipInstaller for an internal EXE build." }
    & $Iscc "/DSourceExe=$(Join-Path $StageDir 'SoundExplorer.exe')" "/DOutputDir=$ReleaseDir" "/DAppVersion=$Version" "/DAppVersionNumber=$VersionNumber" (Join-Path $ProjectRoot "installer\SoundExplorer.iss")
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed." }
    $Setup = Join-Path $ReleaseDir "SoundExplorer-$Version-Setup.exe"
    Assert-SoundExplorerVersion $Setup $Version
}
Push-Location $ProjectRoot
try {
    & $Python -B -m scripts.build_source $Version $OutputRoot --verify
    if ($LASTEXITCODE -ne 0) { throw "Source or license verification failed." }
} finally { Pop-Location }
$SourceZip = "SoundExplorer-$Version-Source.zip"
if ($VerifyOnly) {
    $Files = @("staging\SoundExplorer.exe", "staging\SoundExplorer.MCP.exe", "staging\SoundExplorer_Bridge.lua")
    $Files += @(Get-ChildItem -LiteralPath $RuntimeDir -File -Recurse | Sort-Object FullName | ForEach-Object {
        $_.FullName.Substring($OutputRoot.Length + 1)
    })
    $Files += @("staging\licenses\LICENSE", "staging\licenses\THIRD_PARTY_NOTICES.md", "staging\licenses\THIRD_PARTY_LICENSES.txt", "staging\licenses\SOURCE.txt", "release\$SourceZip")
    if (-not $SkipInstaller) { $Files += "release\SoundExplorer-$Version-Setup.exe" }
    $Checksums = foreach ($Relative in $Files) {
        $Hash = Get-FileHash -LiteralPath (Join-Path $OutputRoot $Relative) -Algorithm SHA256
        "$($Hash.Hash.ToLowerInvariant())  $Relative"
    }
    $Checksums | Set-Content -LiteralPath (Join-Path $OutputRoot "SHA256SUMS.txt") -Encoding ASCII
    Write-Output $Checksums
    Write-Host "Local verification completed. Startup and installation have not been tested."
    return
}
$HashLines = foreach ($Artifact in (Get-ChildItem -LiteralPath $ReleaseDir -File | Where-Object { $_.Extension -eq '.exe' -or $_.Name -eq $SourceZip })) {
    $Hash = Get-FileHash -LiteralPath $Artifact.FullName -Algorithm SHA256
    "$($Hash.Hash.ToLowerInvariant())  $($Artifact.Name)"
}
$HashLines | Set-Content -LiteralPath (Join-Path $ReleaseDir "SHA256SUMS.txt") -Encoding ASCII
if ($Isolated) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "Start-SoundExplorer-Beta.cmd") -Destination $OutputRoot
    Write-Host "Internal test launcher $OutputRoot\Start-SoundExplorer-Beta.cmd"
}
Write-Host "Release artifacts created in $ReleaseDir"

@echo off
setlocal DisableDelayedExpansion
if not exist "%~dp0dist\SoundExplorer.exe" exit /b 1
if not exist "%~dp0dist\_internal\base_library.zip" exit /b 1
set "SOUNDEXPLORER_DATA_HOME=%~dp0beta-runtime\data-home"
set "SOUNDEXPLORER_LEGACY_HOME=%~dp0beta-runtime\empty-legacy"
set "SOUNDEXPLORER_TRANSFER_HOME=%~dp0beta-runtime\transfer"
start "" /D "%~dp0dist" "%~dp0dist\SoundExplorer.exe"

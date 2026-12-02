@echo off
rem claudebridge one-shot setup: installs, starts the bridge, picks a folder and a
rem model, then opens Claude Code on it. Safe to run repeatedly.
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title claudebridge setup
set "BASE=http://127.0.0.1:8787"
set "HELP=python scripts\setup_helpers.py"
set "PYTHONUTF8=1"

echo.
echo   claudebridge - run Claude Code on your claude.ai account
echo   -----------------------------------------------------
echo.

rem ---------------------------------------------------------------- python
where python >nul 2>nul
if errorlevel 1 (
  echo [x] Python was not found on PATH.
  echo     Install Python 3.10+ from https://python.org and tick "Add to PATH".
  goto :fail
)
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if errorlevel 1 (
  echo [x] Python 3.10 or newer is required.
  goto :fail
)
echo [1/7] python ok

rem ---------------------------------------------------------------- packages
python -c "import fastapi, uvicorn, httpx, pydantic, playwright" >nul 2>nul
if errorlevel 1 (
  echo [2/7] installing python packages ^(one time^)...
  python -m pip install --quiet --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo [x] package install failed. Run: python -m pip install -r requirements.txt
    goto :fail
  )
) else (
  echo [2/7] packages ok
)

rem ---------------------------------------------------------------- browser
python -c "from playwright.sync_api import sync_playwright as p; b=p().start(); print(b.chromium.executable_path)" >nul 2>nul
if errorlevel 1 (
  echo [3/7] downloading Chromium ^(one time, ~150 MB^)...
  python -m playwright install chromium
  if errorlevel 1 (
    echo [x] Chromium download failed. Run: python -m playwright install chromium
    goto :fail
  )
) else (
  echo [3/7] chromium ok
)

rem ---------------------------------------------------------------- token
for /f "usebackq delims=" %%T in (`%HELP% token`) do set "TOKEN=%%T"
if "%TOKEN%"=="" (
  echo [x] could not create an API token.
  goto :fail
)
echo [4/7] token ok

rem ---------------------------------------------------------------- server
%HELP% status "%BASE%" "%TOKEN%" > "%TEMP%\cb_status.txt"
set /p STATUS=<"%TEMP%\cb_status.txt"
for /f "delims=" %%S in ("%STATUS%") do set "STATUS=%%S"
if "%STATUS%"=="down" (
  echo [5/7] starting the bridge...
  start "claudebridge" /min python -m claudebridge serve --token "%TOKEN%"
  %HELP% wait "%BASE%" "%TOKEN%" >nul
  if errorlevel 1 (
    echo [x] the bridge did not come up on %BASE%.
    echo     Start it manually in this folder: run.bat
    goto :fail
  )
  %HELP% status "%BASE%" "%TOKEN%" > "%TEMP%\cb_status.txt"
  set /p STATUS=<"%TEMP%\cb_status.txt"
for /f "delims=" %%S in ("%STATUS%") do set "STATUS=%%S"
) else (
  echo [5/7] bridge already running
)

if "%STATUS%"=="no-accounts" (
  echo [!] no claude.ai account yet - a browser window will open, log in there.
  python -m claudebridge accounts add --name main
  if errorlevel 1 goto :fail
  %HELP% status "%BASE%" "%TOKEN%" > "%TEMP%\cb_status.txt"
  set /p STATUS=<"%TEMP%\cb_status.txt"
for /f "delims=" %%S in ("%STATUS%") do set "STATUS=%%S"
)
echo %STATUS%| findstr /b /c:"limited:" >nul
if not errorlevel 1 goto :quota
if "%STATUS%"=="limited" goto :quota
goto :pickdir

:quota
set "MINUTES=%STATUS:limited:=%"
echo [!] the free-plan window is used up - resets in about %MINUTES% minutes.
echo     You can still open Claude Code; requests answer 429 until then.
set "GO="
set /p GO="    Continue anyway? [Y/n]: "
for /f "delims=" %%G in ("%GO%") do set "GO=%%G"
if /i "%GO%"=="n" goto :eof
goto :pickdir

rem ---------------------------------------------------------------- folder
:pickdir
echo [6/7] choose the folder to work in
set "PS1=%TEMP%\cb_pickdir.ps1"
> "%PS1%" echo Add-Type -AssemblyName System.Windows.Forms
>>"%PS1%" echo $d = New-Object System.Windows.Forms.FolderBrowserDialog
>>"%PS1%" echo $d.Description = 'Select the folder Claude Code should open'
>>"%PS1%" echo $d.ShowNewFolderButton = $false
>>"%PS1%" echo if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }
set "WORKDIR="
if defined CB_WORKDIR set "WORKDIR=%CB_WORKDIR%"
if not defined WORKDIR (
  for /f "usebackq delims=" %%D in (`powershell -NoProfile -STA -ExecutionPolicy Bypass -File "%PS1%"`) do set "WORKDIR=%%D"
)
if not defined WORKDIR (
  echo     no folder chosen - using %CD%
  set "WORKDIR=%CD%"
)
if not exist "%WORKDIR%" (
  echo [x] folder not found: %WORKDIR%
  goto :fail
)
echo     folder: %WORKDIR%

@echo on
echo [7/7] choose a model
if defined CB_MODEL (
  set "MODEL=%CB_MODEL%"
  goto :launch
)
%HELP% models "%BASE%" "%TOKEN%" > "%TEMP%\cb_models.txt"
set "DEFAULT="
for /f "usebackq tokens=1,* delims==" %%A in ("%TEMP%\cb_models.txt") do (
  if "%%A"=="DEFAULT" (set "DEFAULT=%%B") else (echo %%A%%B)
)
if not defined DEFAULT set "DEFAULT=1"
set "PICK="
set /p PICK="    number, or a model id [%DEFAULT%]: "
for /f "delims=" %%P in ("%PICK%") do set "PICK=%%P"
if not defined PICK set "PICK=%DEFAULT%"
for /f "usebackq delims=" %%M in (`%HELP% pick "%BASE%" "%TOKEN%" "%PICK%"`) do set "MODEL=%%M"
if not defined MODEL set "MODEL=claude-sonnet-4-5-20250929"
echo     model: %MODEL%

rem ---------------------------------------------------------------- launch
:launch
set "ANTHROPIC_BASE_URL=%BASE%"
set "ANTHROPIC_AUTH_TOKEN=%TOKEN%"
set "ANTHROPIC_MODEL=%MODEL%"
set "ANTHROPIC_SMALL_FAST_MODEL=%MODEL%"
set "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1"
echo.
echo   bridge   %BASE%   ^(dashboard: %BASE%/admin^)
echo   model    %MODEL%
echo   folder   %WORKDIR%
echo   quit Claude Code with /exit or Ctrl+C. The bridge keeps running.
echo.
echo ON
pushd "%WORKDIR%"
claude --model "%MODEL%"
set "CODE=%ERRORLEVEL%"
popd
if not "%CODE%"=="0" if not "%CODE%"=="130" if not "%CODE%"=="143" (
  echo.
  echo   Claude Code exited with code %CODE%.
  echo   Diagnostics: python -m claudebridge doctor
  pause
)
exit /b %CODE%

:fail
echo.
echo   Setup stopped. See docs\TROUBLESHOOTING.md or run: python -m claudebridge doctor
pause
exit /b 1

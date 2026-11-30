@echo off
cd /d "%~dp0"
if "%CLAUDEBRIDGE_TOKEN%"=="" (
  for /f "delims=" %%t in ('python -c "import secrets;print(secrets.token_urlsafe(18))"') do set CLAUDEBRIDGE_TOKEN=%%t
)
echo Starting claudebridge on http://127.0.0.1:8787
echo token: %CLAUDEBRIDGE_TOKEN%
echo Point Claude Code at it with: python -m claudebridge install --token %CLAUDEBRIDGE_TOKEN%
python -m claudebridge serve --token "%CLAUDEBRIDGE_TOKEN%" %*

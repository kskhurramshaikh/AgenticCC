@echo off
setlocal
set "LOG=%~dp0state\tester_setup.log"
if not exist "%~dp0state" mkdir "%~dp0state"
echo === AgenticCC Tester setup %date% %time% === > "%LOG%"
echo === AgenticCC: Tester setup (Node.js + headless Chromium for Playwright) ===
where node >nul 2>nul
if errorlevel 1 (
  echo Node.js not found. Installing Node.js LTS with winget...
  echo node missing, installing via winget >> "%LOG%"
  winget install --id OpenJS.NodeJS.LTS -e --silent --accept-package-agreements --accept-source-agreements >> "%LOG%" 2>&1
  set "PATH=%PATH%;%ProgramFiles%\nodejs"
) else (
  echo Node.js already installed. >> "%LOG%"
)
echo node: >> "%LOG%"
node --version >> "%LOG%" 2>&1
echo npx: >> "%LOG%"
call npx --version >> "%LOG%" 2>&1
echo Installing headless Chromium for Playwright...
call npx -y playwright install chromium >> "%LOG%" 2>&1
echo Pre-fetching Playwright MCP...
call npx -y @playwright/mcp@latest --version >> "%LOG%" 2>&1
echo RESULT: >> "%LOG%"
where npx >> "%LOG%" 2>&1 && echo TESTER_SETUP_OK >> "%LOG%" || echo TESTER_SETUP_FAILED >> "%LOG%"
echo.
echo Done. Details in agents\state\tester_setup.log. You can close this window.
pause

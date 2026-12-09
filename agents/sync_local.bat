@echo off
REM Bring this PC up to date with what the agents (running on Render) pushed to GitHub.
cd /d "%~dp0.."
git pull --rebase --autostash
pause

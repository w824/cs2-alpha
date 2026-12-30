@echo off
chcp 65001 >nul
cd /d "%~dp0"
title CS2 Alpha Shortcut Installer
py -m cs2_alpha.launcher --create-shortcut
echo.
pause

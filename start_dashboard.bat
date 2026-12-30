@echo off
chcp 65001 >nul
cd /d "%~dp0"
title CS2 Alpha Quant Terminal
py -m cs2_alpha.launcher --mode browser
if errorlevel 1 pause

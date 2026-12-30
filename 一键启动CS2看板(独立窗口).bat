@echo off
chcp 65001 >nul
cd /d "%~dp0"
where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -m cs2_alpha.launcher --mode app
    exit /b 0
)
title CS2 Alpha Quant Terminal (App Mode)
py -m cs2_alpha.launcher --mode app
if errorlevel 1 pause

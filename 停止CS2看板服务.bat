@echo off
chcp 65001 >nul
cd /d "%~dp0"
title CS2 Alpha Stop Service
py -m cs2_alpha.launcher --stop
timeout /t 2 >nul

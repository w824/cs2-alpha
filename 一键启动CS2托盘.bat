@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [CS2 Alpha] 正在启动系统托盘驻留服务...
start "" /min py -m cs2_alpha.tray

@echo off
chcp 65001 >nul
title Agent Hub - Agent 终端启动器
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher\start-agents.ps1" %*
echo.
pause

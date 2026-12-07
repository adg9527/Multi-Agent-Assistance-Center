@echo off
chcp 65001 >nul
title Agent Hub - 组件启动器
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launcher\start-components.ps1" %*
echo.
pause

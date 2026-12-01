@echo off
chcp 65001 > nul
title Dung Market ^& News MCP Hub Server
color 0C
echo ========================================================
echo    DANG DUNG MARKET ^& NEWS MCP HUB SERVER (PORT 8006)
echo ========================================================
echo.

set FOUND=0
for /f "tokens=5" %%a in ('netstat -aon ^| findstr ":8006" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%a > nul 2>&1
    echo [OK] Da tat tien trinh PID: %%a (Port 8006)
    set FOUND=1
)

if "%FOUND%"=="0" (
    echo [INFO] Market ^& News MCP Hub hien khong chay tren port 8006.
)

echo.
echo Hoan tat giai phong Port 8006!
timeout /t 2 > nul

@echo off

cd /d %~dp0

set APP_NAME=ollama-telegram-bot

echo ===============================
echo Checking existing PM2 process...
echo ===============================

:: Get process list and check manually
pm2 list | findstr /I "%APP_NAME%" >nul

IF %ERRORLEVEL% EQU 0 (
    echo Process found. Deleting...
    pm2 delete %APP_NAME%
) ELSE (
    echo No existing process found.
)

echo ===============================
echo Starting bot...
echo ===============================

pm2 start ecosystem.config.js

IF %ERRORLEVEL% NEQ 0 (
    echo Failed to start PM2 app!
    pause
    exit /b 1
)

echo ===============================
echo Saving PM2 state...
echo ===============================

pm2 save

echo ===============================
echo Bot started successfully!
echo ===============================

pause
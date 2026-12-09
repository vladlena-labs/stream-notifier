@echo off
chcp 65001 >nul
title Stream Notifier v2 - setup

echo.
echo Installing required Python packages...
echo.

py -m pip install --upgrade websocket-client pystray pillow
if errorlevel 1 (
    echo.
    echo Trying "python" instead of "py"...
    python -m pip install --upgrade websocket-client pystray pillow
)

echo.
echo Starting Stream Notifier v2...
start "" pyw "%~dp0notify_stream_notifier_v2.pyw"
if errorlevel 1 start "" pythonw "%~dp0notify_stream_notifier_v2.pyw"

@echo off
chcp 65001 >nul
start "" pyw "%~dp0notify_stream_notifier_v2.pyw"
if errorlevel 1 start "" pythonw "%~dp0notify_stream_notifier_v2.pyw"

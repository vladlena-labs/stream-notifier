@echo off
chcp 65001 >nul
REM Запускает notifier, который сам запустит OBS по сохранённому пути
REM или попробует найти стандартную установку OBS.
start "" pyw "%~dp0notify_stream_notifier_v2.pyw" --launch-obs
if errorlevel 1 start "" pythonw "%~dp0notify_stream_notifier_v2.pyw" --launch-obs

@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Создание виртуального окружения...
    py -m venv .venv
    .venv\Scripts\python.exe -m pip install -r requirements.txt
)

echo Запуск ИИ-чата с пересылкой в Telegram...
start "" http://127.0.0.1:8000
.venv\Scripts\python.exe app.py
pause

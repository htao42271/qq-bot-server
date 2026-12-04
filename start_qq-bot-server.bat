@echo off
title qq-bot-server Launcher

call ".venv\Scripts\activate.bat"

python jmcomic/bot_server.py

echo qq-bot-server 已启动

timeout /t 5 >nul
exit
@echo off
title Stop jmcomic QQ Bot

echo Stopping jmcomic QQ bot...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$targets = Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*jmcomic/bot_server.py*') -or ($_.Name -eq 'cmd.exe' -and $_.CommandLine -like '*start_qq-bot-server.bat*') }; if (-not $targets) { Write-Host 'No running bot process found.'; exit 0 }; $targets | ForEach-Object { Write-Host ('Stopping PID=' + $_.ProcessId + ' ' + $_.Name); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host 'Bot processes stopped.'"

timeout /t 5 >nul
exit

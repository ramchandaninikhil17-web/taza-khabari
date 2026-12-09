@echo off
title Taza Khabari - Local Control Center
cd /d "%~dp0"
echo Starting Taza Khabari on http://127.0.0.1:8000 ...
echo Default Admin Username: admin
echo Check .env for ADMIN_PASSWORD (default generated: taza12345)
start "" http://127.0.0.1:8000/customize
".venv\Scripts\taza-khabari.exe" serve
pause

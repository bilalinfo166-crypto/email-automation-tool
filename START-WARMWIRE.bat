@echo off
title WarmWire Server
cd /d "%~dp0"
echo Purane server band kar raha hoon...
taskkill /F /IM python.exe >nul 2>&1
timeout /t 2 /nobreak >nul
echo Zaroori cheezein check kar raha hoon...
python -m pip install -q -r requirements.txt
echo Browser khol raha hoon...
start "" http://127.0.0.1:8000/
echo.
echo  ==^> Is window ko BAND MAT KARO. Server yahin chalta hai.
echo  ==^> Naya version aaye to tool khud update ho jayega.
echo.
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
pause

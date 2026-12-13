@echo off
title WarmWire Server
cd /d "%~dp0"
echo Zaroori cheezein check kar raha hoon...
python -c "import fastapi, uvicorn, sqlalchemy, requests, bs4, dns" >nul 2>&1
if errorlevel 1 (
  echo Pehli dafa setup ho raha hai, thora wait karo...
  python -m pip install -q -r requirements.txt
)
echo Server start kar raha hoon...
start "WarmWire Server - isay band mat karo" /min python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
echo Browser khul raha hai...
timeout /t 4 /nobreak >nul
start "" http://127.0.0.1:8000/
echo.
echo  ==^> WarmWire chal raha hai: http://127.0.0.1:8000/
echo  ==^> Band karne ke liye "WarmWire Server" wali window band kar do.
echo  ==^> Naya version aaye to tool khud update ho jayega.
echo.
pause

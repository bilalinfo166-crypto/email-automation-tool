@echo off
title WarmWire
cd /d "%~dp0"
echo ============================================
echo   WarmWire start ho raha hai...
echo ============================================
echo.

rem --- Python dhundo: pehle py launcher, phir python ---
set PY=
py -3 --version >nul 2>&1 && set PY=py -3
if not defined PY (
  python --version >nul 2>&1 && set PY=python
)
if not defined PY (
  echo [MASLA] Is PC par Python nahi mila.
  echo.
  echo 1. https://www.python.org/downloads/ se Python install karo
  echo 2. Install karte waqt "Add python.exe to PATH" wala tick lazmi lagao
  echo 3. Phir ye file dobara chalao
  echo.
  pause
  exit /b 1
)
echo Python mil gaya: %PY%

rem --- Zaroori packages check karo ---
%PY% -c "import fastapi, uvicorn, sqlalchemy, requests, bs4, dns" >nul 2>&1
if errorlevel 1 (
  echo Pehli dafa setup ho raha hai, 1-2 minute lag sakte hain...
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 (
    echo.
    echo [MASLA] Setup fail ho gaya. Upar wala error dekho.
    echo Internet check karke ye file dobara chalao.
    echo.
    pause
    exit /b 1
  )
)

rem --- Agar server pehle se chal raha hai to sirf browser kholo ---
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8000/; exit 0 } catch { exit 1 }" >nul 2>&1
if not errorlevel 1 (
  echo WarmWire pehle se chal raha hai. Browser khol raha hoon...
  start "" http://127.0.0.1:8000/
  pause
  exit /b 0
)

rem --- Server chalao (window khuli rahegi taake error nazar aaye) ---
echo Server start kar raha hoon...
start "WarmWire Server - isay band mat karo" %PY% -m uvicorn app.main:app --host 127.0.0.1 --port 8000

rem --- Server ready honay ka wait karo, phir browser kholo ---
echo Server ready honay ka wait kar raha hoon...
set /a TRIES=0
:waitloop
set /a TRIES+=1
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8000/; exit 0 } catch { exit 1 }" >nul 2>&1
if not errorlevel 1 goto ready
if %TRIES% GEQ 30 goto failed
timeout /t 2 /nobreak >nul
goto waitloop

:failed
echo.
echo [MASLA] Server 60 second mein start nahi hua.
echo "WarmWire Server" wali window mein error dekho aur screenshot bhej do.
echo.
pause
exit /b 1

:ready
echo.
echo ============================================
echo   WarmWire chal raha hai!
echo   Browser mein khul raha hai: http://127.0.0.1:8000/
echo.
echo   - "WarmWire Server" wali window band mat karo,
echo     warna tool band ho jayega.
echo   - Band karne ke liye wo window band kar do.
echo   - Naya version aaye to tool khud update ho jayega.
echo ============================================
start "" http://127.0.0.1:8000/
pause

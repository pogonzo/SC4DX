@echo off
setlocal EnableDelayedExpansion
title SC 4DX - Build
echo.
echo  SC 4DX - compilation de l'exe (Windows 10 / 11, 64 bits)
echo.

:: Python : lanceur "py" en priorite, sinon "python"
set PY=
py -3 --version >nul 2>&1 && set PY=py -3
if not defined PY (
    python --version >nul 2>&1 && set PY=python
)
if not defined PY (
    echo [ERREUR] Python 3.10+ introuvable. Installe-le depuis python.org
    echo          et coche "Add Python to PATH".
    pause & exit /b 1
)
for /f "tokens=*" %%i in ('%PY% --version 2^>^&1') do echo [OK] %%i

echo.
echo [1/3] Installation des dependances...
%PY% -m pip install --upgrade pip --quiet
%PY% -m pip install sounddevice numpy pynput pystray pillow grpcio protobuf pyinstaller --quiet
if errorlevel 1 ( echo [ERREUR] pip install a echoue. & pause & exit /b 1 )
%PY% -m pip install cuesdk --quiet 2>nul
if errorlevel 1 ( echo [INFO] cuesdk indisponible : exe sans iCUE ) else ( echo [OK] cuesdk installe )

echo.
echo [2/3] Compilation (1 a 2 minutes)...
%PY% -m PyInstaller sc_haptic.spec --noconfirm --clean
if errorlevel 1 (
    echo [ERREUR] PyInstaller a echoue. Relance en administrateur ou desactive l'antivirus le temps du build.
    pause & exit /b 1
)

echo.
echo [3/3] Empreinte SHA-256 :
if exist dist\SC-4DX.exe (
    certutil -hashfile dist\SC-4DX.exe SHA256 | findstr /v "hash CertUtil"
    echo.
    echo OK : dist\SC-4DX.exe
) else (
    echo [ERREUR] dist\SC-4DX.exe introuvable.
)
echo.
pause

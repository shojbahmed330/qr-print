@echo off
REM ============================================================
REM  PhotoPrintQR - one-click Windows build (run on Windows PC)
REM  Needs: Python 3.12 from python.org ("Add to PATH" ticked),
REM         internet for pip, ~2 GB free disk.
REM  Result: dist\PhotoPrintQR\PhotoPrintQR.exe + Desktop shortcut
REM ============================================================
setlocal
cd /d %~dp0
title PhotoPrintQR build

python --version >nul 2>&1 || (
  echo Python পাওয়া যায়নি। python.org থেকে Python 3.12 বসান,
  echo বসানোর সময় "Add python.exe to PATH" টিক দিন, তারপর আবার চালান।
  pause & exit /b 1
)

if not exist .venv-build python -m venv .venv-build
call .venv-build\Scripts\activate.bat

python -m pip install --upgrade pip
pip install -r requirements.txt -r requirements-desktop.txt || (
  echo দরকারি package বসাতে সমস্যা হয়েছে। internet দেখে আবার চালান।
  pause & exit /b 1
)

REM rembg model: download once here so shop PC needs no download.
python -c "from rembg import new_session; new_session('u2net_human_seg')" || echo Model download হয়নি - app প্রথমবার নিজে নামিয়ে নেবে।

pyinstaller --noconfirm PhotoPrintQR.spec || (
  echo Build হয়নি। উপরের error-এর ছবি পাঠান।
  pause & exit /b 1
)

REM Desktop shortcut to the built exe
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\PhotoPrintQR.lnk'); $s.TargetPath='%~dp0dist\PhotoPrintQR\PhotoPrintQR.exe'; $s.WorkingDirectory='%~dp0dist\PhotoPrintQR'; $s.Save()"

echo.
echo ============================================================
echo  তৈরি: dist\PhotoPrintQR\PhotoPrintQR.exe
echo  Desktop-এ PhotoPrintQR shortcut তৈরি হয়েছে।
echo  একই folder-এ SumatraPDF.exe রাখুন (ঠিক মাপে print-এর জন্য):
echo    https://www.sumatrapdfreader.org/download-free-pdf-viewer
echo  এবার shortcut-এ double-click করে setup wizard শেষ করুন।
echo ============================================================
pause

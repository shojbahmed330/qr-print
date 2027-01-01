@echo off
REM ============================================================
REM  PhotoPrintQR - one-click Windows build (run on Windows PC)
REM  Needs: Python 3.12 64-bit from python.org ("Add to PATH"),
REM         SumatraPDF.exe in THIS folder, internet for pip.
REM  Result: dist\PhotoPrintQR\PhotoPrintQR.exe + Desktop shortcut
REM  Pkg3: the build FAILS LOUDLY (Bangla) instead of silently
REM  making a broken exe: wrong Python, missing/stale rembg
REM  model, missing SumatraPDF, missing dist files, or a built
REM  exe that fails --headless-check all stop the build.
REM  Version single source: VERSION in desktop_app.py.
REM ============================================================
setlocal
cd /d %~dp0
title PhotoPrintQR build

python --version >nul 2>&1 || (
  echo Python পাওয়া যায়নি। python.org থেকে Python 3.12 বসান,
  echo বসানোর সময় "Add python.exe to PATH" টিক দিন, তারপর আবার চালান।
  pause & exit /b 1
)
REM Python must be 3.11-3.13, 64-bit (onnxruntime/rembg wheels).
python -c "import sys,struct; ok=(3,11)<=sys.version_info[:2]<(3,14) and struct.calcsize('P')==8; print(sys.version); sys.exit(0 if ok else 1)" || (
  echo সমস্যা: Python 3.11-3.13 এর 64-bit version লাগবে।
  echo python.org থেকে Python 3.12 ^(64-bit^) বসিয়ে আবার চালান।
  pause & exit /b 1
)
for /f %%v in ('python -c "import re;print(re.search(r'VERSION = \"([^\"]+)\"',open('desktop_app.py',encoding='utf-8').read()).group(1))"') do set APP_VERSION=%%v
if "%APP_VERSION%"=="" (
  echo সমস্যা: desktop_app.py থেকে VERSION পড়া যায়নি।
  pause & exit /b 1
)
echo FormPilot AI version %APP_VERSION% build হচ্ছে...

REM SumatraPDF must be here BEFORE the build: exact-size printing
REM depends on it, so a build without it is a broken build.
if not exist SumatraPDF.exe (
  echo.
  echo সমস্যা: SumatraPDF.exe এই folder-এ নেই, তাই build বন্ধ।
  echo ঠিক মাপে print-এর জন্য এটা নামিয়ে এই folder-এ
  echo ^(build_windows.bat-এর পাশে^) রাখুন, তারপর আবার চালান:
  echo   https://www.sumatrapdfreader.org/download-free-pdf-viewer
  pause & exit /b 1
)

if not exist .venv-build python -m venv .venv-build || (
  echo সমস্যা: .venv-build তৈরি হয়নি। উপরের error-এর ছবি পাঠান।
  pause & exit /b 1
)
call .venv-build\Scripts\activate.bat

python -m pip install --upgrade pip || (
  echo সমস্যা: pip update হয়নি। internet দেখে আবার চালান।
  pause & exit /b 1
)
pip install -r requirements.txt -r requirements-desktop.txt || (
  echo দরকারি package বসাতে সমস্যা হয়েছে। internet দেখে আবার চালান।
  pause & exit /b 1
)
REM Dependency lock of THIS build, kept beside the exe.
pip freeze > dist-requirements-lock.txt || (
  echo সমস্যা: dependency lock লেখা যায়নি।
  pause & exit /b 1
)
python -c "import webview, pystray, rembg, onnxruntime, cv2, fitz; print('imports ok')" || (
  echo সমস্যা: দরকারি package import হয়নি। উপরের error-এর ছবি পাঠান।
  pause & exit /b 1
)

REM rembg model: download once here so shop PC needs no download.
python -c "from rembg import new_session; new_session('u2net_human_seg')" || (
  echo সমস্যা: background কাটার model download হয়নি।
  echo internet ঠিক করে এই ফাইলটা আবার চালান।
  pause & exit /b 1
)
if not exist "%USERPROFILE%\.rembg\models\u2net_human_seg\u2net_human_seg.onnx" (
  echo.
  echo সমস্যা: background কাটার model পাওয়া যায়নি, তাই exe তৈরি
  echo বন্ধ করা হলো। Model ছাড়া exe বানালে দোকানের PC-তে
  echo প্রথমবার internet লাগত।
  pause & exit /b 1
)
REM Model must be the real ~168MB file, not a stale/truncated stub.
python -c "import os,sys; p=os.path.expandvars(r'%%USERPROFILE%%\.rembg\models\u2net_human_seg\u2net_human_seg.onnx'); s=os.path.getsize(p); print('model bytes',s); sys.exit(0 if s>50_000_000 else 1)" || (
  echo সমস্যা: rembg model ফাইলটা অসম্পূর্ণ মনে হচ্ছে।
  echo %%USERPROFILE%%\.rembg folder মুছে আবার চালান।
  pause & exit /b 1
)

pyinstaller --noconfirm PhotoPrintQR.spec || (
  echo Build হয়নি। উপরের error-এর ছবি পাঠান।
  pause & exit /b 1
)

REM ---- dist assertions: nothing missing may pass as "success"
if not exist dist\PhotoPrintQR\PhotoPrintQR.exe (
  echo Build-এর পর exe পাওয়া যায়নি। উপরের error-এর ছবি পাঠান।
  pause & exit /b 1
)
copy /y SumatraPDF.exe dist\PhotoPrintQR\SumatraPDF.exe >nul || (
  echo সমস্যা: SumatraPDF.exe dist folder-এ copy হয়নি।
  pause & exit /b 1
)
copy /y dist-requirements-lock.txt dist\PhotoPrintQR\requirements-lock.txt >nul
for %%f in (
  "dist\PhotoPrintQR\SumatraPDF.exe"
  "dist\PhotoPrintQR\_internal\static\index.html"
  "dist\PhotoPrintQR\_internal\assets\logo.png"
  "dist\PhotoPrintQR\_internal\assets\logo.ico"
  "dist\PhotoPrintQR\_internal\rembg\models\u2net_human_seg\u2net_human_seg.onnx"
) do if not exist %%f (
  echo সমস্যা: build-এ দরকারি ফাইল নেই: %%f
  echo এই exe দোকানে দেওয়া যাবে না। উপরের error-এর ছবি পাঠান।
  pause & exit /b 1
)

REM ---- smoke test the BUILT exe (not the source): headless-check
REM writes headless-check.json into its data folder.
set "CHECK_HOME=%TEMP%\PhotoPrintQR-headless-check"
if exist "%CHECK_HOME%" rmdir /s /q "%CHECK_HOME%"
mkdir "%CHECK_HOME%"
set "PHOTO_PRINT_HOME=%CHECK_HOME%"
start /wait "" dist\PhotoPrintQR\PhotoPrintQR.exe --headless-check --port 18765
if not exist "%CHECK_HOME%\headless-check.json" (
  echo সমস্যা: তৈরি exe --headless-check-এ সাড়া দেয়নি।
  echo এই exe দোকানে দেওয়া যাবে না। %CHECK_HOME% দেখুন।
  pause & exit /b 1
)
findstr /c:"\"panel\"" "%CHECK_HOME%\headless-check.json" >nul || (
  echo সমস্যা: তৈরি exe-র headless-check অসম্পূর্ণ।
  type "%CHECK_HOME%\headless-check.json"
  pause & exit /b 1
)
findstr /c:"%APP_VERSION%" "%CHECK_HOME%\headless-check.json" >nul || (
  echo সমস্যা: তৈরি exe-র version %APP_VERSION% মিলছে না।
  pause & exit /b 1
)
echo তৈরি exe-র headless-check ঠিক আছে ^(version %APP_VERSION%^)।
set "PHOTO_PRINT_HOME="

REM WebView2 / VC++ on THIS pc (installer checks the shop pc too).
reg query "HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2C-4295-8BDF-00C3A9A7E4C5}" /v pv >nul 2>&1 || (
  echo সতর্কতা: এই PC-তে WebView2 Runtime পাওয়া যায়নি।
  echo দোকানের PC-তে না থাকলে app-এর window খুলবে না।
  echo Microsoft-এর site থেকে WebView2 Runtime বসান।
)
if not exist "%WINDIR%\System32\vcruntime140.dll" (
  echo সতর্কতা: VC++ Runtime পাওয়া যায়নি।
  echo Microsoft-এর Visual C++ Redistributable x64 বসান।
)

REM Desktop shortcut to the built exe
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\PhotoPrintQR.lnk'); $s.TargetPath='%~dp0dist\PhotoPrintQR\PhotoPrintQR.exe'; $s.WorkingDirectory='%~dp0dist\PhotoPrintQR'; $s.IconLocation='%~dp0dist\PhotoPrintQR\PhotoPrintQR.exe,0'; $s.Save()" || (
  echo সতর্কতা: Desktop shortcut তৈরি হয়নি, exe ঠিক আছে।
)

REM Installer, if Inno Setup is present: version from desktop_app.py
where ISCC >nul 2>&1 && (
  ISCC /DMyAppVersion=%APP_VERSION% installer.iss || (
    echo সমস্যা: installer তৈরি হয়নি। উপরের error-এর ছবি পাঠান।
    pause & exit /b 1
  )
  echo Installer তৈরি: Output\FormPilotAI-Setup-%APP_VERSION%.exe
)

echo.
echo ============================================================
echo  তৈরি: dist\PhotoPrintQR\PhotoPrintQR.exe ^(version %APP_VERSION%^)
echo  Desktop-এ PhotoPrintQR shortcut তৈরি হয়েছে।
echo  SumatraPDF.exe, model, headless-check — সব যাচাই হয়েছে।
echo  এবার shortcut-এ double-click করে setup wizard শেষ করুন।
echo ============================================================
pause

@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo ============================================
echo  LiveCaption one-click setup
echo ============================================

echo [1/5] Checking Python (need 3.11+)...
python --version >nul 2>&1
if errorlevel 1 (
  echo  Python not found. Install Python 3.11+ from https://www.python.org/downloads/
  echo  and tick "Add python.exe to PATH", then run setup.bat again.
  pause
  exit /b 1
)
python -c "import sys; exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo  Your Python is older than 3.11. Please install a newer one from python.org.
  pause
  exit /b 1
)
python --version

echo [2/5] Creating virtual environment and installing dependencies...
if not exist ".venv\Scripts\python.exe" python -m venv .venv
call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
pip install -r requirements.txt
if errorlevel 1 (
  echo  Dependency installation failed. Check your network and retry.
  pause
  exit /b 1
)

echo [3/5] Downloading Silero VAD model...
if not exist "models" mkdir "models"
if not exist "models\silero_vad.onnx" (
  powershell -NoProfile -Command "Invoke-WebRequest -Uri 'https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx' -OutFile 'models\silero_vad.onnx'"
  if errorlevel 1 echo  VAD download failed - grab it manually, see SETUP.md.
) else (
  echo  Already present, skipping.
)

echo [4/5] Detecting GPU to pick a translation model...
set "MODEL=hy-mt3:1.8b"
set "VRAM_MB=0"
for /f "tokens=*" %%a in ('nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2^>nul') do set "VRAM_MB=%%a"
if "%VRAM_MB%"=="0" (
  echo  No NVIDIA GPU detected.
  echo  Recommendation: skip the local engine and use DeepSeek or Groq cloud translation in Settings.
  goto after_ollama
)
echo  VRAM detected: %VRAM_MB% MiB
if %VRAM_MB% LEQ 4608 echo  4 GB class card: hy-mt3:1.8b is the right choice ^(default^).
if %VRAM_MB% GTR 4608 echo  You have headroom: hy-mt3:1.8b stays the default; qwen3.5:2b / gemma3:4b are options in Settings.

echo [5/5] Checking Ollama (local translation engine)...
where ollama >nul 2>&1
if errorlevel 1 (
  echo  Ollama not found. Install it from https://ollama.com/download for the free local engine,
  echo  or skip it and use a cloud engine.
) else (
  echo  Pulling translation model %MODEL% ...
  ollama pull %MODEL%
)
:after_ollama

echo.
echo ============================================
echo  Setup done. Final check:
echo    .venv\Scripts\python doctor.py
echo  Then run the app:
echo    .venv\Scripts\activate
echo    python LiveCaption.py
echo  Local ASR is the default in 5.1: put the X-ASR model folders
echo  in models\ (see SETUP.md). AssemblyAI cloud ASR is optional;
echo  paste its key in Settings if you use it. Guide: SETUP.md
echo ============================================
pause

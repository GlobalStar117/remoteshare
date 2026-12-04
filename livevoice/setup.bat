@echo off
rem LiveVoice setup: Python venv, PyTorch (CUDA 12.1 or CPU), dependencies, model files (~2 GB).
rem   setup.bat          NVIDIA GPU (recommended)
rem   setup.bat --cpu    no NVIDIA GPU
setlocal
cd /d "%~dp0"
set "TORCH_INDEX=https://download.pytorch.org/whl/cu121"
if /i "%~1"=="--cpu" set "TORCH_INDEX=https://download.pytorch.org/whl/cpu"

set "PY=python"
where py >nul 2>nul && py -3.12 -c "" >nul 2>nul && set "PY=py -3.12"
if "%PY%"=="python" where py >nul 2>nul && py -3.11 -c "" >nul 2>nul && set "PY=py -3.11"

if not exist .venv\Scripts\python.exe (
  echo Creating virtual environment...
  %PY% -m venv .venv || goto :fail
)
set "VPY=.venv\Scripts\python.exe"
%VPY% -m pip install --upgrade pip || goto :fail
echo Installing PyTorch from %TORCH_INDEX% ...
%VPY% -m pip install torch==2.5.1 torchaudio==2.5.1 --index-url %TORCH_INDEX% || goto :fail
echo Installing dependencies...
%VPY% -m pip install "numpy>=1.26,<2.1" einops==0.8.0 x-transformers==2.2.11 "safetensors>=0.4" "sounddevice>=0.4.7" "soundfile>=0.12" "soxr>=0.5" "aiohttp>=3.9" "huggingface_hub>=0.25" "gdown>=5.2" || goto :fail
rem s3prl pulls in a large training stack; only its WavLM module is used, which needs nothing extra.
%VPY% -m pip install --no-deps s3prl==0.4.17 || goto :fail
echo Downloading model files...
%VPY% download_models.py || goto :fail
echo.
echo Setup complete. Start LiveVoice with:  run.bat
exit /b 0
:fail
echo.
echo Setup failed - see the error above.
exit /b 1

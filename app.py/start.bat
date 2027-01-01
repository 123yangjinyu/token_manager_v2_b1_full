@echo off
cd /d "%~dp0"
title Token Manager
python -c "import streamlit, pandas, requests, cryptography, openpyxl" >nul 2>&1
if errorlevel 1 (
  echo First run: installing dependencies, please wait...
  python -m pip install -q -r requirements.txt
  if errorlevel 1 (
    echo Dependency install failed. Need Python 3.9+ and internet.
    pause
    exit /b 1
  )
)
echo Starting Token Manager ...
echo Local URL: http://localhost:8501
echo Keep this black window open. Closing it stops the service.
python -m streamlit run app.py --server.port 8501
pause
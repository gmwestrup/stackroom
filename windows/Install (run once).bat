@echo off
cd /d "%~dp0"
echo Installing what Stackroom needs. This takes a minute or two.
where py >nul 2>nul && (py -m pip install -r requirements.txt) || (python -m pip install -r requirements.txt)
if errorlevel 1 (echo. & echo Something went wrong. Is Python installed? Get it from python.org and tick "Add Python to PATH".) else (echo. & echo Done. Double-click Stackroom.pyw to start.)
pause

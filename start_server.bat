@echo off
cd /d "%~dp0"

echo ============================================
echo   Orac Server Launcher
echo ============================================
echo.

:: Check if venv exists
if exist "venv\Scripts\python.exe" (
    goto :start_server
)

echo First run detected - setting up environment...
echo.

:: Find best available Python 3.9+ with venv support
set "PYTHON_CMD="
set "BEST_VER=0"

where py >nul 2>&1
if %errorlevel% equ 0 (
    call :check_py_launcher
)

for /f "delims=" %%P in ('where python3 2^>nul') do (
    call :check_python_exe "%%P"
)

for /f "delims=" %%P in ('where python 2^>nul') do (
    call :check_python_exe "%%P"
)

if not defined PYTHON_CMD (
    echo ERROR: Python 3.9+ not found. Please install Python 3.9+ from https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during installation.
    pause
    exit /b 1
)

:found_python
echo Found Python: %PYTHON_CMD%

:: Check Python version
%PYTHON_CMD% --version
echo.

:: Create virtual environment
echo Creating virtual environment...
%PYTHON_CMD% -m venv venv
if %errorlevel% neq 0 (
    echo ERROR: Failed to create virtual environment.
    pause
    exit /b 1
)
echo Virtual environment created successfully.
echo.

:: Install requirements
echo Installing dependencies...
venv\Scripts\pip.exe install -r requirements.txt
if %errorlevel% neq 0 (
    echo ERROR: Failed to install dependencies.
    pause
    exit /b 1
)
echo Dependencies installed successfully.
echo.

:: Check for config.json
if not exist "config.json" (
    if exist "config.example.json" (
        echo Copying config.example.json to config.json...
        copy config.example.json config.json >nul
        echo.
        echo NOTE: Default API keys are pre-configured in config.json.
        echo       You can customise them at any time by editing config.json.
        echo.
    )
)

echo Setup complete!
echo.

:start_server
set ORAC_LAUNCHER_LOOP=1
echo Checking for updated dependencies...
venv\Scripts\pip.exe install -q -r requirements.txt
echo Starting Orac Server...
venv\Scripts\python.exe -W ignore::SyntaxWarning run_server.py
if %errorlevel% equ 42 (
    echo.
    echo Restarting Orac Server after update...
    echo.
    timeout /t 2 /nobreak >nul
    goto :start_server
)
pause
exit /b 0

:check_py_launcher
set "CAND_VER="
del /q "%TEMP%\orac_pyver.tmp" 2>nul
py -3 -c "import sys,venv;print(sys.version_info[0]*1000+sys.version_info[1])" > "%TEMP%\orac_pyver.tmp" 2>nul
if not errorlevel 1 (
    if exist "%TEMP%\orac_pyver.tmp" set /p CAND_VER=<"%TEMP%\orac_pyver.tmp"
)
del /q "%TEMP%\orac_pyver.tmp" 2>nul
if not defined CAND_VER exit /b 0
echo %CAND_VER%| findstr /r "^[0-9][0-9]*$" >nul 2>&1
if errorlevel 1 exit /b 0
if %CAND_VER% lss 3009 exit /b 0
if %CAND_VER% gtr %BEST_VER% (
    set "BEST_VER=%CAND_VER%"
    set "PYTHON_CMD=py -3"
)
exit /b 0

:check_python_exe
set "CAND_EXE=%~1"
set "CAND_VER="
del /q "%TEMP%\orac_pyver.tmp" 2>nul
call "%CAND_EXE%" -c "import sys,venv;print(sys.version_info[0]*1000+sys.version_info[1])" > "%TEMP%\orac_pyver.tmp" 2>nul
if not errorlevel 1 (
    if exist "%TEMP%\orac_pyver.tmp" set /p CAND_VER=<"%TEMP%\orac_pyver.tmp"
)
del /q "%TEMP%\orac_pyver.tmp" 2>nul
if not defined CAND_VER exit /b 0
echo %CAND_VER%| findstr /r "^[0-9][0-9]*$" >nul 2>&1
if errorlevel 1 exit /b 0
if %CAND_VER% lss 3009 exit /b 0
if %CAND_VER% gtr %BEST_VER% (
    set "BEST_VER=%CAND_VER%"
    set "PYTHON_CMD="%CAND_EXE%""
)
exit /b 0

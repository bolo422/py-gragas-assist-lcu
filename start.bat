@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
set "PYTHONUTF8=1"
set "PYTHON_EXE="

rem Explicit override, then actual Python installations (not Store aliases).
if defined GRAGAS_PYTHON if exist "%GRAGAS_PYTHON%" set "PYTHON_EXE=%GRAGAS_PYTHON%"
for /D %%D in ("%LOCALAPPDATA%\Python\pythoncore-*") do if not defined PYTHON_EXE if exist "%%~fD\python.exe" set "PYTHON_EXE=%%~fD\python.exe"
for /D %%D in ("%LOCALAPPDATA%\Programs\Python\Python*") do if not defined PYTHON_EXE if exist "%%~fD\python.exe" set "PYTHON_EXE=%%~fD\python.exe"
rem LOCALAPPDATA may be redirected by Windows application containers.
if not defined PYTHON_EXE if exist "%USERPROFILE%\AppData\Local\Python\pythoncore-3.14-64\python.exe" set "PYTHON_EXE=%USERPROFILE%\AppData\Local\Python\pythoncore-3.14-64\python.exe"
for /D %%D in ("%USERPROFILE%\AppData\Local\Python\pythoncore-*") do if not defined PYTHON_EXE if exist "%%~fD\python.exe" set "PYTHON_EXE=%%~fD\python.exe"
for /D %%D in ("%USERPROFILE%\AppData\Local\Programs\Python\Python*") do if not defined PYTHON_EXE if exist "%%~fD\python.exe" set "PYTHON_EXE=%%~fD\python.exe"
if defined PYTHON_EXE goto direct

:fallback
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto pythonpath
echo Python 3.10 ou superior nao foi encontrado.
echo Instale o Python ou defina GRAGAS_PYTHON com o caminho de python.exe.
pause
popd
exit /b 1

:direct
"%PYTHON_EXE%" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if errorlevel 1 goto fallback
"%PYTHON_EXE%" -X utf8 app.py %*
goto finish

:launcher
py -3 -X utf8 app.py %*
goto finish

:pythonpath
python -X utf8 app.py %*

:finish
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" pause
popd
exit /b %EXIT_CODE%

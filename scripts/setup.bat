@echo off
chcp 65001 >nul
setlocal

:: ==============================================================================
:: StudyHub - 1-Click Windows Setup and GUI Launcher
:: Checks Python 3.11+, creates .venv, installs StudyHub, creates StudyHub.lnk,
:: and launches the native desktop GUI via pythonw.exe without a console window.
:: ==============================================================================

pushd "%~dp0.."
set "ROOT=%CD%"
set "LOG_FILE=%ROOT%\state\setup.log"

if not exist "%ROOT%\state" mkdir "%ROOT%\state"
echo [StudyHub] Папка проекта: %ROOT%
echo === StudyHub setup log (%DATE% %TIME%) === > "%LOG_FILE%"

set "PY_CMD="

:: 1. Prefer existing .venv if already created
if exist "%ROOT%\.venv\Scripts\python.exe" goto :venv_ready

:: 2. Check py launcher for Python 3.11+
where py >nul 2>&1
if errorlevel 1 goto :try_python
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 goto :try_python
set "PY_CMD=py -3"
goto :create_venv

:try_python
where python >nul 2>&1
if errorlevel 1 goto :no_python
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 goto :no_python
set "PY_CMD=python"
goto :create_venv

:no_python
echo.
echo [ОШИБКА] Не найден Python 3.11 или новее в PATH.
echo Установи Python 3.11+ с https://www.python.org/downloads/
echo При установке обязательно поставь галочку "Add python.exe to PATH",
echo затем снова запусти scripts\setup.bat.
echo [ERROR] Python 3.11+ not found in PATH. >> "%LOG_FILE%"
pause
popd
exit /b 1

:create_venv
echo [StudyHub] Найден Python: %PY_CMD%
echo [StudyHub] Создаю виртуальное окружение .venv ...
%PY_CMD% -m venv "%ROOT%\.venv" >> "%LOG_FILE%" 2>&1
if errorlevel 1 goto :venv_failed
goto :venv_ready

:venv_failed
echo.
echo [ОШИБКА] Не удалось создать виртуальное окружение .venv.
echo Подробности смотри в файле: %LOG_FILE%
pause
popd
exit /b 1

:venv_ready
echo [StudyHub] Устанавливаю / обновляю зависимости (лог: state\setup.log)...
"%ROOT%\.venv\Scripts\python.exe" -m pip install --upgrade pip >> "%LOG_FILE%" 2>&1
"%ROOT%\.venv\Scripts\python.exe" -m pip install -e "%ROOT%" >> "%LOG_FILE%" 2>&1
if errorlevel 1 goto :pip_failed
goto :create_shortcut

:pip_failed
echo.
echo [ОШИБКА] Не удалось установить зависимости (pip install).
echo Проверь подключение к интернету и закрой StudyHub, если он запущен.
echo Подробности смотри в файле: %LOG_FILE%
pause
popd
exit /b 1

:create_shortcut
echo [StudyHub] Создаю ярлык StudyHub.lnk ...
set "STUDYHUB_ROOT=%ROOT%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$r = $env:STUDYHUB_ROOT; $ws = New-Object -ComObject WScript.Shell; $lnk = $ws.CreateShortcut((Join-Path $r 'StudyHub.lnk')); $lnk.TargetPath = (Join-Path $r '.venv\Scripts\pythonw.exe'); $lnk.Arguments = '-m studyhub ui'; $lnk.WorkingDirectory = $r; $lnk.Description = 'StudyHub Desktop Control Panel'; $lnk.Save()" >> "%LOG_FILE%" 2>&1
if errorlevel 1 echo [ПРЕДУПРЕЖДЕНИЕ] Не удалось создать ярлык StudyHub.lnk (см. state\setup.log).

echo [StudyHub] Проверяю запуск графической панели...
"%ROOT%\.venv\Scripts\python.exe" -c "import studyhub.ui.app" >> "%LOG_FILE%" 2>&1
if errorlevel 1 goto :gui_failed

echo [StudyHub] Запускаю StudyHub...
start "" "%ROOT%\.venv\Scripts\pythonw.exe" -m studyhub ui
if errorlevel 1 goto :gui_failed

popd
endlocal
exit /b 0

:gui_failed
echo.
echo [ОШИБКА] Не удалось запустить графическую панель StudyHub.
echo Подробности смотри в файле: %LOG_FILE%
pause
popd
exit /b 1

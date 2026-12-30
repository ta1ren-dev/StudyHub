@echo off
chcp 65001 >nul
setlocal EnableExtensions

:: ==============================================================================
:: StudyHub - 1-Click Windows 10 / 11 Setup and GUI Launcher
:: Safely bypasses Windows 11 Microsoft Store python.exe App Execution Aliases,
:: checks Python 3.11+ & tkinter, creates .venv, installs StudyHub, creates
:: StudyHub.lnk, and launches the native desktop GUI via pythonw.exe.
:: ==============================================================================

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

pushd "%~dp0.."
set "ROOT=%CD%"
set "LOG_FILE=%ROOT%\state\setup.log"

if not exist "%ROOT%\state" mkdir "%ROOT%\state"
echo [StudyHub] Папка проекта: %ROOT%
echo === StudyHub setup log (%DATE% %TIME%) === > "%LOG_FILE%"

set "PY_EXE="
set "PY_ARGS="

:: 1. Prefer existing .venv if already created and healthy
if exist "%ROOT%\.venv\Scripts\python.exe" (
    "%ROOT%\.venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
    if not errorlevel 1 goto :venv_ready
)

:: 2. Prefer Windows Python Launcher (py.exe never hits Microsoft Store aliases)
where py >nul 2>&1
if errorlevel 1 goto :try_where_python
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 goto :try_where_python
set "PY_EXE=py"
set "PY_ARGS=-3"
goto :check_tk

:try_where_python
:: 3. Iterate every python.exe in PATH, explicitly skipping Windows 11 Store stubs
for /f "delims=" %%P in ('where python 2^>nul') do (
    echo "%%P" | findstr /I /C:"\Microsoft\WindowsApps\" >nul
    if errorlevel 1 (
        "%%P" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
        if not errorlevel 1 (
            set "PY_EXE=%%P"
            set "PY_ARGS="
            goto :check_tk
        )
    )
)

:: 4. Fallback scan standard Windows install directories if PATH was not updated
for %%D in ("%LOCALAPPDATA%\Programs\Python" "%ProgramFiles%" "%ProgramFiles(x86)%") do (
    if exist "%%~D" (
        for /d %%V in ("%%~D\Python3*") do (
            if exist "%%~V\python.exe" (
                "%%~V\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
                if not errorlevel 1 (
                    set "PY_EXE=%%~V\python.exe"
                    set "PY_ARGS="
                    goto :check_tk
                )
            )
        )
    )
)

:no_python
echo.
echo [ОШИБКА] Не найден Python 3.11 или новее.
echo.
echo Как исправить:
echo   1. Установи Python 3.11+ с https://www.python.org/downloads/
echo   2. При установке обязательно поставь галочку "Add python.exe to PATH".
echo   3. На Windows 11 при конфликте с Microsoft Store отключи заглушки python.exe
echo      в «Параметры -> Приложения -> Дополнительные параметры -> Псевдонимы выполнения приложений».
echo   4. После установки снова запусти scripts\setup.bat.
echo [ERROR] Python 3.11+ not found (WindowsApps Store alias skipped). >> "%LOG_FILE%"
pause
popd
endlocal
exit /b 1

:check_tk
echo [StudyHub] Найден Python: %PY_EXE% %PY_ARGS%
"%PY_EXE%" %PY_ARGS% -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo.
    echo [ОШИБКА] В найденном Python отсутствует модуль tkinter ^(tcl/tk^).
    echo Запусти установщик Python -> Modify -> отметь "tcl/tk and IDLE", затем повтори scripts\setup.bat.
    echo [ERROR] tkinter module missing in %PY_EXE% %PY_ARGS%. >> "%LOG_FILE%"
    pause
    popd
    endlocal
    exit /b 1
)

echo [StudyHub] Создаю виртуальное окружение .venv ...
"%PY_EXE%" %PY_ARGS% -m venv "%ROOT%\.venv" >> "%LOG_FILE%" 2>&1
if errorlevel 1 goto :venv_failed
goto :venv_ready

:venv_failed
echo.
echo [ОШИБКА] Не удалось создать виртуальное окружение .venv.
echo Подробности смотри в файле: %LOG_FILE%
pause
popd
endlocal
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
endlocal
exit /b 1

:create_shortcut
echo [StudyHub] Создаю ярлык StudyHub.lnk ...
set "STUDYHUB_ROOT=%ROOT%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$r = $env:STUDYHUB_ROOT; $ws = New-Object -ComObject WScript.Shell; $lnk = $ws.CreateShortcut((Join-Path $r 'StudyHub.lnk')); $lnk.TargetPath = (Join-Path $r '.venv\Scripts\pythonw.exe'); $lnk.Arguments = '-m studyhub ui'; $lnk.WorkingDirectory = $r; $lnk.Description = 'StudyHub Desktop Control Panel'; $lnk.Save()" >> "%LOG_FILE%" 2>&1
if errorlevel 1 echo [ПРЕДУПРЕЖДЕНИЕ] Не удалось создать ярлык StudyHub.lnk (см. state\setup.log).

echo [StudyHub] Проверяю запуск графической панели...
"%ROOT%\.venv\Scripts\python.exe" -c "import tkinter, studyhub.ui.app" >> "%LOG_FILE%" 2>&1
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
endlocal
exit /b 1

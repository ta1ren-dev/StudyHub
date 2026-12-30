#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# StudyHub — 1-Click macOS Setup & GUI Launcher (Apple Silicon & Intel)
# Double-click from Finder (Right-click -> Open on first run if Gatekeeper asks)
# or run via Terminal: bash scripts/setup.command
# ==============================================================================

cd "$(dirname "$0")/.."
ROOT_DIR="$(pwd)"

mkdir -p "$ROOT_DIR/state"
LOG_FILE="$ROOT_DIR/state/setup.log"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

echo "[StudyHub] Папка проекта: $ROOT_DIR"
printf '=== StudyHub macOS setup log (%s) ===\n' "$(date)" > "$LOG_FILE"

pause_on_error() {
    if [[ -t 0 ]]; then
        echo ""
        read -r -p "Нажми Enter, чтобы закрыть окно..." _ || true
    fi
}

has_python_311() {
    "$1" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1
}

has_valid_python_tk() {
    "$1" -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 11) and float(tkinter.TkVersion) >= 8.6 else 1)" >/dev/null 2>&1
}

VENV_PY="$ROOT_DIR/.venv/bin/python"
NEED_VENV=1

if [[ -x "$VENV_PY" ]] && has_valid_python_tk "$VENV_PY"; then
    NEED_VENV=0
    echo "[StudyHub] Использую существующее окружение: $VENV_PY"
fi

if [[ "$NEED_VENV" -eq 1 ]]; then
    CANDIDATES=(
        "/opt/homebrew/bin/python3"
        "/opt/homebrew/bin/python3.14"
        "/opt/homebrew/bin/python3.13"
        "/opt/homebrew/bin/python3.12"
        "/opt/homebrew/bin/python3.11"
        "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
        "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3"
        "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
        "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3"
        "/usr/local/bin/python3"
    )
    if command -v python3 >/dev/null 2>&1; then
        CANDIDATES+=("$(command -v python3)")
    fi

    PY_BIN=""
    FOUND_311_NO_TK=""

    for cand in "${CANDIDATES[@]}"; do
        if [[ -x "$cand" ]]; then
            if has_valid_python_tk "$cand"; then
                PY_BIN="$cand"
                break
            elif [[ -z "$FOUND_311_NO_TK" ]] && has_python_311 "$cand"; then
                FOUND_311_NO_TK="$cand"
            fi
        fi
    done

    if [[ -z "$PY_BIN" ]]; then
        echo ""
        if [[ -n "$FOUND_311_NO_TK" ]]; then
            echo "[ОШИБКА] Найден Python ($FOUND_311_NO_TK), но отсутствует tkinter или версия Tk < 8.6 (старый Apple Tk 8.5 несовместим с GUI)."
            echo ""
            echo "Как исправить:"
            echo "  • Homebrew:  brew install python-tk"
            echo "               (для конкретной версии, например: brew install python-tk@3.12)"
            echo "  • Либо установи официальный пакет с https://www.python.org/downloads/macos/ (включает Tk 8.6+)."
            echo "[ERROR] Python 3.11+ found at $FOUND_311_NO_TK, but Tk >= 8.6 is unavailable." >> "$LOG_FILE"
        else
            echo "[ОШИБКА] Не найден Python 3.11+ с поддержкой Tk >= 8.6."
            echo ""
            echo "Как исправить:"
            echo "  • Homebrew:  brew install python@3.12 python-tk@3.12"
            echo "  • Либо установи официальный пакет с https://www.python.org/downloads/macos/"
            echo "[ERROR] Python 3.11+ with Tk >= 8.6 not found." >> "$LOG_FILE"
        fi
        pause_on_error
        exit 1
    fi

    TK_VER="$("$PY_BIN" -c "import tkinter; print(tkinter.TkVersion)")"
    echo "[StudyHub] Найден Python: $PY_BIN ($("$PY_BIN" --version 2>&1), Tk $TK_VER)"
    echo "[StudyHub] Создаю виртуальное окружение .venv ..."
    if ! "$PY_BIN" -m venv --clear "$ROOT_DIR/.venv" >> "$LOG_FILE" 2>&1; then
        echo ""
        echo "[ОШИБКА] Не удалось создать .venv. Подробности: $LOG_FILE"
        pause_on_error
        exit 1
    fi
fi

echo "[StudyHub] Устанавливаю / обновляю зависимости (лог: state/setup.log)..."
"$VENV_PY" -m pip install --upgrade pip >> "$LOG_FILE" 2>&1 || true
if ! "$VENV_PY" -m pip install -e "$ROOT_DIR" >> "$LOG_FILE" 2>&1; then
    echo ""
    echo "[ОШИБКА] Не удалось установить зависимости (pip install)."
    echo "Проверь подключение к интернету. Подробности: $LOG_FILE"
    pause_on_error
    exit 1
fi

LAUNCHER="$ROOT_DIR/StudyHub.command"
cat > "$LAUNCHER" <<'EOF'
#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
nohup "./.venv/bin/python" -m studyhub ui >/dev/null 2>&1 &
EOF
chmod +x "$LAUNCHER"
echo "[StudyHub] Создан лаунчер: $LAUNCHER"

echo "[StudyHub] Проверяю запуск графической панели..."
if ! "$VENV_PY" -c "import tkinter, studyhub.ui.app; assert float(tkinter.TkVersion) >= 8.6" >> "$LOG_FILE" 2>&1; then
    echo ""
    echo "[ОШИБКА] Не удалось запустить графическую панель StudyHub (проверь Tk >= 8.6)."
    echo "Подробности: $LOG_FILE"
    pause_on_error
    exit 1
fi

echo "[StudyHub] Запускаю StudyHub..."
nohup "$VENV_PY" -m studyhub ui >/dev/null 2>&1 &
echo "[StudyHub] Готово! Панель управления запущена (в дальнейшем открывай StudyHub.command)."

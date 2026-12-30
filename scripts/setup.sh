#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# StudyHub — 1-Click Linux Setup & Desktop GUI Launcher
# Checks Python 3.11+, venv, and tkinter; creates .venv; installs StudyHub;
# generates StudyHub.desktop; and launches the desktop GUI in the background.
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

mkdir -p "$ROOT_DIR/state"
LOG_FILE="$ROOT_DIR/state/setup.log"

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

echo "[StudyHub] Папка проекта: $ROOT_DIR"
printf '=== StudyHub Linux setup log (%s) ===\n' "$(date -Is 2>/dev/null || date)" > "$LOG_FILE"

print_distro_hints() {
    echo "Установи необходимые системные пакеты для своего дистрибутива:"
    echo "  • Ubuntu / Debian:  sudo apt update && sudo apt install -y python3 python3-venv python3-tk libnotify-bin"
    echo "  • Arch Linux:       sudo pacman -S --needed python tk libnotify"
    echo "  • Fedora:           sudo dnf install -y python3 python3-tkinter libnotify"
}

is_python_311() {
    "$1" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1
}

VENV_PY="$ROOT_DIR/.venv/bin/python"
NEED_VENV=1

if [[ -x "$VENV_PY" ]] && is_python_311 "$VENV_PY"; then
    if "$VENV_PY" -c "import tkinter" >/dev/null 2>&1; then
        NEED_VENV=0
        echo "[StudyHub] Использую существующее окружение: $VENV_PY"
    else
        echo "[StudyHub] Существующее .venv не видит tkinter — проверяю системный Python..."
    fi
fi

if [[ "$NEED_VENV" -eq 1 ]]; then
    PY_BIN=""
    for cand in python3 python3.14 python3.13 python3.12 python3.11 python; do
        if command -v "$cand" >/dev/null 2>&1; then
            cand_path="$(command -v "$cand")"
            if is_python_311 "$cand_path"; then
                PY_BIN="$cand_path"
                break
            fi
        fi
    done

    if [[ -z "$PY_BIN" ]]; then
        echo ""
        echo "[ОШИБКА] Не найден Python 3.11 или новее."
        print_distro_hints
        echo "[ERROR] Python 3.11+ not found." >> "$LOG_FILE"
        exit 1
    fi

    echo "[StudyHub] Найден Python: $PY_BIN ($("$PY_BIN" --version 2>&1))"

    if ! "$PY_BIN" -c "import venv, ensurepip" >/dev/null 2>&1; then
        echo ""
        echo "[ОШИБКА] Отсутствует модуль venv / ensurepip для $PY_BIN."
        print_distro_hints
        echo "[ERROR] venv/ensurepip missing for $PY_BIN." >> "$LOG_FILE"
        exit 1
    fi

    if ! "$PY_BIN" -c "import tkinter" >/dev/null 2>&1; then
        echo ""
        echo "[ОШИБКА] Отсутствует модуль tkinter (нужен для графической панели StudyHub)."
        echo "Установи Tk для своего дистрибутива:"
        echo "  • Ubuntu / Debian:  sudo apt install -y python3-tk"
        echo "  • Arch Linux:       sudo pacman -S tk"
        echo "  • Fedora:           sudo dnf install -y python3-tkinter"
        echo "[ERROR] tkinter missing for $PY_BIN." >> "$LOG_FILE"
        exit 1
    fi

    echo "[StudyHub] Создаю виртуальное окружение .venv ..."
    if ! "$PY_BIN" -m venv --clear "$ROOT_DIR/.venv" >> "$LOG_FILE" 2>&1; then
        echo ""
        echo "[ОШИБКА] Не удалось создать .venv. Подробности: $LOG_FILE"
        exit 1
    fi
fi

echo "[StudyHub] Устанавливаю / обновляю зависимости (лог: state/setup.log)..."
"$VENV_PY" -m pip install --upgrade pip >> "$LOG_FILE" 2>&1 || true
if ! "$VENV_PY" -m pip install -e "$ROOT_DIR" >> "$LOG_FILE" 2>&1; then
    echo ""
    echo "[ОШИБКА] Не удалось установить зависимости (pip install)."
    echo "Проверь подключение к интернету. Подробности: $LOG_FILE"
    exit 1
fi

# Generate StudyHub.desktop launcher with safe quoting for spaces in Exec=
EXEC_PY_ESCAPED="${VENV_PY//\\/\\\\}"
EXEC_PY_ESCAPED="${EXEC_PY_ESCAPED//\"/\\\"}"
DESKTOP_FILE="$ROOT_DIR/StudyHub.desktop"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=StudyHub
Comment=StudyHub Desktop Control Panel
Exec="$EXEC_PY_ESCAPED" -m studyhub ui
Path=$ROOT_DIR
Terminal=false
Categories=Education;Utility;
EOF
chmod +x "$DESKTOP_FILE"
echo "[StudyHub] Создан лаунчер: $DESKTOP_FILE"

APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
if [[ -t 0 ]]; then
    read -r -p "Скопировать ярлык в меню приложений ($APPS_DIR/studyhub.desktop)? [y/N]: " ans || ans=""
    case "${ans,,}" in
        y|yes|д|да)
            mkdir -p "$APPS_DIR"
            cp "$DESKTOP_FILE" "$APPS_DIR/studyhub.desktop"
            chmod +x "$APPS_DIR/studyhub.desktop"
            echo "[StudyHub] Ярлык добавлен в меню приложений: $APPS_DIR/studyhub.desktop"
            ;;
    esac
else
    echo "[StudyHub] Подсказка: для добавления в меню приложений выполни:"
    echo "  mkdir -p \"$APPS_DIR\" && cp \"$DESKTOP_FILE\" \"$APPS_DIR/studyhub.desktop\""
fi

if ! command -v notify-send >/dev/null 2>&1; then
    echo "[ПРЕДУПРЕЖДЕНИЕ] Утилита notify-send не найдена — для системных уведомлений Linux установи libnotify (libnotify-bin / libnotify)."
fi

echo "[StudyHub] Проверяю запуск графической панели..."
if ! "$VENV_PY" -c "import tkinter, studyhub.ui.app" >> "$LOG_FILE" 2>&1; then
    echo ""
    echo "[ОШИБКА] Не удалось импортировать графическую панель StudyHub."
    echo "Подробности: $LOG_FILE"
    exit 1
fi

echo "[StudyHub] Запускаю StudyHub в фоне..."
nohup "$VENV_PY" -m studyhub ui >/dev/null 2>&1 &
echo "[StudyHub] Готово! Панель управления запущена."

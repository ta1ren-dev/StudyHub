"""Cross-platform desktop GUI for StudyHub (`customtkinter`, dark theme, 7 clean tabs)."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox
from typing import Any

import customtkinter as ctk
import yaml

from studyhub import __version__
from studyhub.config import (
    DEFAULT_GITHUB_REPO,
    DEFAULT_PE_FEED_URL,
    StudyHubPaths,
    load_settings,
)
from studyhub.deadlines import add_custom_deadline
from studyhub.logging_setup import redact_text, register_secrets
from studyhub.monitor.state import (
    MonitorLock,
    MonitorLockError,
    load_monitor_state,
    save_monitor_state,
)
from studyhub.moodle import MoodleClient, MoodleCourse
from studyhub.schedule import (
    ScheduleFetchError,
    count_semester_visits,
    count_weekly_visits,
    fetch_pe_feed_from_url,
    load_pe_tracker,
    log_pe_visit,
    set_pe_semester_offset,
    sync_schedule,
)
from studyhub.scheduler import (
    get_scheduler_display_name,
    install_background_tasks,
    uninstall_background_tasks,
)
from studyhub.ui.helpers import (
    LLM_PRESETS,
    DiagnosticItem,
    InTimeGroupMatch,
    decode_moodle_launch_token,
    detect_available_llm_clis,
    detect_telegram_chat_id,
    ensure_onboarding_files,
    format_command_timeout_message,
    format_missing_tkinter_message,
    is_background_tasks_active,
    match_llm_preset,
    merge_write_env_file,
    read_env_file,
    reset_for_new_semester,
    resolve_clipboard_action,
    run_diagnostics,
    run_hidden_command,
    save_app_config,
    search_intime_group,
    validate_pe_settings,
)
from studyhub.updater import apply_github_update, check_github_update

_STATUS_COLORS: dict[str, str] = {
    "ok": "#22C55E",
    "warn": "#F59E0B",
    "error": "#EF4444",
    "disabled": "#64748B",
}

_PE_SOURCE_LABEL_TO_MODE: dict[str, str] = {
    "Общий фид (без ключа VK)": "feed",
    "Авто": "auto",
    "Напрямую из VK": "vk",
}
_PE_MODE_TO_SOURCE_LABEL: dict[str, str] = {
    v: k for k, v in _PE_SOURCE_LABEL_TO_MODE.items()
}

_TG_CONN_MODES: tuple[str, ...] = (
    "Напрямую",
    "HTTP / SOCKS5 прокси",
    "Cloudflare Worker",
)


def _set_entry(entry: ctk.CTkEntry, value: Any) -> None:
    """Safely populate CTkEntry without breaking placeholder_text when value is empty."""
    text = "" if value is None else str(value)
    current = entry.get()
    if current:
        entry.delete(0, "end")
    if text:
        entry.insert(0, text)
    elif current and hasattr(entry, "_activate_placeholder"):
        with contextlib.suppress(Exception):
            entry._activate_placeholder()


class StudyHubApp(ctk.CTk):
    """Main 7-tab StudyHub desktop control panel (Windows, Linux, macOS)."""

    def __init__(self, root_dir: Path) -> None:
        super().__init__()
        self.root_dir = root_dir.resolve()
        self.paths = StudyHubPaths.from_root(self.root_dir)

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title(f"StudyHub v{__version__}")
        self.geometry("1040x720")
        self.minsize(900, 620)

        created = ensure_onboarding_files(self.root_dir)
        self._raw_config: dict[str, Any] = self._read_raw_config()
        self._env_values: dict[str, str] = read_env_file(self.paths.env_file)
        register_secrets(v for v in self._env_values.values() if v)

        # Internal non-displayed IDs & dynamic row lists
        self._resolved_group_id: str = ""
        self._resolved_group_name: str = ""
        self._loaded_group_name: str = ""
        self._diag_generation: int = 0
        self._busy_lock = threading.Lock()
        self._busy_keys: set[str] = set()
        self._diag_labels: dict[str, tuple[ctk.CTkLabel, ctk.CTkLabel]] = {}
        self._subgroup_rows: list[tuple[ctk.CTkFrame, ctk.CTkEntry, ctk.CTkEntry]] = []
        self._quiet_rows: list[tuple[ctk.CTkFrame, ctk.CTkEntry, ctk.CTkEntry]] = []
        self._moodle_courses: list[MoodleCourse] = []
        self._preserved_aliases: dict[str, str | int] = {}
        self._course_widgets: list[
            tuple[MoodleCourse, ctk.CTkFrame, tk.BooleanVar, ctk.CTkEntry]
        ] = []
        self._bg_switch_updating = False
        self._initial_paused_value = False
        self._initial_auto_vac = False
        self._show_custom_feed_url = False

        self._install_clipboard_bindings()
        self._build_layout()
        self._populate_all_fields()
        self._refresh_pe_counter()

        if created:
            self.log_line(f"Созданы файлы из шаблонов: {', '.join(created)}")
        self._start_diagnostics_async()
        self._detect_llms_async()
        self._sync_bg_switch_async()

    # ------------------------------------------------------------------
    # Universal Russian-Layout Ctrl+V/C/X/A + Right-Click Context Menu
    # ------------------------------------------------------------------

    def _install_clipboard_bindings(self) -> None:
        self._ctx_menu = tk.Menu(
            self,
            tearoff=0,
            bg="#1E293B",
            fg="#F8FAFC",
            activebackground="#2563EB",
            activeforeground="#FFFFFF",
            bd=0,
        )
        self._ctx_target: tk.Widget | None = None
        self._ctx_menu.add_command(label="Вставить", command=lambda: self._do_clip("<<Paste>>"))
        self._ctx_menu.add_command(label="Копировать", command=lambda: self._do_clip("<<Copy>>"))
        self._ctx_menu.add_command(label="Вырезать", command=lambda: self._do_clip("<<Cut>>"))
        self._ctx_menu.add_separator()
        self._ctx_menu.add_command(label="Выделить всё", command=self._do_select_all)

        if sys.platform == "darwin":
            self.bind_all("<Command-KeyPress>", self._on_ctrl_keypress, add="+")
            self.bind_all("<Button-2>", self._on_right_click, add="+")
            self.bind_all("<Control-Button-1>", self._on_right_click, add="+")
        else:
            self.bind_all("<Control-KeyPress>", self._on_ctrl_keypress, add="+")
            self.bind_all("<Button-3>", self._on_right_click, add="+")

    def _do_clip(self, event_name: str) -> None:
        w = self._ctx_target or self.focus_get()
        if w is not None:
            with contextlib.suppress(Exception):
                w.event_generate(event_name)

    def _do_select_all(self) -> None:
        w = self._ctx_target or self.focus_get()
        if isinstance(w, tk.Entry):
            w.select_range(0, "end")
            w.icursor("end")
        elif isinstance(w, tk.Text):
            w.tag_add("sel", "1.0", "end")

    def _on_ctrl_keypress(self, event: tk.Event[Any]) -> str | None:
        widget = event.widget
        if not isinstance(widget, (tk.Entry, tk.Text)):
            return None
        keysym = str(getattr(event, "keysym", "") or "")
        action = resolve_clipboard_action(
            keycode=int(getattr(event, "keycode", 0) or 0),
            keysym=keysym,
        )
        if action in ("paste", "copy", "cut") and keysym.strip().lower() in ("v", "c", "x"):
            return None
        if action == "paste":
            widget.event_generate("<<Paste>>")
            return "break"
        if action == "copy":
            widget.event_generate("<<Copy>>")
            return "break"
        if action == "cut":
            widget.event_generate("<<Cut>>")
            return "break"
        if action == "select_all":
            if isinstance(widget, tk.Entry):
                widget.select_range(0, "end")
                widget.icursor("end")
            else:
                widget.tag_add("sel", "1.0", "end")
            return "break"
        return None

    def _on_right_click(self, event: tk.Event[Any]) -> None:
        widget = event.widget
        if isinstance(widget, (tk.Entry, tk.Text)):
            self._ctx_target = widget
            widget.focus_set()
            with contextlib.suppress(Exception):
                self._ctx_menu.tk_popup(event.x_root, event.y_root)

    # ------------------------------------------------------------------
    # Config & Logging Helpers
    # ------------------------------------------------------------------

    def _read_raw_config(self) -> dict[str, Any]:
        if self.paths.config_file.is_file():
            loaded = yaml.safe_load(self.paths.config_file.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                return loaded
        return {}

    def _reload_state(self) -> None:
        self._raw_config = self._read_raw_config()
        self._env_values = read_env_file(self.paths.env_file)
        register_secrets(v for v in self._env_values.values() if v)

    def log_line(self, text: str) -> None:
        safe = redact_text(text)
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {safe}\n"

        def _append() -> None:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line)
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        self.after(0, _append)

    def _run_bg(
        self,
        label: str,
        fn: Any,
        *,
        lock_key: str | None = None,
        show_error_dialog: bool = True,
    ) -> None:
        if lock_key is not None:
            with self._busy_lock:
                if lock_key in self._busy_keys:
                    self._set_status_banner(f"⏳ Уже выполняется: {label}…", color="#FBBF24")
                    return
                self._busy_keys.add(lock_key)

        def _worker() -> None:
            self.log_line(f"▶ {label}...")
            try:
                fn()
            except subprocess.TimeoutExpired as exc:
                err_txt = format_command_timeout_message(exc.timeout, action_label=label)
                self.log_line(f"❌ {label}: {err_txt}")
                self._set_status_banner(f"❌ Таймаут: {label}", color="#F87171")
                if show_error_dialog:
                    self.after(0, lambda t=label, m=err_txt: messagebox.showerror(t, m))
            except Exception as exc:
                err_txt = redact_text(str(exc))
                self.log_line(f"❌ {label}: {err_txt}")
                self._set_status_banner(f"❌ {label}: {err_txt[:90]}", color="#F87171")
                if show_error_dialog:
                    self.after(0, lambda t=label, m=err_txt: messagebox.showerror(t, m))
            finally:
                if lock_key is not None:
                    with self._busy_lock:
                        self._busy_keys.discard(lock_key)

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Main 7-Tab Window Layout + Hideable Bottom Log
    # ------------------------------------------------------------------

    def _build_layout(self) -> None:
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0)
        self.grid_columnconfigure(0, weight=1)

        self.tabs = ctk.CTkTabview(self)
        self.tabs.grid(row=0, column=0, padx=12, pady=(10, 8), sticky="nsew")

        self.tab_status = self.tabs.add("Статус")
        self.tab_secrets = self.tabs.add("Секреты")
        self.tab_general = self.tabs.add("Общее")
        self.tab_schedule = self.tabs.add("Расписание")
        self.tab_pe = self.tabs.add("Физ-ра")
        self.tab_moodle = self.tabs.add("Moodle")
        self.tab_other = self.tabs.add("Другое")

        self._build_status_tab()
        self._build_secrets_tab()
        self._build_general_tab()
        self._build_schedule_tab()
        self._build_pe_tab()
        self._build_moodle_tab()
        self._build_other_tab()

        # Hideable bottom log panel (hidden by default; toggled in "Другое")
        self.log_frame = ctk.CTkFrame(self)
        self.log_frame.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(self.log_frame, fg_color="transparent")
        hdr.grid(row=0, column=0, padx=8, pady=(4, 0), sticky="ew")
        ctk.CTkLabel(
            hdr, text="Журнал операций", font=ctk.CTkFont(size=12, weight="bold")
        ).pack(side="left")
        ctk.CTkButton(hdr, text="Очистить", width=80, height=24, command=self._clear_log).pack(
            side="right"
        )

        self.log_box = ctk.CTkTextbox(self.log_frame, height=130, state="disabled")
        self.log_box.grid(row=1, column=0, padx=8, pady=(4, 8), sticky="ew")

    def _toggle_log_panel(self) -> None:
        if self.v_show_log.get():
            self.log_frame.grid(row=1, column=0, padx=12, pady=(0, 10), sticky="ew")
        else:
            self.log_frame.grid_forget()

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    # ------------------------------------------------------------------
    # Tab 1: Статус (Quick daily actions + Diagnostics only)
    # ------------------------------------------------------------------

    def _build_status_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_status)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        qa_card = ctk.CTkFrame(scroll)
        qa_card.pack(fill="x", padx=6, pady=(4, 10))

        self.pe_counter_lbl = ctk.CTkLabel(
            qa_card,
            text="Физ-ра: загрузка…",
            text_color="#6EE7B7",
            font=ctk.CTkFont(size=15, weight="bold"),
        )
        self.pe_counter_lbl.pack(anchor="w", padx=14, pady=(12, 8))

        qa_row1 = ctk.CTkFrame(qa_card, fg_color="transparent")
        qa_row1.pack(fill="x", padx=14, pady=(0, 8))
        ctk.CTkButton(
            qa_row1,
            text="🏃 Я сходил на физру",
            fg_color="#059669",
            hover_color="#047857",
            command=self._action_pe_log,
        ).pack(side="left", padx=(0, 10))
        ctk.CTkButton(
            qa_row1,
            text="📅 Отправить сетку в Telegram",
            command=self._action_send_schedule,
        ).pack(side="left", padx=(0, 10))
        ctk.CTkButton(
            qa_row1,
            text="☀ Отправить сводку",
            command=self._action_force_digest,
        ).pack(side="left", padx=(0, 10))
        ctk.CTkButton(
            qa_row1,
            text="➕ Добавить дедлайн",
            command=self._open_add_deadline_dialog,
        ).pack(side="left")

        self.status_banner_lbl = ctk.CTkLabel(
            qa_card, text="", text_color="#94A3B8", font=ctk.CTkFont(size=12)
        )
        self.status_banner_lbl.pack(anchor="w", padx=14, pady=(0, 10))

        # Diagnostics card
        diag_card = ctk.CTkFrame(scroll)
        diag_card.pack(fill="x", padx=6, pady=6)
        diag_hdr = ctk.CTkFrame(diag_card, fg_color="transparent")
        diag_hdr.pack(fill="x", padx=14, pady=(12, 8))
        ctk.CTkLabel(
            diag_hdr, text="Диагностика системы", font=ctk.CTkFont(size=16, weight="bold")
        ).pack(side="left")
        ctk.CTkButton(
            diag_hdr, text="Обновить", width=120, command=self._start_diagnostics_async
        ).pack(side="right")

        diag_grid = ctk.CTkFrame(diag_card, fg_color="transparent")
        diag_grid.pack(fill="x", padx=14, pady=(0, 14))
        for idx, (key, title) in enumerate(
            [
                ("config", "Настройки"),
                ("moodle", "Moodle"),
                ("intime", "Расписание InTime"),
                ("pe", "Физ-ра"),
                ("telegram", "Telegram"),
                ("llm", "ИИ-агент"),
                ("tasks", "Фоновый режим"),
            ]
        ):
            row_f = ctk.CTkFrame(diag_grid, fg_color="#1E293B")
            row_f.grid(row=idx // 2, column=idx % 2, padx=5, pady=4, sticky="ew")
            diag_grid.grid_columnconfigure(idx % 2, weight=1)
            dot = ctk.CTkLabel(row_f, text="●", text_color="#64748B", width=22)
            dot.pack(side="left", padx=(8, 4), pady=7)
            ctk.CTkLabel(row_f, text=f"{title}:", font=ctk.CTkFont(weight="bold")).pack(
                side="left", padx=(0, 6)
            )
            detail = ctk.CTkLabel(row_f, text="проверка…", text_color="#CBD5E1")
            detail.pack(side="left", padx=(0, 8))
            self._diag_labels[key] = (dot, detail)

    def _set_status_banner(self, text: str, *, color: str = "#6EE7B7") -> None:
        self.after(0, lambda: self.status_banner_lbl.configure(text=text, text_color=color))

    def _refresh_pe_counter(self) -> None:
        def _upd() -> None:
            try:
                bundle = load_settings(root_dir=self.root_dir)
                pe_cfg = bundle.config.pe
                tracker = load_pe_tracker(bundle.paths.pe_tracker_file)
                today = datetime.now(bundle.config.tzinfo).date()
                w_done = count_weekly_visits(tracker, today)
                s_done = count_semester_visits(tracker)
                dept = pe_cfg.department or "Физ-ра"
                state_tag = "" if pe_cfg.enabled else " (выключена)"
                txt = (
                    f"🏃 Физ-ра ({dept}){state_tag}: {w_done}/{pe_cfg.weekly_quota} на неделе "
                    f"· {s_done}/{pe_cfg.semester_target} за семестр"
                )
            except Exception:
                txt = "🏃 Физ-ра: заполните настройки"
            self.pe_counter_lbl.configure(text=txt)

        self.after(0, _upd)

    def _apply_diagnostics(self, results: list[DiagnosticItem], generation: int) -> None:
        if generation != self._diag_generation:
            return
        for item in results:
            pair = self._diag_labels.get(item.key)
            if not pair:
                continue
            dot, detail = pair
            dot.configure(text_color=_STATUS_COLORS.get(item.status, "#64748B"))
            detail.configure(text=item.detail)

    def _start_diagnostics_async(self) -> None:
        self._diag_generation += 1
        gen = self._diag_generation

        def _task() -> None:
            results = run_diagnostics(self.root_dir)
            self.after(0, lambda r=results, g=gen: self._apply_diagnostics(r, g))
            self.log_line("Диагностика обновлена.")

        self._run_bg("Проверка диагностики", _task, show_error_dialog=False)

    def _action_pe_log(self) -> None:
        def _task() -> None:
            bundle = load_settings(root_dir=self.root_dir)
            today = datetime.now(bundle.config.tzinfo).date()
            tracker, rec = log_pe_visit(
                bundle.paths.pe_tracker_file,
                visit_date=today,
                note="Отмечено через GUI",
                tz=bundle.config.tzinfo,
            )
            if bundle.config.pe.enabled and bundle.paths.upstream_schedule_file.is_file():
                with contextlib.suppress(ScheduleFetchError):
                    sync_schedule(bundle, offline=True)
            w_done = count_weekly_visits(tracker, today)
            s_done = count_semester_visits(tracker)
            msg = (
                f"Посещение записано ({rec.date.isoformat()}): "
                f"{w_done}/{bundle.config.pe.weekly_quota} на неделе · "
                f"{s_done}/{bundle.config.pe.semester_target} за семестр."
            )
            self.log_line(f"✅ {msg}")
            self._set_status_banner(f"✓ {msg}")
            self._refresh_pe_counter()
            self.after(0, lambda: _set_entry(self.e_pe_total_visits, str(s_done)))

        self._run_bg("Отметка посещения физры", _task, lock_key="pe_log")

    def _action_send_schedule(self) -> None:
        def _task() -> None:
            code, out = run_hidden_command(
                [sys.executable, "-m", "studyhub", "schedule", "send", "--week"],
                cwd=self.root_dir,
                timeout=60,
                action_label="Отправка сетки в Telegram",
            )
            if code == 0:
                self.log_line(f"✅ {out or 'Сетка отправлена в Telegram.'}")
                self._set_status_banner("✓ Сетка расписания отправлена в Telegram")
            else:
                safe_out = redact_text(out or f"exit={code}")
                self.log_line(f"❌ Ошибка отправки сетки:\n{safe_out}")
                self._set_status_banner(f"Ошибка отправки сетки: {safe_out[:90]}", color="#F87171")
                self.after(
                    0,
                    lambda m=safe_out: messagebox.showerror(
                        "Ошибка отправки сетки", m[:500]
                    ),
                )

        self._run_bg("Отправка сетки в Telegram", _task, lock_key="schedule_send")

    def _action_force_digest(self) -> None:
        def _task() -> None:
            code, out = run_hidden_command(
                [sys.executable, "-m", "studyhub", "digest", "--force"],
                cwd=self.root_dir,
                timeout=60,
                action_label="Отправка утренней сводки",
            )
            if code == 0:
                self.log_line(f"✅ {out or 'Сводка отправлена.'}")
                self._set_status_banner("✓ Утренняя сводка отправлена")
            else:
                safe_out = redact_text(out or f"exit={code}")
                self.log_line(f"❌ Ошибка сводки:\n{safe_out}")
                self._set_status_banner(f"Ошибка сводки: {safe_out[:90]}", color="#F87171")
                self.after(
                    0,
                    lambda m=safe_out: messagebox.showerror("Ошибка сводки", m[:500]),
                )

        self._run_bg("Отправка утренней сводки", _task, lock_key="force_digest")

    def _open_add_deadline_dialog(self) -> None:
        win = ctk.CTkToplevel(self)
        win.title("Новый дедлайн")
        win.geometry("430x340")
        win.grab_set()

        ctk.CTkLabel(win, text="Предмет:").pack(anchor="w", padx=16, pady=(14, 2))
        e_course = ctk.CTkEntry(win, placeholder_text="Например: Базы данных")
        e_course.pack(fill="x", padx=16)

        ctk.CTkLabel(win, text="Задача:").pack(anchor="w", padx=16, pady=(10, 2))
        e_title = ctk.CTkEntry(win, placeholder_text="Например: Сдать лабу №4")
        e_title.pack(fill="x", padx=16)

        row_dt = ctk.CTkFrame(win, fg_color="transparent")
        row_dt.pack(fill="x", padx=16, pady=(10, 2))
        ctk.CTkLabel(row_dt, text="Дата:").pack(side="left")
        e_date = ctk.CTkEntry(row_dt, width=130)
        e_date.insert(0, datetime.now().date().isoformat())
        e_date.pack(side="left", padx=(8, 12))
        ctk.CTkLabel(row_dt, text="Время:").pack(side="left")
        e_time = ctk.CTkEntry(row_dt, width=70)
        e_time.insert(0, "23:59")
        e_time.pack(side="left", padx=(6, 0))

        ctk.CTkLabel(win, text="Примечание (опционально):").pack(anchor="w", padx=16, pady=(10, 2))
        e_note = ctk.CTkEntry(win, placeholder_text="Например: устно на практике")
        e_note.pack(fill="x", padx=16)

        def _submit() -> None:
            course = e_course.get().strip()
            title = e_title.get().strip()
            due_s = e_date.get().strip()
            time_s = e_time.get().strip()
            note = e_note.get().strip()
            if not course or not title or not due_s:
                messagebox.showerror("Ошибка", "Заполни предмет, задачу и дату.", parent=win)
                return
            try:
                bundle = load_settings(root_dir=self.root_dir)
                entry = add_custom_deadline(
                    bundle.paths.deadline_overrides_file,
                    course=course,
                    title=title,
                    due_str=due_s,
                    due_time=time_s or "23:59",
                    note=note,
                    tz=bundle.config.tzinfo,
                )
                self.log_line(
                    f"✅ Дедлайн [{entry.id}] {entry.due_iso[:16]} | {entry.course}: {entry.title}"
                )
                self._set_status_banner(f"✓ Дедлайн добавлен: {entry.course} — {entry.title}")
                win.destroy()
            except Exception as exc:
                messagebox.showerror("Ошибка", str(exc), parent=win)

        ctk.CTkButton(win, text="Сохранить", command=_submit).pack(pady=16)

    # ------------------------------------------------------------------
    # Tab 2: Секреты (Clean UX, Auto Chat ID, 3 Telegram Proxy Modes)
    # ------------------------------------------------------------------

    def _build_secrets_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_secrets)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        self._secret_entries: dict[str, ctk.CTkEntry] = {}

        def _add_secret_row(
            parent: ctk.CTkBaseClass,
            key: str,
            label: str,
            *,
            placeholder: str = "",
            extra_btn: tuple[str, Any] | None = None,
        ) -> ctk.CTkEntry:
            block = ctk.CTkFrame(parent, fg_color="transparent")
            block.pack(fill="x", padx=10, pady=6)
            ctk.CTkLabel(block, text=label, font=ctk.CTkFont(weight="bold")).pack(anchor="w")
            inner = ctk.CTkFrame(block, fg_color="transparent")
            inner.pack(fill="x", pady=(3, 0))
            entry = ctk.CTkEntry(inner, show="•", placeholder_text=placeholder)
            entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

            show_var = tk.BooleanVar(value=False)

            def _toggle() -> None:
                entry.configure(show="" if show_var.get() else "•")

            if extra_btn is not None:
                btn_text, btn_cmd = extra_btn
                ctk.CTkButton(inner, text=btn_text, width=130, command=btn_cmd).pack(
                    side="right", padx=(6, 0)
                )

            ctk.CTkCheckBox(
                inner, text="Показать", variable=show_var, width=85, command=_toggle
            ).pack(side="right")
            self._secret_entries[key] = entry
            return entry

        # Moodle Token + compact decoder right below it
        _add_secret_row(scroll, "MOODLE_TOKEN", "Токен Moodle")
        dec_row = ctk.CTkFrame(scroll, fg_color="transparent")
        dec_row.pack(fill="x", padx=10, pady=(0, 8))
        self.e_moodle_raw = ctk.CTkEntry(
            dec_row, placeholder_text="Вставь ссылку moodlemobile://token=... для расшифровки"
        )
        self.e_moodle_raw.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(
            dec_row, text="Расшифровать", width=130, command=self._decode_moodle_btn
        ).pack(side="right")

        # Telegram Bot Token + Auto Chat ID finder
        _add_secret_row(scroll, "TELEGRAM_BOT_TOKEN", "Токен ТГ бота")
        _add_secret_row(
            scroll,
            "TELEGRAM_CHAT_ID",
            "Chat ID в Telegram",
            extra_btn=("Определить", self._action_detect_chat_id),
        )
        self.chat_id_hint_lbl = ctk.CTkLabel(
            scroll, text="", text_color="#6EE7B7", font=ctk.CTkFont(size=12)
        )
        self.chat_id_hint_lbl.pack(anchor="w", padx=12)

        # Telegram Proxy / Connection card (Optional - if TG doesn't connect)
        proxy_card = ctk.CTkFrame(scroll)
        proxy_card.pack(fill="x", padx=10, pady=(8, 8))
        ctk.CTkLabel(
            proxy_card,
            text="Прокси для Telegram (опционально — если не подключается ТГ)",
            font=ctk.CTkFont(weight="bold"),
        ).pack(anchor="w", padx=10, pady=(8, 4))

        self.seg_tg_mode = ctk.CTkSegmentedButton(
            proxy_card,
            values=list(_TG_CONN_MODES),
            command=lambda _v: self._update_tg_proxy_fields(),
        )
        self.seg_tg_mode.set("Напрямую")
        self.seg_tg_mode.pack(anchor="w", padx=10, pady=(2, 8))

        self.f_tg_socks = ctk.CTkFrame(proxy_card, fg_color="transparent")
        ctk.CTkLabel(self.f_tg_socks, text="Адрес HTTP / SOCKS5 прокси:").pack(anchor="w")
        self.e_tg_proxy_url = ctk.CTkEntry(
            self.f_tg_socks, placeholder_text="socks5://user:pass@host:1080 или http://host:8080"
        )
        self.e_tg_proxy_url.pack(fill="x", pady=(2, 6))

        self.f_tg_worker = ctk.CTkFrame(proxy_card, fg_color="transparent")
        ctk.CTkLabel(self.f_tg_worker, text="URL Cloudflare Worker:").pack(anchor="w")
        self.e_tg_worker_url = ctk.CTkEntry(
            self.f_tg_worker, placeholder_text="https://tg-relay.example.workers.dev"
        )
        self.e_tg_worker_url.pack(fill="x", pady=(2, 6))
        ctk.CTkLabel(self.f_tg_worker, text="Секрет Worker (опционально):").pack(anchor="w")
        wsec_row = ctk.CTkFrame(self.f_tg_worker, fg_color="transparent")
        wsec_row.pack(fill="x", pady=(2, 6))
        self.e_tg_worker_secret = ctk.CTkEntry(wsec_row, show="•")
        self.e_tg_worker_secret.pack(side="left", fill="x", expand=True, padx=(0, 8))
        wsec_show = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            wsec_row,
            text="Показать",
            variable=wsec_show,
            width=85,
            command=lambda: self.e_tg_worker_secret.configure(show="" if wsec_show.get() else "•"),
        ).pack(side="right")
        self._secret_entries["TELEGRAM_PROXY_SECRET"] = self.e_tg_worker_secret

        # VK Token (optional)
        _add_secret_row(scroll, "VK_ACCESS_TOKEN", "Токен VK (опционально)")

        ctk.CTkButton(
            scroll,
            text="Сохранить",
            fg_color="#059669",
            hover_color="#047857",
            width=160,
            command=self._save_secrets,
        ).pack(anchor="w", padx=10, pady=14)

    def _update_tg_proxy_fields(self) -> None:
        mode = self.seg_tg_mode.get()
        self.f_tg_socks.pack_forget()
        self.f_tg_worker.pack_forget()
        if mode == "HTTP / SOCKS5 прокси":
            self.f_tg_socks.pack(fill="x", padx=10, pady=(0, 8))
        elif mode == "Cloudflare Worker":
            self.f_tg_worker.pack(fill="x", padx=10, pady=(0, 8))

    def _decode_moodle_btn(self) -> None:
        raw = self.e_moodle_raw.get()
        try:
            token = decode_moodle_launch_token(raw)
        except ValueError as exc:
            messagebox.showerror("Ошибка расшифровки", str(exc))
            return
        register_secrets([token])
        _set_entry(self._secret_entries["MOODLE_TOKEN"], token)
        _set_entry(self.e_moodle_raw, "")
        self.log_line("✅ Токен Moodle расшифрован (нажми «Сохранить»).")

    def _action_detect_chat_id(self) -> None:
        tok = self._secret_entries["TELEGRAM_BOT_TOKEN"].get().strip()
        mode = self.seg_tg_mode.get()
        api_base = (
            self.e_tg_worker_url.get().strip() or "https://api.telegram.org"
            if mode == "Cloudflare Worker"
            else "https://api.telegram.org"
        )
        proxy_u = self.e_tg_proxy_url.get().strip() if mode == "HTTP / SOCKS5 прокси" else None
        proxy_sec = (
            self.e_tg_worker_secret.get().strip() if mode == "Cloudflare Worker" else None
        )

        def _task() -> None:
            cid, label = detect_telegram_chat_id(
                bot_token=tok,
                api_base_url=api_base,
                proxy_url=proxy_u,
                proxy_secret=proxy_sec,
            )

            def _apply() -> None:
                _set_entry(self._secret_entries["TELEGRAM_CHAT_ID"], cid)
                self.chat_id_hint_lbl.configure(
                    text=f"✓ Найден аккаунт: {label} (нажми «Сохранить»)", text_color="#6EE7B7"
                )

            self.after(0, _apply)
            self.log_line(f"✅ Определён Telegram Chat ID для {label}.")

        self._run_bg("Определение Chat ID Telegram", _task)

    def _save_secrets(self) -> None:
        updates = {k: e.get().strip() for k, e in self._secret_entries.items()}
        try:
            merge_write_env_file(self.paths.env_file, updates)
            # Also persist selected Telegram proxy / mirror mode cleanly in config.yaml
            data = dict(self._raw_config)
            notcfg = dict(data.get("notifiers") or {})
            tgcfg = dict(notcfg.get("telegram") or {})
            mode = self.seg_tg_mode.get()
            if mode == "Напрямую":
                tgcfg["api_base_url"] = "https://api.telegram.org"
                tgcfg["proxy_url"] = None
            elif mode == "HTTP / SOCKS5 прокси":
                tgcfg["api_base_url"] = "https://api.telegram.org"
                tgcfg["proxy_url"] = self.e_tg_proxy_url.get().strip() or None
            else:
                tgcfg["api_base_url"] = (
                    self.e_tg_worker_url.get().strip() or "https://api.telegram.org"
                )
                tgcfg["proxy_url"] = None
            notcfg["telegram"] = tgcfg
            data["notifiers"] = notcfg
            save_app_config(self.paths.config_file, data)
            self._reload_state()
            self.log_line("✅ Секреты и параметры подключения Telegram сохранены.")
            self._set_status_banner("✓ Секреты сохранены")
            self._start_diagnostics_async()
        except Exception as exc:
            messagebox.showerror("Ошибка сохранения", redact_text(str(exc)))

    # ------------------------------------------------------------------
    # Tab 3: Общее (Auto-vacation, LLM Presets, Multi-window Quiet Hours)
    # ------------------------------------------------------------------

    def _build_general_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_general)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        def _row(label: str) -> ctk.CTkFrame:
            f = ctk.CTkFrame(scroll, fg_color="transparent")
            f.pack(fill="x", padx=10, pady=5)
            ctk.CTkLabel(f, text=label, width=230, anchor="w").pack(side="left")
            return f

        f = _row("Часовой пояс:")
        self.e_timezone = ctk.CTkEntry(f, width=200, placeholder_text="Asia/Tomsk")
        self.e_timezone.pack(side="left")

        f = _row("Режим каникул:")
        self.v_paused = tk.BooleanVar(value=False)
        ctk.CTkSwitch(f, text="", variable=self.v_paused, width=50).pack(side="left")
        self.vac_status_lbl = ctk.CTkLabel(f, text="", text_color="#94A3B8")
        self.vac_status_lbl.pack(side="left", padx=(6, 0))

        # LLM Agent selector with presets + auto-detection
        f = _row("ИИ-агент:")
        self.v_llm_enabled = tk.BooleanVar(value=False)
        ctk.CTkSwitch(
            f,
            text="(отключить для экономии токенов)",
            variable=self.v_llm_enabled,
        ).pack(side="left")

        f_llm = _row("Нейронка:")
        preset_names = [name for name, _cmd in LLM_PRESETS]
        self.o_llm_preset = ctk.CTkOptionMenu(
            f_llm,
            values=preset_names,
            width=180,
            command=lambda _v: self._update_llm_custom_row(),
        )
        self.o_llm_preset.pack(side="left", padx=(0, 10))
        self.llm_detect_lbl = ctk.CTkLabel(
            f_llm, text="поиск установленных CLI…", text_color="#94A3B8"
        )
        self.llm_detect_lbl.pack(side="left")

        self.f_llm_custom = ctk.CTkFrame(scroll, fg_color="transparent")
        ctk.CTkLabel(self.f_llm_custom, text="Введите CLI-команду:", width=230, anchor="w").pack(
            side="left"
        )
        self.e_llm_custom_cmd = ctk.CTkEntry(
            self.f_llm_custom, width=280, placeholder_text="Например: my-agent -p"
        )
        self.e_llm_custom_cmd.pack(side="left")

        f = _row("Опрос (сообщ. / файлы, мин):")
        self.e_poll_msg = ctk.CTkEntry(f, width=75)
        self.e_poll_msg.pack(side="left", padx=(0, 8))
        self.e_poll_files = ctk.CTkEntry(f, width=75)
        self.e_poll_files.pack(side="left")

        f = _row("Утренняя сводка:")
        self.e_digest_time = ctk.CTkEntry(f, width=90, placeholder_text="07:30")
        self.e_digest_time.pack(side="left")

        f = _row("Уведомления:")
        self.v_tg_enabled = tk.BooleanVar(value=True)
        self.v_toast_enabled = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(f, text="Telegram", variable=self.v_tg_enabled, width=110).pack(side="left")
        ctk.CTkCheckBox(f, text="Уведомления ОС", variable=self.v_toast_enabled).pack(side="left")

        # Multi-window Quiet Hours
        qh_hdr = ctk.CTkFrame(scroll, fg_color="transparent")
        qh_hdr.pack(fill="x", padx=10, pady=(10, 4))
        self.v_quiet_enabled = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            qh_hdr,
            text="Тихие часы (Telegram без звука, уведомления ОС скрыты)",
            variable=self.v_quiet_enabled,
        ).pack(side="left")
        ctk.CTkButton(
            qh_hdr,
            text="+ Добавить интервал",
            width=165,
            command=lambda: self._add_quiet_row("14:00", "16:00"),
        ).pack(side="right")

        self.quiet_container = ctk.CTkFrame(scroll)
        self.quiet_container.pack(fill="x", padx=10, pady=4)

        ctk.CTkButton(
            scroll,
            text="Сохранить",
            fg_color="#059669",
            hover_color="#047857",
            width=160,
            command=self._save_config_from_ui,
        ).pack(anchor="w", padx=10, pady=14)

    def _update_llm_custom_row(self) -> None:
        if self.o_llm_preset.get() == "Другое":
            self.f_llm_custom.pack(
                fill="x", padx=10, pady=(0, 6), after=self.o_llm_preset.master
            )
        else:
            self.f_llm_custom.pack_forget()

    def _detect_llms_async(self) -> None:
        def _task() -> None:
            found = detect_available_llm_clis()
            avail = [name for name, path in found.items() if path is not None]
            txt = (
                f"Найдены на ПК: {', '.join(avail)}"
                if avail
                else "CLI-агенты не найдены на ПК (рекомендуется выключить)"
            )
            col = "#6EE7B7" if avail else "#94A3B8"
            self.after(0, lambda: self.llm_detect_lbl.configure(text=txt, text_color=col))

        threading.Thread(target=_task, daemon=True).start()

    def _add_quiet_row(self, start_hhmm: str, end_hhmm: str) -> None:
        row = ctk.CTkFrame(self.quiet_container, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=3)
        ctk.CTkLabel(row, text="с").pack(side="left", padx=(0, 6))
        e_start = ctk.CTkEntry(row, width=80, placeholder_text="23:00")
        _set_entry(e_start, start_hhmm)
        e_start.pack(side="left")
        ctk.CTkLabel(row, text="до").pack(side="left", padx=(10, 6))
        e_end = ctk.CTkEntry(row, width=80, placeholder_text="07:30")
        _set_entry(e_end, end_hhmm)
        e_end.pack(side="left")

        triple = (row, e_start, e_end)

        def _remove() -> None:
            self._quiet_rows = [r for r in self._quiet_rows if r is not triple]
            row.destroy()

        ctk.CTkButton(row, text="✕", width=34, fg_color="#7F1D1D", command=_remove).pack(
            side="right"
        )
        self._quiet_rows.append(triple)

    # ------------------------------------------------------------------
    # Tab 4: Расписание (Group number lookup -> auto UUID, clean subgroups)
    # ------------------------------------------------------------------

    def _build_schedule_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_schedule)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        def _row(label: str) -> ctk.CTkFrame:
            f = ctk.CTkFrame(scroll, fg_color="transparent")
            f.pack(fill="x", padx=10, pady=5)
            ctk.CTkLabel(f, text=label, width=260, anchor="w").pack(side="left")
            return f

        f = _row("Номер группы:")
        self.e_group_number = ctk.CTkEntry(f, width=180, placeholder_text="Например: 932501")
        self.e_group_number.pack(side="left", padx=(0, 8))
        self.e_group_number.bind("<KeyRelease>", lambda _e: self._on_group_number_edited())
        ctk.CTkButton(f, text="Найти", width=100, command=self._action_search_group).pack(
            side="left"
        )

        self.group_status_lbl = ctk.CTkLabel(
            scroll, text="", text_color="#94A3B8", font=ctk.CTkFont(size=12)
        )
        self.group_status_lbl.pack(anchor="w", padx=12, pady=(0, 4))

        f = _row("Горизонт расписания (рекомендуется 7–30 дней):")
        self.e_horizon = ctk.CTkEntry(f, width=80, placeholder_text="14")
        self.e_horizon.pack(side="left")

        f = _row("Базовая подгруппа:")
        self.e_sub_default = ctk.CTkEntry(f, width=120, placeholder_text="а / б / пусто")
        self.e_sub_default.pack(side="left")

        hdr = ctk.CTkFrame(scroll, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(12, 4))
        ctk.CTkLabel(
            hdr,
            text="Исключения подгрупп по предметам:",
            font=ctk.CTkFont(weight="bold"),
        ).pack(side="left")
        ctk.CTkButton(
            hdr,
            text="+ Добавить",
            width=120,
            command=lambda: self._add_subgroup_row("", ""),
        ).pack(side="right")

        self.subgroups_container = ctk.CTkFrame(scroll)
        self.subgroups_container.pack(fill="x", padx=10, pady=4)

        ctk.CTkButton(
            scroll,
            text="Сохранить",
            fg_color="#059669",
            hover_color="#047857",
            width=160,
            command=self._save_config_from_ui,
        ).pack(anchor="w", padx=10, pady=14)

    def _action_search_group(self) -> None:
        query = self.e_group_number.get().strip()
        if not query:
            messagebox.showerror("Ошибка", "Введи номер группы (например, 932501).")
            return

        def _task() -> None:
            matches = search_intime_group(query)
            if not matches:
                self.after(
                    0,
                    lambda: self.group_status_lbl.configure(
                        text=f"Группа «{query}» не найдена в InTime.", text_color="#F87171"
                    ),
                )
                return

            if len(matches) == 1:
                self.after(0, lambda: self._apply_found_group(matches[0]))
            else:
                self.after(0, lambda: self._pick_group_dialog(matches))

        self._run_bg(f"Поиск группы {query} в InTime", _task)

    @staticmethod
    def _is_valid_group_id(gid: str) -> bool:
        cleaned = gid.strip()
        return bool(cleaned) and not cleaned.startswith("<") and ">" not in cleaned

    def _on_group_number_edited(self) -> None:
        typed = self.e_group_number.get().strip()
        if not typed:
            self.group_status_lbl.configure(
                text="Введи номер группы (напр. 932501) и нажми «Найти»",
                text_color="#94A3B8",
            )
        elif typed != self._resolved_group_name or not self._is_valid_group_id(
            self._resolved_group_id
        ):
            self.group_status_lbl.configure(
                text=f"⚠️ Номер «{typed}» не подтверждён — нажми «Найти»",
                text_color="#FBBF24",
            )
        else:
            self.group_status_lbl.configure(
                text=f"✓ Подключена группа {typed}", text_color="#6EE7B7"
            )

    def _apply_found_group(self, match: InTimeGroupMatch) -> None:
        self._resolved_group_id = match.id
        self._resolved_group_name = match.name
        _set_entry(self.e_group_number, match.name)
        fac = f" ({match.faculty_name})" if match.faculty_name else ""
        self.group_status_lbl.configure(
            text=f"✓ Найдена группа {match.name}{fac} — нажми «Сохранить»",
            text_color="#6EE7B7",
        )
        self.log_line(f"✅ Найдена группа InTime: {match.name}{fac}")

    def _pick_group_dialog(self, matches: list[InTimeGroupMatch]) -> None:
        win = ctk.CTkToplevel(self)
        win.title("Выбери свою группу")
        win.geometry("480x320")
        win.grab_set()
        scroll = ctk.CTkScrollableFrame(win)
        scroll.pack(fill="both", expand=True, padx=12, pady=12)
        for m in matches:
            label = f"{m.name} — {m.faculty_name}" if m.faculty_name else m.name

            def _choose(chosen: InTimeGroupMatch = m) -> None:
                self._apply_found_group(chosen)
                win.destroy()

            ctk.CTkButton(scroll, text=label, anchor="w", command=_choose).pack(
                fill="x", pady=3
            )

    def _add_subgroup_row(self, subject_pat: str, tag_val: str) -> None:
        row = ctk.CTkFrame(self.subgroups_container, fg_color="transparent")
        row.pack(fill="x", padx=6, pady=3)
        e_pat = ctk.CTkEntry(row, placeholder_text="Предмет (например: Иностранный язык)")
        _set_entry(e_pat, subject_pat)
        e_pat.pack(side="left", fill="x", expand=True, padx=(0, 6))
        e_tag = ctk.CTkEntry(row, width=130, placeholder_text="а / б4 / none")
        _set_entry(e_tag, tag_val)
        e_tag.pack(side="left", padx=(0, 6))
        entry_tuple = (row, e_pat, e_tag)

        def _remove() -> None:
            self._subgroup_rows = [r for r in self._subgroup_rows if r is not entry_tuple]
            row.destroy()

        ctk.CTkButton(row, text="✕", width=34, fg_color="#7F1D1D", command=_remove).pack(
            side="right"
        )
        self._subgroup_rows.append(entry_tuple)

    # ------------------------------------------------------------------
    # Tab 5: Физ-ра (Default Feed, Teacher/Dept Validator, Manual Visits)
    # ------------------------------------------------------------------

    def _build_pe_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_pe)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        def _row(label: str) -> ctk.CTkFrame:
            f = ctk.CTkFrame(scroll, fg_color="transparent")
            f.pack(fill="x", padx=10, pady=5)
            ctk.CTkLabel(f, text=label, width=240, anchor="w").pack(side="left")
            return f

        f = _row("Модуль физкультуры:")
        self.v_pe_enabled = tk.BooleanVar(value=False)
        ctk.CTkSwitch(f, text="Включён", variable=self.v_pe_enabled).pack(side="left")

        f = _row("Источник расписания:")
        self.o_pe_mode = ctk.CTkOptionMenu(
            f, values=list(_PE_SOURCE_LABEL_TO_MODE.keys()), width=230
        )
        self.o_pe_mode.pack(side="left", padx=(0, 10))
        ctk.CTkButton(
            f,
            text="Свой URL фида",
            width=125,
            fg_color="#334155",
            command=self._toggle_custom_feed_url,
        ).pack(side="left")

        self.f_pe_feed_url = ctk.CTkFrame(scroll, fg_color="transparent")
        ctk.CTkLabel(self.f_pe_feed_url, text="URL общего фида:", width=240, anchor="w").pack(
            side="left"
        )
        self.e_pe_feed_url = ctk.CTkEntry(
            self.f_pe_feed_url, placeholder_text=DEFAULT_PE_FEED_URL
        )
        self.e_pe_feed_url.pack(side="left", fill="x", expand=True)

        f = _row("Отделение:")
        self.e_pe_dept = ctk.CTkEntry(f, width=230, placeholder_text="Например: ЛФК")
        self.e_pe_dept.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            f, text="Проверить", width=110, fg_color="#334155", command=self._action_validate_pe
        ).pack(side="left")

        f = _row("Любимые преподаватели:")
        self.e_pe_preferred = ctk.CTkEntry(
            f, placeholder_text="Например: Соловьева (через запятую)"
        )
        self.e_pe_preferred.pack(side="left", fill="x", expand=True)

        f = _row("Только эти преподаватели:")
        self.e_pe_allowed = ctk.CTkEntry(
            f, placeholder_text="Пусто = подходят все в отделении"
        )
        self.e_pe_allowed.pack(side="left", fill="x", expand=True)

        self.pe_valid_lbl = ctk.CTkLabel(
            scroll, text="", text_color="#FBBF24", justify="left", wraplength=780
        )
        self.pe_valid_lbl.pack(anchor="w", padx=12, pady=(0, 4))

        f = _row("Курс / пол (опционально):")
        self.e_pe_course = ctk.CTkEntry(f, width=75, placeholder_text="1–3")
        self.e_pe_course.pack(side="left", padx=(0, 10))
        self.o_pe_gender = ctk.CTkOptionMenu(f, values=["(любой)", "юноши", "девушки"], width=130)
        self.o_pe_gender.pack(side="left")

        f = _row("Норма (в нед. / семестр / буфер):")
        self.e_pe_weekly = ctk.CTkEntry(f, width=65, placeholder_text="2")
        self.e_pe_weekly.pack(side="left", padx=(0, 8))
        self.e_pe_target = ctk.CTkEntry(f, width=65, placeholder_text="30")
        self.e_pe_target.pack(side="left", padx=(0, 8))
        self.e_pe_buffer = ctk.CTkEntry(f, width=65, placeholder_text="15")
        self.e_pe_buffer.pack(side="left")

        f = _row("Посещено занятий в семестре:")
        self.e_pe_total_visits = ctk.CTkEntry(f, width=80, placeholder_text="0")
        self.e_pe_total_visits.pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            f, text="Применить", width=110, command=self._action_set_pe_total
        ).pack(side="left")

        ctk.CTkButton(
            scroll,
            text="Сохранить",
            fg_color="#059669",
            hover_color="#047857",
            width=160,
            command=self._save_pe_and_config,
        ).pack(anchor="w", padx=10, pady=14)

    def _toggle_custom_feed_url(self) -> None:
        self._show_custom_feed_url = not self._show_custom_feed_url
        if self._show_custom_feed_url:
            self.f_pe_feed_url.pack(fill="x", padx=10, pady=4, after=self.o_pe_mode.master)
        else:
            self.f_pe_feed_url.pack_forget()

    def _action_set_pe_total(self) -> None:
        raw = self.e_pe_total_visits.get().strip()
        if not raw.isdigit():
            messagebox.showerror("Ошибка", "Введи целое число >= 0.")
            return
        desired_total = int(raw)
        tracker = load_pe_tracker(self.paths.pe_tracker_file)
        logged_cnt = len(tracker.visits)
        new_offset = max(0, desired_total - logged_cnt)
        if desired_total < logged_cnt:
            # User explicitly lowered total below logged entries -> reset visits list cleanly
            tracker.visits = []
            tracker.initial_semester_offset = desired_total
            from studyhub.schedule import save_pe_tracker

            save_pe_tracker(self.paths.pe_tracker_file, tracker)
        else:
            set_pe_semester_offset(self.paths.pe_tracker_file, new_offset)
        self.log_line(f"✅ Установлено посещённых занятий за семестр: {desired_total}.")
        self._refresh_pe_counter()

    def _action_validate_pe(self) -> None:
        dept = self.e_pe_dept.get().strip()
        allowed = [t.strip() for t in self.e_pe_allowed.get().split(",") if t.strip()]
        preferred = [t.strip() for t in self.e_pe_preferred.get().split(",") if t.strip()]
        feed_url = self.e_pe_feed_url.get().strip() or DEFAULT_PE_FEED_URL

        def _task() -> None:
            tracker = load_pe_tracker(self.paths.pe_tracker_file)
            feed = tracker.feed
            feed_error: str | None = None
            if feed is None:
                try:
                    feed = fetch_pe_feed_from_url(feed_url, timeout_seconds=10.0)
                except Exception as exc:
                    feed_error = redact_text(str(exc))
            if feed is None:
                warn_txt = (
                    f"⚠️ Не удалось загрузить расписание физры ({feed_error or 'нет кэша'}) — "
                    "проверка преподавателей не выполнена."
                )
                self.after(
                    0,
                    lambda m=warn_txt: self.pe_valid_lbl.configure(text=m, text_color="#FBBF24"),
                )
                return
            warns = validate_pe_settings(
                department=dept,
                allowed_teachers=allowed,
                preferred_teachers=preferred,
                feed=feed,
            )
            if warns:
                txt = "⚠️ " + "\n⚠️ ".join(warns)
                self.after(
                    0,
                    lambda m=txt: self.pe_valid_lbl.configure(text=m, text_color="#FBBF24"),
                )
            else:
                self.after(
                    0,
                    lambda: self.pe_valid_lbl.configure(
                        text="✓ Отделение и преподаватели найдены без опечаток",
                        text_color="#6EE7B7",
                    ),
                )

        self._run_bg("Проверка отделения и преподавателей физры", _task, lock_key="pe_validate")

    def _save_pe_and_config(self) -> None:
        # Validate against local cached PEFeed first (instant, 0 network)
        if self.v_pe_enabled.get():
            tracker = load_pe_tracker(self.paths.pe_tracker_file)
            dept = self.e_pe_dept.get().strip()
            allowed = [t.strip() for t in self.e_pe_allowed.get().split(",") if t.strip()]
            preferred = [t.strip() for t in self.e_pe_preferred.get().split(",") if t.strip()]
            warns = validate_pe_settings(
                department=dept,
                allowed_teachers=allowed,
                preferred_teachers=preferred,
                feed=tracker.feed,
            )
            if warns:
                self.pe_valid_lbl.configure(text="⚠️ " + "\n⚠️ ".join(warns), text_color="#FBBF24")
                proceed = messagebox.askyesno(
                    "Возможная опечатка",
                    "\n".join(warns) + "\n\nВсё равно сохранить?",
                )
                if not proceed:
                    return
            else:
                self.pe_valid_lbl.configure(text="")

        raw_total = self.e_pe_total_visits.get().strip()
        if raw_total.isdigit():
            self._action_set_pe_total()
        self._save_config_from_ui()

    # ------------------------------------------------------------------
    # Tab 6: Moodle (No active_only, no raw [ID] clutter in course list)
    # ------------------------------------------------------------------

    def _build_moodle_tab(self) -> None:
        top = ctk.CTkFrame(self.tab_moodle, fg_color="transparent")
        top.pack(fill="x", padx=10, pady=(8, 4))

        ctk.CTkLabel(top, text="Адрес Moodle:").pack(side="left")
        self.e_moodle_url = ctk.CTkEntry(top, width=240, placeholder_text="https://lms.tsu.ru")
        self.e_moodle_url.pack(side="left", padx=(6, 12))
        ctk.CTkButton(
            top, text="Загрузить курсы из iDO", command=self._action_load_moodle_courses
        ).pack(side="right")

        ctk.CTkLabel(
            self.tab_moodle,
            text="💡 Отметьте «Деканат ИПМКН» и предметы текущего семестра.",
            text_color="#FBBF24",
        ).pack(anchor="w", padx=12, pady=(2, 4))

        search_row = ctk.CTkFrame(self.tab_moodle, fg_color="transparent")
        search_row.pack(fill="x", padx=10, pady=(2, 6))
        ctk.CTkLabel(search_row, text="Поиск:").pack(side="left", padx=(0, 6))
        self.e_course_search = ctk.CTkEntry(
            search_row, placeholder_text="Фильтр по названию курса…"
        )
        self.e_course_search.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.e_course_search.bind("<KeyRelease>", lambda _e: self._filter_moodle_course_rows())
        ctk.CTkButton(
            search_row,
            text="Сохранить",
            fg_color="#059669",
            hover_color="#047857",
            width=120,
            command=self._save_moodle_selection,
        ).pack(side="right")

        self.courses_scroll = ctk.CTkScrollableFrame(self.tab_moodle)
        self.courses_scroll.pack(fill="both", expand=True, padx=10, pady=(0, 8))

    def _action_load_moodle_courses(self) -> None:
        # Read config/env and Tk entry strictly on the main thread before spawning worker.
        self._reload_state()
        token = self._env_values.get("MOODLE_TOKEN", "").strip()
        if not token:
            self.log_line("❌ Сначала укажи Токен Moodle на вкладке «Секреты».")
            messagebox.showwarning("Нет токена", "Укажи Токен Moodle на вкладке «Секреты».")
            return
        base_url = self.e_moodle_url.get().strip() or "https://lms.tsu.ru"

        def _task() -> None:
            with MoodleClient(base_url=base_url, token=token, timeout_seconds=20.0) as client:
                courses = client.get_courses(active_only=False)
            self.after(0, lambda cs=courses: self._on_moodle_courses_loaded(cs))
            self.log_line(f"✅ Загружено курсов из iDO: {len(courses)}")

        self._run_bg("Загрузка курсов из Moodle iDO", _task, lock_key="load_courses")

    def _on_moodle_courses_loaded(self, courses: list[MoodleCourse]) -> None:
        self._moodle_courses = courses
        self._render_moodle_course_rows()

    def _render_moodle_course_rows(self) -> None:
        for child in self.courses_scroll.winfo_children():
            child.destroy()
        self._course_widgets.clear()

        mcfg = self._raw_config.get("moodle") or {}
        tracked_raw = mcfg.get("tracked_courses") or []
        tracked_ids = {int(x) for x in tracked_raw if str(x).isdigit()}
        tracked_strs = {str(x).lower() for x in tracked_raw if not str(x).isdigit()}

        aliases_raw = mcfg.get("course_aliases") or {}
        rendered_ids = {c.id for c in self._moodle_courses}
        aliases_by_id: dict[int, list[str]] = {}
        preserved: dict[str, str | int] = {}
        for a_key, a_val in aliases_raw.items():
            if isinstance(a_val, int) or (isinstance(a_val, str) and a_val.isdigit()):
                cid = int(a_val)
                if cid in rendered_ids:
                    aliases_by_id.setdefault(cid, []).append(str(a_key))
                    continue
            preserved[str(a_key)] = a_val
        self._preserved_aliases = preserved

        for course in self._moodle_courses:
            is_checked = (course.id in tracked_ids) or any(
                s in course.fullname.lower() for s in tracked_strs
            )
            row = ctk.CTkFrame(self.courses_scroll, fg_color="#1E293B")
            row.pack(fill="x", padx=4, pady=2)
            var = tk.BooleanVar(value=is_checked)
            cb = ctk.CTkCheckBox(
                row,
                text=course.fullname[:74],
                variable=var,
                width=540,
            )
            cb.pack(side="left", padx=(8, 6), pady=4)
            e_alias = ctk.CTkEntry(row, width=155, placeholder_text="короткое имя")
            if course.id in aliases_by_id:
                _set_entry(e_alias, ", ".join(aliases_by_id[course.id]))
            e_alias.pack(side="right", padx=8, pady=4)
            self._course_widgets.append((course, row, var, e_alias))

        self._filter_moodle_course_rows()

    def _filter_moodle_course_rows(self) -> None:
        query = self.e_course_search.get().strip().lower()
        for course, row, _var, _alias in self._course_widgets:
            hay = f"{course.fullname.lower()} {course.shortname.lower()}"
            if not query or query in hay:
                row.pack(fill="x", padx=4, pady=2)
            else:
                row.pack_forget()

    def _save_moodle_selection(self) -> None:
        if self._course_widgets:
            tracked = [c.id for c, _row, var, _e in self._course_widgets if var.get()]
            aliases: dict[str, str | int] = dict(self._preserved_aliases)
            for c, _row, _var, e_alias in self._course_widgets:
                for part in e_alias.get().split(","):
                    a_txt = part.strip()
                    if a_txt:
                        aliases[a_txt] = c.id
            mcfg = dict(self._raw_config.get("moodle") or {})
            mcfg["active_only"] = not bool(tracked)
            mcfg["tracked_courses"] = tracked
            mcfg["course_aliases"] = aliases
            self._raw_config["moodle"] = mcfg
        self._save_config_from_ui()

    # ------------------------------------------------------------------
    # Tab 7: Другое (Background switch, Log toggle, Updates, New Semester)
    # ------------------------------------------------------------------

    def _build_other_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_other)
        scroll.pack(fill="both", expand=True, padx=6, pady=6)

        bg_card = ctk.CTkFrame(scroll)
        bg_card.pack(fill="x", padx=8, pady=(4, 8))
        bg_row = ctk.CTkFrame(bg_card, fg_color="transparent")
        bg_row.pack(fill="x", padx=12, pady=12)
        self.v_bg_active = tk.BooleanVar(value=False)
        ctk.CTkSwitch(
            bg_row,
            text=f"Работа в фоне ({get_scheduler_display_name()})",
            variable=self.v_bg_active,
            command=self._on_bg_switch_toggled,
        ).pack(side="left")
        ctk.CTkButton(
            bg_row, text="🔔 Тест уведомлений", width=180, command=self._action_test_notify
        ).pack(side="right")

        log_card = ctk.CTkFrame(scroll)
        log_card.pack(fill="x", padx=8, pady=6)
        log_row = ctk.CTkFrame(log_card, fg_color="transparent")
        log_row.pack(fill="x", padx=12, pady=12)
        self.v_show_log = tk.BooleanVar(value=False)
        ctk.CTkSwitch(
            log_row,
            text="Показывать журнал операций",
            variable=self.v_show_log,
            command=self._toggle_log_panel,
        ).pack(side="left")
        ctk.CTkButton(
            log_row,
            text="📂 Открыть папку логов",
            width=190,
            fg_color="#334155",
            command=self._action_open_logs_folder,
        ).pack(side="right")

        upd_card = ctk.CTkFrame(scroll)
        upd_card.pack(fill="x", padx=8, pady=6)
        upd_row = ctk.CTkFrame(upd_card, fg_color="transparent")
        upd_row.pack(fill="x", padx=12, pady=12)
        self.v_upd_enabled = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            upd_row,
            text="Уведомлять об обновлениях",
            variable=self.v_upd_enabled,
            command=self._save_config_from_ui,
        ).pack(side="left")
        ctk.CTkButton(
            upd_row,
            text="🔄 Проверить и обновить StudyHub",
            command=self._action_check_and_update,
        ).pack(side="right")

        maint_card = ctk.CTkFrame(scroll)
        maint_card.pack(fill="x", padx=8, pady=6)
        maint_row = ctk.CTkFrame(maint_card, fg_color="transparent")
        maint_row.pack(fill="x", padx=12, pady=12)
        ctk.CTkButton(
            maint_row,
            text="📦 Доустановить зависимости",
            fg_color="#334155",
            command=self._action_pip_install,
        ).pack(side="left", padx=(0, 12))
        ctk.CTkButton(
            maint_row,
            text="🎓 Новый семестр",
            fg_color="#B45309",
            hover_color="#92400E",
            command=self._action_new_semester,
        ).pack(side="left")

    def _sync_bg_switch_async(self) -> None:
        def _task() -> None:
            active = is_background_tasks_active(self.root_dir)

            def _set_sw() -> None:
                self._bg_switch_updating = True
                self.v_bg_active.set(active)
                self._bg_switch_updating = False

            self.after(0, _set_sw)

        threading.Thread(target=_task, daemon=True).start()

    def _on_bg_switch_toggled(self) -> None:
        if self._bg_switch_updating:
            return
        if self.v_bg_active.get():
            self._action_activate_background()
        else:
            self._action_deactivate_background()

    def _action_open_logs_folder(self) -> None:
        try:
            self.paths.state_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(self.paths.state_dir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(self.paths.state_dir)])
            elif sys.platform.startswith("linux"):
                xdg_open = shutil.which("xdg-open")
                if xdg_open:
                    subprocess.Popen([xdg_open, str(self.paths.state_dir)])
                else:
                    messagebox.showinfo("Папка логов", str(self.paths.state_dir))
            else:
                messagebox.showinfo("Папка логов", str(self.paths.state_dir))
        except Exception as exc:
            messagebox.showerror("Ошибка", redact_text(str(exc)))

    def _action_test_notify(self) -> None:
        def _task() -> None:
            code, out = run_hidden_command(
                [sys.executable, "-m", "studyhub", "monitor", "test-notify"],
                cwd=self.root_dir,
                timeout=45,
                action_label="Тест уведомлений",
            )
            safe_out = redact_text(out or f"test-notify exit={code}")
            self.log_line(safe_out)
            self._set_status_banner(
                "✓ Тестовое уведомление отправлено" if code == 0 else "Ошибка отправки уведомления",
                color="#6EE7B7" if code == 0 else "#F87171",
            )
            if code != 0:
                self.after(
                    0,
                    lambda m=safe_out: messagebox.showerror("Тест уведомлений", m[:500]),
                )

        self._run_bg("Тест уведомлений", _task, lock_key="test_notify")

    def _action_activate_background(self) -> None:
        mcfg = self._raw_config.get("moodle") or {}
        moncfg = self._raw_config.get("monitor") or {}
        interval_min = int(mcfg.get("poll_interval_minutes", 15))
        digest_time = str(moncfg.get("morning_digest_time", "07:30"))

        def _task() -> None:
            if not self.paths.monitor_state_file.is_file():
                self.log_line("Первый запуск: выполняю тихий bootstrap…")
                b_code, b_out = run_hidden_command(
                    [sys.executable, "-m", "studyhub", "monitor", "run", "--bootstrap"],
                    cwd=self.root_dir,
                    timeout=420,
                    action_label="Первичная индексация (bootstrap)",
                )
                safe_b = redact_text(b_out or f"bootstrap exit={b_code}")
                self.log_line(safe_b)
                if b_code != 0:
                    self._sync_bg_switch_async()
                    banner_msg = (
                        "❌ Таймаут первичной индексации (bootstrap)"
                        if b_code == 124
                        else "❌ Ошибка первого запуска (bootstrap)"
                    )
                    self._set_status_banner(banner_msg, color="#F87171")
                    dialog_body = (
                        safe_b[:700]
                        if b_code == 124
                        else f"Не удалось выполнить первичную индексацию:\n\n{safe_b[:500]}"
                    )
                    self.after(
                        0,
                        lambda m=dialog_body: messagebox.showerror(
                            "Ошибка включения фона (bootstrap)",
                            m,
                        ),
                    )
                    return

            sched_label = get_scheduler_display_name()
            res = install_background_tasks(
                self.root_dir,
                interval_minutes=interval_min,
                digest_time=digest_time,
            )
            safe_out = redact_text(res.message)
            self.log_line(safe_out)
            if not res.ok:
                self._set_status_banner(f"❌ Не удалось включить {sched_label}", color="#F87171")
                self.after(
                    0,
                    lambda m=safe_out, title=f"Ошибка ({sched_label})": messagebox.showerror(
                        title, m[:700]
                    ),
                )
            else:
                self._set_status_banner("✓ Фоновый режим включён")
            self._sync_bg_switch_async()
            self._start_diagnostics_async()

        self._run_bg("Включение фонового режима", _task, lock_key="background")

    def _action_deactivate_background(self) -> None:
        def _task() -> None:
            res = uninstall_background_tasks(self.root_dir)
            safe_out = redact_text(res.message)
            self.log_line(safe_out)
            if not res.ok:
                self._set_status_banner("❌ Ошибка отключения фона", color="#F87171")
                self.after(
                    0,
                    lambda m=safe_out: messagebox.showerror(
                        "Ошибка отключения фона", m[:700]
                    ),
                )
            else:
                self._set_status_banner("✓ Фоновый режим отключён")
            self._sync_bg_switch_async()
            self._start_diagnostics_async()

        self._run_bg("Отключение фонового режима", _task, lock_key="background")

    def _action_pip_install(self) -> None:
        def _task() -> None:
            code, out = run_hidden_command(
                [sys.executable, "-m", "pip", "install", "-e", "."],
                cwd=self.root_dir,
                timeout=300,
                action_label="Обновление зависимостей",
            )
            safe_out = redact_text(out[-600:])
            status = "✅ Зависимости обновлены." if code == 0 else f"❌ pip exit={code}"
            self.log_line(f"{status}\n{safe_out}")
            self._set_status_banner(status, color="#6EE7B7" if code == 0 else "#F87171")
            if code != 0:
                self.after(
                    0,
                    lambda m=safe_out: messagebox.showerror("Ошибка pip install", m[:500]),
                )

        self._run_bg("Обновление зависимостей", _task, lock_key="pip_install")

    def _action_check_and_update(self) -> None:
        def _task() -> None:
            bundle = load_settings(root_dir=self.root_dir)
            repo = (bundle.config.updates.repo or DEFAULT_GITHUB_REPO).strip()
            branch = bundle.config.updates.branch or "main"
            chk = check_github_update(self.root_dir, repo=repo, branch=branch)
            loc = (chk.local_sha or "zip")[:7]
            rem = (chk.remote_sha or "?")[:7]
            if not chk.update_available:
                self.log_line(f"✅ Установлена последняя версия ({loc}).")
                self.after(
                    0,
                    lambda: messagebox.showinfo(
                        "Обновления", f"У вас уже установлена последняя версия ({loc})."
                    ),
                )
                return

            self.log_line(f"🔔 Найдено обновление: {loc} -> {rem} ({chk.remote_message})")

            def _ask() -> None:
                confirmed = messagebox.askyesno(
                    "Доступно обновление StudyHub",
                    (
                        f"Найдена новая версия ({rem}).\n"
                        f"Изменение: {chk.remote_message}\n\n"
                        "Обновить сейчас?\n"
                        "(Личные настройки, токены и файлы курсов не будут затронуты)"
                    ),
                )
                if not confirmed:
                    return

                def _apply() -> None:
                    res = apply_github_update(
                        self.root_dir,
                        repo=repo,
                        branch=branch,
                        reinstall=True,
                        remote_sha=chk.remote_sha,
                    )
                    self.log_line(f"✅ Обновление завершено ({res.method}): {res.message}")
                    self.after(
                        0,
                        lambda: messagebox.showinfo(
                            "Обновление завершено",
                            "Код обновлён. Перезапусти StudyHub, чтобы применить изменения.",
                        ),
                    )

                self._run_bg("Установка обновления StudyHub", _apply, lock_key="update")

            self.after(0, _ask)

        self._run_bg("Проверка обновлений", _task, lock_key="update")

    def _action_new_semester(self) -> None:
        confirmed = messagebox.askyesno(
            "Новый семестр",
            (
                "Сбросить данные прошлого семестра?\n\n"
                "• Правки расписания, дедлайнов и счётчик физры будут сохранены в архив\n"
                "  и очищены под новый семестр;\n"
                "• Токены (.env) и основные настройки НЕ затрагиваются.\n\n"
                "После сброса останется отметить новые курсы на вкладке «Moodle»."
            ),
        )
        if not confirmed:
            return
        try:
            rep = reset_for_new_semester(self.root_dir)
            self.log_line(f"✅ Новый семестр готов! Архив: {rep.archive_dir}")
            self._refresh_pe_counter()
            _set_entry(self.e_pe_total_visits, "0")
            self.tabs.set("Moodle")
            messagebox.showinfo(
                "Готово к новому семестру",
                f"Архив сохранён в:\n{rep.archive_dir}\n\n"
                "Нажми «Загрузить курсы из iDO» и отметь предметы нового семестра.",
            )
        except Exception as exc:
            messagebox.showerror("Ошибка", str(exc))

    # ------------------------------------------------------------------
    # Populate & Save config.yaml via Pydantic validation
    # ------------------------------------------------------------------

    def _populate_all_fields(self) -> None:
        for key, entry in self._secret_entries.items():
            _set_entry(entry, self._env_values.get(key, ""))

        cfg = self._raw_config
        mcfg = cfg.get("moodle") or {}
        scfg = cfg.get("schedule") or {}
        subcfg = scfg.get("subgroups") or {}
        pecfg = cfg.get("pe") or {}
        moncfg = cfg.get("monitor") or {}
        updcfg = cfg.get("updates") or {}
        notcfg = cfg.get("notifiers") or {}
        tgcfg = notcfg.get("telegram") or {}
        toastcfg = notcfg.get("win_toast") or {}
        llmcfg = cfg.get("llm") or {}

        # Telegram proxy mode (on Secrets tab)
        tg_proxy = str(tgcfg.get("proxy_url") or "").strip()
        tg_base = str(tgcfg.get("api_base_url") or "https://api.telegram.org").strip()
        if tg_proxy:
            self.seg_tg_mode.set("HTTP / SOCKS5 прокси")
            _set_entry(self.e_tg_proxy_url, tg_proxy)
        elif tg_base.rstrip("/") != "https://api.telegram.org":
            self.seg_tg_mode.set("Cloudflare Worker")
            _set_entry(self.e_tg_worker_url, tg_base)
        else:
            self.seg_tg_mode.set("Напрямую")
        self._update_tg_proxy_fields()

        # General tab
        _set_entry(self.e_timezone, cfg.get("timezone", "Asia/Tomsk"))
        paused_val = bool(moncfg.get("paused", False))
        mon_state, _ = load_monitor_state(self.paths.monitor_state_file)
        auto_vac_now = not paused_val and mon_state.auto_vacation_active
        self._initial_paused_value = paused_val
        self._initial_auto_vac = auto_vac_now
        self.v_paused.set(paused_val or auto_vac_now)

        if auto_vac_now:
            self.vac_status_lbl.configure(
                text="(включён автоматически — нет пар на 14 дн.)", text_color="#FBBF24"
            )
        else:
            self.vac_status_lbl.configure(text="")

        self.v_llm_enabled.set(bool(llmcfg.get("enabled", False)))
        cmd_str = str(llmcfg.get("cli_command", "agy -p"))
        preset = match_llm_preset(cmd_str)
        self.o_llm_preset.set(preset)
        if preset == "Другое":
            _set_entry(self.e_llm_custom_cmd, cmd_str)
        self._update_llm_custom_row()

        _set_entry(self.e_poll_msg, mcfg.get("poll_interval_minutes", 15))
        _set_entry(self.e_poll_files, mcfg.get("file_poll_interval_minutes", 60))
        _set_entry(self.e_digest_time, moncfg.get("morning_digest_time", "07:30"))
        self.v_tg_enabled.set(bool(tgcfg.get("enabled", True)))
        self.v_toast_enabled.set(bool(toastcfg.get("enabled", True)))

        # Multi-window quiet hours (None = legacy start/end fallback; [] = no quiet windows)
        self.v_quiet_enabled.set(bool(moncfg.get("quiet_hours_enabled", True)))
        for row, _, _ in list(self._quiet_rows):
            row.destroy()
        self._quiet_rows.clear()
        windows = moncfg.get("quiet_hours_windows")
        if windows is not None:
            for w in windows:
                if isinstance(w, dict):
                    self._add_quiet_row(
                        str(w.get("start") or "23:00"),
                        str(w.get("end") or "07:30"),
                    )
        else:
            self._add_quiet_row(
                str(moncfg.get("quiet_hours_start", "23:00")),
                str(moncfg.get("quiet_hours_end", "07:30")),
            )

        # Schedule tab
        self._resolved_group_id = str(scfg.get("group_id") or "")
        group_name = str(scfg.get("group_name") or "").strip()
        self._loaded_group_name = group_name
        has_valid_gid = self._is_valid_group_id(self._resolved_group_id)
        self._resolved_group_name = group_name if has_valid_gid else ""
        if group_name:
            _set_entry(self.e_group_number, group_name)
        if group_name and has_valid_gid:
            self.group_status_lbl.configure(
                text=f"✓ Подключена группа {group_name}", text_color="#6EE7B7"
            )
        elif group_name and not has_valid_gid:
            self.group_status_lbl.configure(
                text=f"⚠️ Группа «{group_name}» не подтверждена — нажми «Найти»",
                text_color="#FBBF24",
            )
        elif has_valid_gid:
            self.group_status_lbl.configure(
                text=f"✓ Группа подключена (ID: {self._resolved_group_id[:8]}…)",
                text_color="#6EE7B7",
            )
        else:
            self.group_status_lbl.configure(
                text="Введи номер группы (напр. 932501) и нажми «Найти»",
                text_color="#94A3B8",
            )
        _set_entry(self.e_horizon, scfg.get("horizon_days", 14))
        _set_entry(self.e_sub_default, subcfg.get("default") or "")
        for row, _, _ in list(self._subgroup_rows):
            row.destroy()
        self._subgroup_rows.clear()
        for pat, tag in (subcfg.get("by_subject") or {}).items():
            # Hide the internal PE placeholder suppression rule from subgroup clutter
            if "физической культуре" in str(pat).lower() and str(tag).lower() == "none":
                continue
            tag_s = ",".join(tag) if isinstance(tag, list) else ("" if tag is None else str(tag))
            self._add_subgroup_row(str(pat), tag_s)

        # PE tab
        self.v_pe_enabled.set(bool(pecfg.get("enabled", False)))
        mode_raw = str(pecfg.get("source_mode", "feed"))
        self.o_pe_mode.set(_PE_MODE_TO_SOURCE_LABEL.get(mode_raw, "Авто"))
        _set_entry(self.e_pe_feed_url, pecfg.get("feed_url") or DEFAULT_PE_FEED_URL)
        _set_entry(self.e_pe_dept, pecfg.get("department", ""))
        _set_entry(self.e_pe_allowed, ", ".join(pecfg.get("allowed_teachers") or []))
        _set_entry(self.e_pe_preferred, ", ".join(pecfg.get("preferred_teachers") or []))
        _set_entry(self.e_pe_course, pecfg.get("course_filter") or "")
        self.o_pe_gender.set(pecfg.get("gender_filter") or "(любой)")
        _set_entry(self.e_pe_weekly, pecfg.get("weekly_quota", 2))
        _set_entry(self.e_pe_target, pecfg.get("semester_target", 30))
        _set_entry(self.e_pe_buffer, pecfg.get("travel_buffer_minutes", 15))
        tracker = load_pe_tracker(self.paths.pe_tracker_file)
        _set_entry(self.e_pe_total_visits, str(count_semester_visits(tracker)))

        # Moodle tab
        _set_entry(self.e_moodle_url, mcfg.get("base_url", "https://lms.tsu.ru"))

        # Other tab
        self.v_upd_enabled.set(bool(updcfg.get("enabled", True)))

    def _clear_auto_vacation_state(self) -> None:
        lock_path = self.paths.state_dir / "monitor.lock"
        try:
            with MonitorLock(lock_path, wait_seconds=2.0):
                st_cur, _ = load_monitor_state(self.paths.monitor_state_file)
                if st_cur.auto_vacation_active:
                    st_cur.auto_vacation_active = False
                    save_monitor_state(self.paths.monitor_state_file, st_cur)
        except MonitorLockError as exc:
            self.log_line(f"⚠️ Не удалось сбросить auto-vacation (идёт тик монитора): {exc}")

    def _save_config_from_ui(self) -> None:
        try:
            old_mcfg = self._raw_config.get("moodle") or {}
            old_moncfg = self._raw_config.get("monitor") or {}
            old_poll_min = int(old_mcfg.get("poll_interval_minutes", 15))
            old_digest_time = str(old_moncfg.get("morning_digest_time", "07:30"))

            gname = self.e_group_number.get().strip()
            on_schedule_tab = self.tabs.get() == "Расписание"
            group_changed_unconfirmed = bool(gname) and (
                (gname != self._loaded_group_name and gname != self._resolved_group_name)
                or (on_schedule_tab and not self._is_valid_group_id(self._resolved_group_id))
            )
            if group_changed_unconfirmed:
                messagebox.showwarning(
                    "Группа не подтверждена",
                    f"Сначала нажми «Найти» рядом с номером «{gname}», чтобы получить ID группы "
                    "из InTime.",
                )
                return

            data = dict(self._raw_config)
            data["timezone"] = self.e_timezone.get().strip() or "Asia/Tomsk"

            # Moodle
            mcfg = dict(data.get("moodle") or {})
            mcfg["base_url"] = self.e_moodle_url.get().strip() or "https://lms.tsu.ru"
            new_poll_min = int(self.e_poll_msg.get().strip() or 15)
            mcfg["poll_interval_minutes"] = new_poll_min
            mcfg["file_poll_interval_minutes"] = int(self.e_poll_files.get().strip() or 60)
            data["moodle"] = mcfg

            # Schedule
            scfg = dict(data.get("schedule") or {})
            scfg.pop("pe_group", None)
            scfg["api_url"] = (
                scfg.get("api_url") or "https://intime.tsu.ru/api/web/v1/schedule/group"
            )
            scfg["group_id"] = (
                self._resolved_group_id
                or scfg.get("group_id")
                or "<your-intime-group-uuid>"
            )
            scfg["group_name"] = gname or None
            scfg["horizon_days"] = int(self.e_horizon.get().strip() or 14)
            subcfg = dict(scfg.get("subgroups") or {})
            sub_def = self.e_sub_default.get().strip()
            subcfg["default"] = sub_def if sub_def else None
            by_subj: dict[str, str | list[str] | None] = {}
            for _row, e_pat, e_tag in self._subgroup_rows:
                p = e_pat.get().strip()
                t = e_tag.get().strip()
                if p:
                    by_subj[p] = (
                        [x.strip() for x in t.split(",") if x.strip()]
                        if "," in t
                        else (t or None)
                    )
            # Suppress InTime's dummy PE slot by default (PE lives in its own module)
            if not any("физической культуре" in k.lower() for k in by_subj):
                by_subj["физической культуре"] = "none"
            subcfg["by_subject"] = by_subj
            scfg["subgroups"] = subcfg
            data["schedule"] = scfg

            # PE
            pecfg = dict(data.get("pe") or {})
            pecfg["enabled"] = bool(self.v_pe_enabled.get())
            pecfg["source_mode"] = _PE_SOURCE_LABEL_TO_MODE.get(self.o_pe_mode.get(), "auto")
            feed_u = self.e_pe_feed_url.get().strip()
            pecfg["feed_url"] = feed_u or DEFAULT_PE_FEED_URL
            pecfg["department"] = self.e_pe_dept.get().strip()
            pecfg["allowed_teachers"] = [
                t.strip() for t in self.e_pe_allowed.get().split(",") if t.strip()
            ]
            pecfg["preferred_teachers"] = [
                t.strip() for t in self.e_pe_preferred.get().split(",") if t.strip()
            ]
            course_raw = self.e_pe_course.get().strip()
            pecfg["course_filter"] = int(course_raw) if course_raw else None
            g_val = self.o_pe_gender.get()
            pecfg["gender_filter"] = None if g_val == "(любой)" else g_val
            pecfg["weekly_quota"] = int(self.e_pe_weekly.get().strip() or 2)
            pecfg["semester_target"] = int(self.e_pe_target.get().strip() or 30)
            pecfg["travel_buffer_minutes"] = int(self.e_pe_buffer.get().strip() or 15)
            data["pe"] = pecfg

            # Monitor (manual pause tracking + multi-window quiet hours)
            moncfg = dict(data.get("monitor") or {})
            new_paused = bool(self.v_paused.get())
            if self._initial_auto_vac and not self._initial_paused_value:
                if new_paused:
                    # Switch stayed ON from auto-vacation: preserve automatic mode
                    moncfg["paused"] = False
                else:
                    # User manually turned OFF auto-vacation: override & clear state
                    moncfg["paused"] = False
                    moncfg["paused_by_user"] = True
                    self._clear_auto_vacation_state()
                    self._initial_auto_vac = False
            else:
                moncfg["paused"] = new_paused
                if new_paused != self._initial_paused_value:
                    moncfg["paused_by_user"] = new_paused
                    self._initial_paused_value = new_paused
                    if not new_paused:
                        self._clear_auto_vacation_state()
            new_digest_time = self.e_digest_time.get().strip() or "07:30"
            moncfg["morning_digest_time"] = new_digest_time
            moncfg["quiet_hours_enabled"] = bool(self.v_quiet_enabled.get())

            q_windows: list[dict[str, str]] = []
            for _row, e_s, e_e in self._quiet_rows:
                s_val = e_s.get().strip()
                e_val = e_e.get().strip()
                if s_val and e_val:
                    q_windows.append({"start": s_val, "end": e_val})
            if q_windows:
                moncfg["quiet_hours_start"] = q_windows[0]["start"]
                moncfg["quiet_hours_end"] = q_windows[0]["end"]
                moncfg["quiet_hours_windows"] = q_windows
            else:
                moncfg["quiet_hours_windows"] = []
                moncfg["quiet_hours_enabled"] = False
                self.v_quiet_enabled.set(False)
            data["monitor"] = moncfg

            # Updates (simplified: defaults to ta1ren-dev/StudyHub@main)
            updcfg = dict(data.get("updates") or {})
            updcfg["enabled"] = bool(self.v_upd_enabled.get())
            updcfg["repo"] = updcfg.get("repo") or DEFAULT_GITHUB_REPO
            updcfg["branch"] = updcfg.get("branch") or "main"
            data["updates"] = updcfg

            # Notifiers
            notcfg = dict(data.get("notifiers") or {})
            tgcfg = dict(notcfg.get("telegram") or {})
            tgcfg["enabled"] = bool(self.v_tg_enabled.get())
            toastcfg = dict(notcfg.get("win_toast") or {})
            toastcfg["enabled"] = bool(self.v_toast_enabled.get())
            notcfg["telegram"] = tgcfg
            notcfg["win_toast"] = toastcfg
            data["notifiers"] = notcfg

            # LLM
            llmcfg = dict(data.get("llm") or {})
            llmcfg["enabled"] = bool(self.v_llm_enabled.get())
            chosen_preset = self.o_llm_preset.get()
            preset_map = dict(LLM_PRESETS)
            if chosen_preset == "Другое":
                llmcfg["cli_command"] = self.e_llm_custom_cmd.get().strip() or "agy -p"
            else:
                llmcfg["cli_command"] = preset_map.get(chosen_preset) or "agy -p"
            data["llm"] = llmcfg

            save_app_config(self.paths.config_file, data)
            self._reload_state()
            self._loaded_group_name = gname
            self._refresh_pe_counter()
            self.log_line("✅ Настройки сохранены.")
            self._set_status_banner("✓ Настройки сохранены")
            self._start_diagnostics_async()

            # Keep OS background scheduler triggers synced when interval or digest time changed
            schedule_triggers_changed = (
                new_poll_min != old_poll_min or new_digest_time != old_digest_time
            )
            if schedule_triggers_changed and self.v_bg_active.get():

                def _resync_tasks() -> None:
                    sched_label = get_scheduler_display_name()
                    res = install_background_tasks(
                        self.root_dir,
                        interval_minutes=new_poll_min,
                        digest_time=new_digest_time,
                    )
                    safe_out = redact_text(res.message)
                    self.log_line(safe_out)
                    if res.ok:
                        self._set_status_banner(f"✓ Задачи ({sched_label}) обновлены")
                    else:
                        self._set_status_banner(
                            f"❌ Ошибка обновления ({sched_label})", color="#F87171"
                        )
                        self.after(
                            0,
                            lambda m=safe_out, title=f"Ошибка ({sched_label})": (
                                messagebox.showerror(title, m[:700])
                            ),
                        )

                self._run_bg(
                    "Обновление расписания фонового режима",
                    _resync_tasks,
                    lock_key="background",
                )
        except Exception as exc:
            messagebox.showerror("Ошибка сохранения", redact_text(str(exc)))


def launch_ui(root_dir: Path | None = None) -> None:
    """Entry point for `studyhub ui` across Windows, Linux, and macOS."""
    if sys.platform == "darwin" and float(getattr(tk, "TkVersion", 0.0)) < 8.6:
        raise RuntimeError(
            format_missing_tkinter_message("darwin", tk_version=float(tk.TkVersion))
        )
    app = StudyHubApp(root_dir=root_dir or Path.cwd())
    app.mainloop()

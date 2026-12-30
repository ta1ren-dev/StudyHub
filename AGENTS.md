# AGENTS.md — StudyHub Local Automation

## 1. Mission & Core Principle

StudyHub is a local, modular study automation toolkit for Windows 10/11, Linux, and macOS (Python 3.11+).

**Zero-Token-First Rule:** Polling, Moodle file downloads, SHA-256 diffing, schedule merging, PE `.xlsx` parsing, deadline merging, morning digest generation, keyword alerts, PNG grid rendering, and Markdown bundling MUST run in pure Python for **0 LLM tokens**. An LLM is invoked ONLY for:

1. Event-driven semantic triage of newly arrived Moodle announcements/messages (optional; disabled by default when `llm.enabled: false`).
2. On-demand "Study Collector" and planning sessions (choosing which files to bundle, writing `plan.md`, auditing deadlines).
3. Rare optional fallback parsing of an unexpected TSU PE `.xlsx` layout when the primary Python parser returns 0 slots (never invoked in CI `pe build-feed`).

## 2. Target Repository Layout

```text
StudyHub/
├── README.md                    # Setup & usage guide for students/classmates
├── pyproject.toml               # Packaging (src/ layout), dependencies, CLI entry point, ruff/pytest config
├── AGENTS.md
├── CLAUDE.md
├── .env.example                 # Template for secrets (committed)
├── .env                         # Real secrets (GITIGNORED, NEVER read/print values)
├── config.example.yaml          # Template for user settings (committed)
├── config.yaml                  # Real user settings (GITIGNORED)
├── docs/
│   └── sample_schedule_response.json
├── .github/workflows/
│   └── update_pe_feed.yml       # Daily 0-token CI job publishing shared pe_feed.json to pe-feed branch
├── src/
│   └── studyhub/
│       ├── cli.py               # Entry point (Typer): fetch, bundle, monitor, schedule, pe, deadline, plan, digest, update, ui
│       ├── config.py            # Pydantic Settings loader (.env + config.yaml) + URL secret extraction
│       ├── scheduler.py         # Cross-platform background scheduler (Windows Task Scheduler, Linux systemd --user, macOS launchd)
│       ├── updater.py           # 0-token GitHub version checker + safe git pull / ZIP overlay updater
│       ├── moodle/              # Moodle Mobile Web Services REST client + file sync + hash/text diff
│       ├── schedule/
│       │   ├── base.py          # Abstract BaseScheduleSource
│       │   ├── uni_web.py       # Primary university web API (InTime) parser + subgroup filtering
│       │   ├── vk_pe_xlsx.py    # TSU PE .xlsx parser (regular + extra), PEFeed, VK/Feed sync, tracker & merger
│       │   ├── overrides.py     # Anchor-checked recurring rules + dated queue engine
│       │   ├── gaps.py          # TSU 1-7 bell grid + interior gap ("Окно") & PE slot matcher
│       │   ├── grid_renderer.py # Weekly schedule_grid.md & dark-theme schedule_grid.png (lazy PIL)
│       │   └── exporter.py      # Renders schedule_human.md, schedule_grid.md/.png & schedule_agent.json
│       ├── deadlines/           # Manual deadlines, Moodle assign/calendar dedup, suspicious audit & plan context
│       ├── monitor/             # MonitorLock, state persistence, content-hash dedup, 2-layer triage, digest, runner
│       ├── bundler/             # Extractors (pymupdf, python-docx, python-pptx) -> NotebookLM .md bundles
│       ├── notifiers/
│       │   ├── base.py          # Abstract BaseNotifier + multi-window quiet hours helpers
│       │   ├── telegram.py      # Telegram Bot API notifier (HTML, per-chunk 400 fallback, HTTP/SOCKS5/Worker proxy, media)
│       │   ├── win_toast.py     # Windows 10/11 native WinRT Toast notifier (zero console flash)
│       │   ├── linux_notify.py  # Linux Freedesktop desktop notifier (`notify-send`)
│       │   └── macos_notify.py  # macOS Notification Center notifier (`osascript` via safe argv)
│       ├── llm/
│       │   ├── base.py          # Abstract BaseLLMAdapter
│       │   ├── cli_adapter.py   # Subprocess adapter for `agy -p`, `claude -p`, `codex exec`, `gemini -p`
│       │   └── mock_adapter.py  # Deterministic mock for tests & --no-llm mode
│       └── ui/
│           ├── helpers.py       # Pure-Python GUI helpers (onboarding, .env merge, diagnostics, clipboard mapping, PE validator)
│           └── app.py           # 7-tab cross-platform desktop GUI (`customtkinter`)
├── scripts/
│   ├── install_tasks.ps1        # Windows 10/11 PowerShell Task Scheduler installer/uninstaller (never auto-run by AI agents)
│   ├── setup.bat                # 1-click Windows 10/11 venv setup, StudyHub.lnk creator & GUI launcher
│   ├── setup.sh                 # 1-click Linux venv setup, StudyHub.desktop creator & GUI launcher
│   └── setup.command            # 1-click macOS venv setup, StudyHub.command creator & GUI launcher
├── .agent/workflows/            # Antigravity workflow definitions
├── state/                       # Runtime caches & overrides (GITIGNORED, keep *.example.* in repo)
├── output/                      # schedule_human.md, schedule_grid.md/.png, schedule_agent.json (GITIGNORED)
├── courses/                     # Per-course raw/, bundles/, plan.md (GITIGNORED)
└── tests/                       # Offline-hermetic unit & regression tests + tests/fixtures/*.xlsx
```

## 3. Hard Security & Portability Invariants

1. **No Secrets in Code or Prompts:** Never hardcode tokens, passwords, chat IDs, personal paths, or university group IDs. Load secrets exclusively from `.env` and preferences from `config.yaml`. Keep `.env.example`, `config.example.yaml`, and `state/schedule_overrides.example.yaml` strictly up to date so classmates can clone and configure the repo in minutes. Sanitize `docs/sample_schedule_response.json` before committing (remove student names, personal IDs, phone numbers, or tokens).
2. **Never Leak `.env` or Tokens in Logs/URLs:** Do not echo, log, or print raw values from `.env` to stdout, log files, exception tracebacks, or notifications. For Moodle REST API requests, send `wstoken` **exclusively in the HTTP POST body** (never in URL query strings like `?wstoken=...`). Install a secret-redaction filter on all loggers and error handlers so tokens are masked even on network/HTTP failures.
3. **Verify Moodle Auth Early:** Before building the full Moodle client, confirm that the target university exposes `moodle_mobile_app` security keys; if disabled by the university, document and isolate an alternative auth strategy inside `src/studyhub/moodle/`.
4. **No Live LLM Calls in Tests:** Tests MUST use `mock_adapter.py`. All CLI commands that can call an LLM MUST support `--no-llm` and `--dry-run`.
5. **No Silent OS Mutations by AI Agents:** AI agents MUST NEVER run `schtasks /create`, `systemctl --user enable`, `launchctl bootstrap`, `scripts/install_tasks.ps1`, `scripts/setup.bat`, `scripts/setup.sh`, or `scripts/setup.command` automatically during development. Generate reviewable scripts under `scripts/` and let the user run them manually or via the explicit «Работа в фоне» switch in the desktop GUI.

## 4. Domain & Data Contracts

### 4.1 Schedule Overrides Safety ("PE Trap" Prevention)

`state/schedule_overrides.yaml` supports two layers:

- `recurring_rules`: MUST include `match_subject` (substring/regex anchor) and optional `valid_until`. If the upstream schedule changes the subject in that day/slot so `match_subject` no longer matches, the engine MUST automatically ignore/deactivate that rule, keep the new class visible, and emit a high-priority warning alert via notifiers.
- `queue`: Date-specific overrides (`date`, `match_subject`, `status: skip | optional | normal | mandatory`, `note`). Expired dates are automatically ignored/archived.

### 4.2 Agent-Consumable Schedule Contract (`output/schedule_agent.json`)

Every schedule rebuild must output a strict, schema-validated JSON covering the next 14–30 days with:

- `generated_at_iso`, `timezone`, `group_id`, `horizon_days`, `is_stale`, `stale_warning`
- `events[]`: `id`, `start_iso`, `end_iso`, `subject`, `type` (`lecture`/`practice`/`lab`/`other`), `room`, `teacher`, `status` (`mandatory | normal | optional | skip`), `blocks_time` (bool: `false` for `skip`, configurable for `optional`), `source`, `override_note`, `pe_meta` (`null` or `{is_preferred_teacher, mode, department, weekly_done, weekly_quota, semester_done, semester_target}` for conflict-free PE windows).
- Synthetic `Окно` gap rows are strictly human-view only (`schedule_human.md`, `schedule_grid.md/.png`, `digest`) and MUST NEVER appear inside `output/schedule_agent.json`.

### 4.3 Smart Bundling Contract (LLM Decides, Python Executes)

1. `studyhub fetch --course "<name>"` downloads/updates files into `courses/<safe_name>/raw/`, tracks SHA-256 hashes in `state/moodle_hashes.json`, detects silent file replacements (computing unified text diff on changed files), and writes a compact `manifest.json` (file ID, filename, extension, size, updated flag, first ~20 lines of extracted text).
2. The AI agent reads ONLY `manifest.json` (never raw binaries), decides groupings, and passes a JSON bundle plan to `studyhub bundle --course "<name>" --plan <plan.json>`.
3. Python merges selected files into clean Markdown files in `courses/<safe_name>/bundles/` optimized for NotebookLM upload.

### 4.4 Event-Driven Message Triage

1. Poll Moodle messages/forum announcements every 15–20 minutes (0 tokens if no new IDs) with 72-hour content-hash deduplication before Layer 1 and Layer 2.
2. **Layer 1 (Instant, 0 tokens):** Case-insensitive keyword/regex check against configurable urgent words (`отмен`, `перенес`, `срочно`, `дедлайн`, `экзамен`, `зачет`, `зачёт`, `аудитор`, `каб.`, `корп`). Matches trigger immediate Telegram + native OS desktop alerts (Windows Toast / Linux `notify-send` / macOS `osascript`).
3. **Layer 2 (Semantic, LLM Adapter, optional):** When `llm.enabled: true`, send newly arrived messages in one batched JSON call (circuit breaker at `> 15` items) with schema (`priority: CRITICAL|ACTION|NOISE`, `summary`, `suggested_override_yaml | null`). When `llm.enabled: false` (or `--no-llm`), send a single compact grouped summary for remaining non-Layer-1 messages so users without an AI CLI never lose announcements.

## 5. Cross-Platform Engineering Rules, Resilience & Tooling

- **Paths & Encoding:** Use `pathlib.Path` everywhere; explicitly specify `encoding="utf-8"` on all file I/O and subprocess calls.
- **NTFS Sanitization:** Sanitize course and file names for Windows NTFS (strip `<>:"/\|?*` and trailing dots/spaces) on all platforms so synced directories remain portable.
- **Safe CLI Subprocesses (`cli_adapter.py`):** Never pass long prompts or `manifest.json` payloads as command-line arguments (hits Windows `cmd` 8191-char limit and breaks Cyrillic/quoting). Pass prompts via **UTF-8 `stdin`** (or a temporary UTF-8 file), resolve executables with `shutil.which(...)` (plus POSIX user/Homebrew bin dirs `/opt/homebrew/bin`, `/usr/local/bin`, `~/.local/bin`, `~/.npm-global/bin`) with `shell=False`, and enforce hard timeouts. If the LLM CLI fails or times out, Layer 1 keyword alerts MUST still fire and raw message summaries must degrade gracefully instead of being dropped.
- **Atomic Writes & Sleep Recovery:** Write state/output JSON files atomically (write to `.tmp`, then `os.replace`) to avoid corruption on sudden sleep/power loss. Handle PC sleep/hibernate gracefully: if a scheduled morning digest or monitor tick was missed while asleep, OS schedulers catch up (`StartWhenAvailable` on Windows, `Persistent=true` on Linux `systemd`, `StartCalendarInterval` on macOS `launchd`) and Python must deduplicate alerts using `state/` timestamps so the user is never spammed with duplicate digests.
- **Graceful Degradation & Rotating Logs:** University APIs and Moodle frequently go down. If upstream fetches fail, serve/export the last valid cached schedule from `state/` with an explicit stale-data warning (`⚠️ Cached data — upstream unreachable`) rather than crashing silently. Write operational logs to a rotating file `state/studyhub.log` (gitignored) with secret redaction enabled.
- **Packaging & Dev Commands:** Use `pyproject.toml` (`src/` layout) exposing `[project.scripts] studyhub = "studyhub.cli:app"`. Manage environments with `uv` (or `python -m venv .venv` + `pip install -e ".[dev]"`). Standard verification commands: `pytest` and `ruff check src tests`.
- **Definition of Done (for Agents):** Before concluding any change, run `pytest` and `ruff check`, confirm `git status` / `git diff` contains no secrets or runtime artifacts, and sync `*.example.*` templates if any config or override schema changed.

## 6. Architecture for Deferred (Stage 3) Modules

Keep interfaces clean so these future plugins drop in without refactoring the core:

- `src/studyhub/notifiers/ics_export.py` and `ticktick.py` — implementing `BaseNotifier` / calendar exporter.
- `src/studyhub/monitor/escalator.py` — progressive deadline reminders checking Moodle submission status.
- `src/studyhub/mcp_server.py` — thin optional FastMCP wrapper exposing core CLI tools to external MCP clients (e.g., Claude Desktop).

## 7. Natural-Language Workflow Routing

Users should NOT have to memorize slash commands. When a user sends a free-form request matching any intent below, automatically follow the corresponding workflow file in `.agent/workflows/`:

| Intent / Example Phrases | Workflow File |
| --- | --- |
| Prepare for a subject/exam/lab, gather course materials, create NotebookLM bundles, draft a study plan, or check *"Что нового по предмету X с прошлого раза?"* (e.g., *«Готовлюсь к диффурам, выдай справочный»*, *«Собери материалы по БД»*) | `.agent/workflows/study-collector.md` |
| Cancel, move, skip, mark optional/mandatory, or add classes — single-date, multi-week queues, or recurring rules (e.g., *«Завтра вторую пару отменили»*, *«В субботу можно не идти»*, *«Перенесли диффуры на пятницу в 302»*) | `.agent/workflows/schedule-override.md` |
| Add a manual deadline, mark a deadline done, change/ignore Moodle deadlines, or audit old/undated Moodle tasks (e.g., *«Препод по БД сказал сдать лабу 4 до пятницы»*, *«Проверь подозрительные дедлайны»*, *«Закрыл лабу 2»*) | `.agent/workflows/deadline-manage.md` |
| Log a PE visit, pick the 2 best PE windows for the week, set PE semester offset, or import a `.xlsx` PE schedule (e.g., *«Сегодня сходил на физру»*, *«Когда лучше сходить на ЛФК на этой неделе?»*) | `.agent/workflows/pe-assistant.md` |
| Build a weekly study/attendance/deadline plan across free gaps (e.g., *«Прикинь план на неделю»*, *«Раскидай дедлайны и физру по окнам»*) | `.agent/workflows/weekly-plan.md` |
| Check for or install StudyHub updates from GitHub (e.g., *«Обнови StudyHub»*, *«Проверь обновления»*) | Run `.\.venv\Scripts\studyhub.exe update --check-only` (Windows) or `./.venv/bin/studyhub update --check-only` (Linux/macOS) first, report the commit diff, and on confirmation run `update` (preserves `.env`, `config.yaml`, `state/`, `courses/`, `output/`). |
| Reset semester overrides and PE counter for a new semester (e.g., *«Новый семестр»*, *«Сбрось данные прошлого семестра»*) | Confirm with the user, archive `schedule_overrides.yaml`, `deadline_overrides.yaml`, and `pe_tracker.json` via `reset_for_new_semester()` (or GUI «Другое → Новый семестр») without touching `.env`, then offer to pick new semester courses via `studyhub fetch --list-courses`. |
| **Deferred Courses Activation (`state/deferred_courses.yaml`):** When a deferred subject appears in `output/schedule_agent.json` or the user asks to enable/activate a course (e.g., *«Включи методы оптимизации в список»*) | Read `state/deferred_courses.yaml`, move its `id` and `aliases` into `config.yaml` (`moodle.tracked_courses` and `moodle.course_aliases`), remove it from `state/deferred_courses.yaml`, and run `studyhub monitor run --bootstrap` (or `studyhub fetch --course <id>`). |


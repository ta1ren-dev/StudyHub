# AGENTS.md — StudyHub Local Automation

## 1. Mission & Core Principle

StudyHub is a local, modular study automation toolkit for Windows 10 (Python 3.11+).

**Zero-Token-First Rule:** Polling, Moodle file downloads, SHA-256 diffing, schedule merging, morning digest generation, keyword alerts, and Markdown bundling MUST run in pure Python for **0 LLM tokens**. An LLM is invoked ONLY for:

1. Event-driven semantic triage of newly arrived Moodle announcements/messages.
2. On-demand "Study Collector" sessions (choosing which files to bundle and writing a study plan).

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
├── src/
│   └── studyhub/
│       ├── cli.py               # Entry point (Typer/Click): fetch, bundle, monitor, schedule, digest
│       ├── config.py            # Pydantic Settings loader (.env + config.yaml)
│       ├── moodle/              # Moodle Mobile Web Services REST client + file sync + hash/text diff
│       ├── schedule/
│       │   ├── base.py          # Abstract BaseScheduleSource
│       │   ├── uni_web.py       # Primary university web API parser
│       │   ├── overrides.py     # Anchor-checked recurring rules + dated queue engine
│       │   └── exporter.py      # Renders output/schedule_human.md & output/schedule_agent.json
│       ├── bundler/             # Extractors (pymupdf, python-docx, python-pptx) -> NotebookLM .md bundles
│       ├── notifiers/
│       │   ├── base.py          # Abstract BaseNotifier
│       │   ├── telegram.py      # Telegram Bot API notifier
│       │   └── win_toast.py     # Windows 10 native Toast notifier
│       └── llm/
│           ├── base.py          # Abstract BaseLLMAdapter
│           ├── cli_adapter.py   # Subprocess adapter for `agy -p`, `claude -p`, `codex exec`
│           └── mock_adapter.py  # Deterministic mock for tests & --no-llm mode
├── scripts/                     # PowerShell helpers for Windows Task Scheduler (never auto-executed)
├── .agent/workflows/            # Antigravity workflow definitions
├── state/                       # Runtime caches & overrides (GITIGNORED, keep *.example.* in repo)
├── output/                      # schedule_human.md, schedule_agent.json (GITIGNORED)
├── courses/                     # Per-course raw/, bundles/, plan.md (GITIGNORED)
└── tests/                       # Unit tests using mocked HTTP and mock LLM adapter
```

## 3. Hard Security & Portability Invariants

1. **No Secrets in Code or Prompts:** Never hardcode tokens, passwords, chat IDs, personal paths, or university group IDs. Load secrets exclusively from `.env` and preferences from `config.yaml`. Keep `.env.example`, `config.example.yaml`, and `state/schedule_overrides.example.yaml` strictly up to date so classmates can clone and configure the repo in minutes. Sanitize `docs/sample_schedule_response.json` before committing (remove student names, personal IDs, phone numbers, or tokens).
2. **Never Leak `.env` or Tokens in Logs/URLs:** Do not echo, log, or print raw values from `.env` to stdout, log files, exception tracebacks, or notifications. For Moodle REST API requests, send `wstoken` **exclusively in the HTTP POST body** (never in URL query strings like `?wstoken=...`). Install a secret-redaction filter on all loggers and error handlers so tokens are masked even on network/HTTP failures.
3. **Verify Moodle Auth Early:** Before building the full Moodle client, confirm that the target university exposes `moodle_mobile_app` security keys; if disabled by the university, document and isolate an alternative auth strategy inside `src/studyhub/moodle/`.
4. **No Live LLM Calls in Tests:** Tests MUST use `mock_adapter.py`. All CLI commands that can call an LLM MUST support `--no-llm` and `--dry-run`.
5. **No Silent OS Mutations:** Never run `schtasks /create` directly during development. Generate reviewable PowerShell scripts under `scripts/` and instruct the user how to run them after verification.

## 4. Domain & Data Contracts

### 4.1 Schedule Overrides Safety ("PE Trap" Prevention)

`state/schedule_overrides.yaml` supports two layers:

- `recurring_rules`: MUST include `match_subject` (substring/regex anchor) and optional `valid_until`. If the upstream schedule changes the subject in that day/slot so `match_subject` no longer matches, the engine MUST automatically ignore/deactivate that rule, keep the new class visible, and emit a high-priority warning alert via notifiers.
- `queue`: Date-specific overrides (`date`, `match_subject`, `status: skip | optional | normal | mandatory`, `note`). Expired dates are automatically ignored/archived.

### 4.2 Agent-Consumable Schedule Contract (`output/schedule_agent.json`)

Every schedule rebuild must output a strict, schema-validated JSON covering the next 14–30 days with:

- `generated_at_iso`, `timezone`, `group_id`
- `events[]`: `id`, `start_iso`, `end_iso`, `subject`, `type` (`lecture`/`practice`/`lab`/`other`), `room`, `teacher`, `status` (`mandatory | normal | optional | skip`), `blocks_time` (bool: `false` for `skip`, configurable for `optional`), `source`, `override_note`.

### 4.3 Smart Bundling Contract (LLM Decides, Python Executes)

1. `studyhub fetch --course "<name>"` downloads/updates files into `courses/<safe_name>/raw/`, tracks SHA-256 hashes in `state/moodle_hashes.json`, detects silent file replacements (computing unified text diff on changed files), and writes a compact `manifest.json` (file ID, filename, extension, size, updated flag, first ~20 lines of extracted text).
2. The AI agent reads ONLY `manifest.json` (never raw binaries), decides groupings, and passes a JSON bundle plan to `studyhub bundle --course "<name>" --plan <plan.json>`.
3. Python merges selected files into clean Markdown files in `courses/<safe_name>/bundles/` optimized for NotebookLM upload.

### 4.4 Event-Driven Message Triage

1. Poll Moodle messages/forum announcements every 15–20 minutes (0 tokens if no new IDs).
2. **Layer 1 (Instant, 0 tokens):** Regex/keyword check against configurable urgent words (`отмен`, `перенос`, `срочно`, `дедлайн`, `экзамен`, `зачет`, `аудитор`). Matches trigger immediate Telegram + Windows Toast alerts.
3. **Layer 2 (Semantic, LLM Adapter):** Send only newly arrived messages to the configured LLM adapter with a strict JSON output schema (`priority: CRITICAL|ACTION|NOISE`, `summary`, `suggested_override_yaml | null`). Strip ANSI/noise around JSON markers safely.

## 5. Windows 10 Engineering Rules, Resilience & Tooling

- **Paths & Encoding:** Use `pathlib.Path` everywhere; explicitly specify `encoding="utf-8"` on all file I/O and subprocess calls.
- **NTFS Sanitization:** Sanitize course and file names for Windows NTFS (strip `<>:"/\|?*` and trailing dots/spaces).
- **Safe Windows CLI Subprocesses (`cli_adapter.py`):** Never pass long prompts or `manifest.json` payloads as command-line arguments (hits Windows `cmd` 8191-char limit and breaks Cyrillic/quoting). Pass prompts via **UTF-8 `stdin`** (or a temporary UTF-8 file), resolve executables with `shutil.which(...)` so `.cmd`/`.bat` shims work with `shell=False`, and enforce hard timeouts. If the LLM CLI fails or times out, Layer 1 keyword alerts MUST still fire and raw message summaries must degrade gracefully instead of being dropped.
- **Atomic Writes & Sleep Recovery:** Write state/output JSON files atomically (write to `.tmp`, then `os.replace`) to avoid corruption on sudden sleep/power loss. Handle PC sleep/hibernate gracefully: if a scheduled morning digest or monitor tick was missed while asleep, Task Scheduler should catch up (`StartWhenAvailable`) and Python must deduplicate alerts using `state/` timestamps so the user is never spammed with duplicate digests.
- **Graceful Degradation & Rotating Logs:** University APIs and Moodle frequently go down. If upstream fetches fail, serve/export the last valid cached schedule from `state/` with an explicit stale-data warning (`⚠️ Cached data — upstream unreachable`) rather than crashing silently. Write operational logs to a rotating file `state/studyhub.log` (gitignored) with secret redaction enabled.
- **Packaging & Dev Commands:** Use `pyproject.toml` (`src/` layout) exposing `[project.scripts] studyhub = "studyhub.cli:app"`. Manage environments with `uv` (or `python -m venv .venv` + `pip install -e ".[dev]"`). Standard verification commands: `pytest` and `ruff check src tests`.
- **Definition of Done (for Agents):** Before concluding any change, run `pytest` and `ruff check`, confirm `git status` / `git diff` contains no secrets or runtime artifacts, and sync `*.example.*` templates if any config or override schema changed.

## 6. Architecture for Deferred (Stage 2) Modules

Keep interfaces clean so these future plugins drop in without refactoring the core:

- `src/studyhub/schedule/vk_pe_xlsx.py` — VK group parser + `.xlsx` PE schedule extractor implementing `BaseScheduleSource`.
- `src/studyhub/notifiers/ics_export.py` and `ticktick.py` — implementing `BaseNotifier` / calendar exporter.
- `src/studyhub/monitor/escalator.py` — progressive deadline reminders checking Moodle submission status.
- `src/studyhub/mcp_server.py` — thin optional FastMCP wrapper exposing core CLI tools to external MCP clients (e.g., Claude Desktop).

## 7. Natural-Language Workflow Routing

Users should NOT have to memorize slash commands. When a user sends a free-form request matching either intent below, automatically follow the corresponding workflow file in `.agent/workflows/`:

- **Study Collector (`.agent/workflows/study-collector.md`):** Trigger on requests to prepare for a subject/exam/lab, gather course materials, create NotebookLM bundles, or draft a study plan (e.g., *«Готовлюсь к диффурам, выдай справочный»*, *«Собери материалы по БД»*, *«Обнови файлы по ООП и сделай план подготовки»*).
- **Schedule Overrides (`.agent/workflows/schedule-override.md`):** Trigger on requests to cancel, move, skip, mark optional/mandatory, or add classes — single-date, multi-week queues, or recurring rules (e.g., *«Завтра вторую пару отменили»*, *«В субботу можно не идти»*, *«Перенесли диффуры на пятницу в 302»*, *«По вторникам на физру не хожу до конца семестра»*).
- **Deferred Courses Activation (`state/deferred_courses.yaml`):** When a deferred subject appears in `output/schedule_agent.json` or the user asks to enable/activate a course (e.g., *«Включи методы оптимизации в список»*, *«Появилась архитектура выч. систем, добавь её»*), read `state/deferred_courses.yaml`, move its `id` and `aliases` into `config.yaml` (`moodle.tracked_courses` and `moodle.course_aliases`), remove it from `state/deferred_courses.yaml`, and run `studyhub monitor run --bootstrap` (or `studyhub fetch --course <id>`).


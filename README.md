# StudyHub — локальная система учебной автоматизации (ТГУ iDO + InTime + Физра ВК)

Локальный модульный помощник для студентов ТГУ на **Windows 10/11**, **Linux** и **macOS** (Python 3.11+, проверено на Python 3.14).

**Принцип Zero-Token-First:** опрос Moodle, скачивание файлов, SHA-256 детектор тихих правок, расписание InTime с явными окнами и PNG-таблицей для Telegram, парсинг `.xlsx` физкультуры из ВК/общего фида, ручные дедлайны, утренняя карточка и мгновенные алерты по стоп-словам работают на чистом Python за **0 токенов LLM**.

**ИИ-агент — полностью опционален:** по умолчанию тумблер **«ИИ-агент»** в графической панели **выключен** — вся повседневная автоматизация (уведомления и компактная сводка новых сообщений Moodle, расписание, физра, дедлайны, утренняя карточка, обновления) работает за **0 токенов** и управляется мышкой.

---

## Быстрый старт за 5 минут (для одногруппников)

### 1. Скачай StudyHub и запусти установочный скрипт для своей ОС

Скачай репозиторий (`git clone https://github.com/ta1ren-dev/StudyHub.git` **или** кнопкой **Code → Download ZIP** и распакуй в удобную папку). При первом запуске GUI автоматически создаст локальные `config.yaml`, `.env`, `state/schedule_overrides.yaml` и `state/deadline_overrides.yaml` из шаблонов.

#### Windows 10 / 11
1. Установи **Python 3.11+** с [python.org](https://www.python.org/downloads/) (при установке поставь галочку **Add python.exe to PATH**).
   - *Windows 11:* скрипт сам обходит заглушку `python.exe` из Microsoft Store; если системные уведомления не всплывают, проверь режим **«Не беспокоить» / Focus Assist** в настройках Windows 11.
2. Дважды кликни **`scripts\setup.bat`**.
   - *(Если Windows SmartScreen покажет предупреждение «Система защитила ваш компьютер» — нажми **«Подробнее» → «Выполнить в любом случае»**; при любой ошибке лог пишется в `state\setup.log`.)*
   - Скрипт создаст `.venv`, установит зависимости, положит в корень ярлык **`StudyHub.lnk`** и откроет панель управления (без чёрного окна консоли).

#### Linux (Ubuntu / Debian, Arch, Fedora и др.)
1. Установи Python 3.11+, `venv`, `tkinter` и `notify-send` (`libnotify`) для своего дистрибутива:
   - **Ubuntu / Debian:** `sudo apt update && sudo apt install -y python3 python3-venv python3-tk libnotify-bin`
   - **Arch Linux:** `sudo pacman -S --needed python tk libnotify`
   - **Fedora:** `sudo dnf install -y python3 python3-tkinter libnotify`
2. Запусти в папке репозитория:
   ```bash
   bash scripts/setup.sh
   ```
   - Скрипт создаст `.venv`, установит зависимости, сгенерирует лаунчер **`StudyHub.desktop`** (и предложит добавить его в меню приложений) и откроет GUI.
   - Фоновый режим использует **`systemd --user`** (таймеры с `Persistent=true` — догоняют пропущенную сводку после сна). Если в системе нет `systemd --user`, StudyHub покажет готовые строки для `crontab -e`.

#### macOS (Apple Silicon и Intel)
1. Убедись, что установлен **Python 3.11+ с Tk 8.6+** (встроенный системный Apple Tk 8.5 несовместим с GUI):
   - через **Homebrew:** `brew install python@3.12 python-tk@3.12` (или `brew install python-tk`)
   - либо официальный установщик с [python.org/downloads/macos](https://www.python.org/downloads/macos/) (уже включает Tk 8.6+).
2. Открой **`scripts/setup.command`**:
   - При первом запуске из Finder нажми **ПКМ → Открыть** (чтобы пройти проверку macOS Gatekeeper).
   - Запасной способ через Терминал (если после распаковки ZIP сбросился бит `+x`):
     ```bash
     bash scripts/setup.command
     ```
   - Скрипт создаст `.venv`, установит зависимости, положит в корень лаунчер **`StudyHub.command`** и откроет GUI.
   - Фоновый режим использует **`launchd` LaunchAgents** (`~/Library/LaunchAgents/`), а системные уведомления приходят в Центр уведомлений macOS.

---

### 2. Заполни вкладки в GUI (по порядку)

#### Вкладка «Секреты»
Секреты хранятся строго в локальном `.env` (в режиме `merge` — сторонние ключи и комментарии не затираются).

1. **Токен Moodle (через SSO ТГУ):**
   - Войди в [https://lms.tsu.ru](https://lms.tsu.ru) в браузере, нажми `F12` → вкладка **Network** (Сеть) → включи галочку **Preserve log** (Сохранять журнал).
   - **Если используешь Firefox:** на главной панели вкладки «Сеть» нет отдельной галочки `Preserve log` — нажми на значок **шестерёнки (⚙) справа сверху** во вкладке «Сеть» и включи пункт **«Непрерывные логи» (`Persist Logs`)**.
   - Перейди в этой же вкладке по ссылке:
     ```text
     https://lms.tsu.ru/admin/tool/mobile/launch.php?service=moodle_mobile_app&passport=12345&urlscheme=moodlemobile
     ```
   - В списке Network кликни на запрос **`launch.php`** (со статусом `303`/`302`) → **Headers** → **Response Headers** → скопируй значение заголовка **`Location`** (`moodlemobile://token=<BASE64>`), вставь в поле под «Токен Moodle» и нажми **«Расшифровать»**.
2. **Личный Telegram-бот (у каждого студента — свой!):**
   - Напиши [@BotFather](https://t.me/BotFather) команду `/newbot`, скопируй токен в поле **«Токен ТГ бота»**.
   - Открой своего бота в Telegram и нажми **Start** (`/start`).
   - Если `api.telegram.org` не открывается без VPN — выбери ниже **HTTP / SOCKS5 прокси** (`socks5://...` или `http://...`) или **Cloudflare Worker** (инструкция ниже).
   - Нажми **«Определить»** рядом с **Chat ID в Telegram** — StudyHub сам подтянет твой ID из бота.
3. Нажми **«Сохранить»**.

#### Вкладка «Общее»
- **ИИ-агент** по умолчанию **выключен** (работа за 0 токенов). Если у тебя установлен `Antigravity`, `Claude Code`, `Codex` или `Gemini CLI`, включи тумблер и выбери нейронку из списка.
- **Тихие часы:** можно задать **несколько интервалов** (например, сон `23:00–07:30` + фокус `14:00–16:00`) — в это время Telegram приходит без звука, а системные уведомления ОС (Windows Toast / Linux `notify-send` / macOS) скрыты.
- **Режим каникул:** включается сам, если в расписании нет пар на 14 дней вперёд, и автоматически просыпается за 7 дней до начала занятий (либо переключается вручную тумблером).

#### Вкладка «Расписание»
1. Просто введи **номер своей группы** (например `932501`) и нажми **«Найти»** — StudyHub сам получит UUID из InTime API без DevTools!
2. Укажи свою базовую подгруппу (`а` / `б`) и исключения по предметам (например, `Иностранный язык` → `а` или `б4`).

#### Вкладка «Физ-ра» — работает БЕЗ ключа VK!
- Включи тумблер и выбери источник **«Авто»** или **«Общий фид (без ключа VK)»** (ссылка на ежедневный `pe_feed.json` уже настроена по умолчанию).
- Впиши своё отделение (`ЛФК`, `ОФП`, `СМГ`, `футбол`, `плавание` и т.д.), при желании — любимых преподавателей и уже посещённые в семестре занятия. Кнопка **«Проверить»** сверит фамилии с реальным расписанием и подскажет опечатки.

#### Вкладка «Moodle»
1. Нажми **«Загрузить курсы из iDO»**.
2. Отметь галочками «Деканат ИПМКН» и предметы текущего семестра, при желании задай короткие имена и нажми **«Сохранить»**.

---

### 3. Включи фоновый режим (вкладка «Другое»)
1. Нажми **«🔔 Тест уведомлений»** — проверь доставку в Telegram и системные уведомления ОС.
2. Переведи тумблер **«Работа в фоне»** (`Планировщик Windows` / `systemd (фон)` / `launchd (фон)`) в положение Вкл. — при первом включении StudyHub сам выполнит тихий `--bootstrap` (без спама старыми уведомлениями) и зарегистрирует фоновые задачи.

---

## Повседневное использование

### Мышкой в GUI (`StudyHub.lnk` / `StudyHub.desktop` / `StudyHub.command`) — без терминала и без ИИ
На вкладке **«Статус»** доступны:
- **`🏃 Я сходил на физру`** — записывает посещение, обновляет счётчик и скрывает оставшиеся окна физры недели после закрытия квоты `2/2`.
- **`📅 Отправить сетку в Telegram`** — шлёт тёмную PNG-таблицу расписания на неделю.
- **`☀ Отправить сводку`** — принудительно присылает утреннюю карточку (пары + окна + дедлайны + файлы).
- **`➕ Добавить дедлайн`** — добавляет ручной дедлайн в `state/deadline_overrides.yaml`.

На вкладке **«Другое»** — тумблер фонового режима, переключение журнала операций, **«Проверить и обновить StudyHub»** (безопасный `git pull` или ZIP-апдейт без затрагивания личных файлов) и **«🎓 Новый семестр»** (архив + сброс без затрагивания `.env`).

### Свободными фразами в чате Antigravity (если используешь ИИ)
Агент автоматически маршрутизирует запросы по [AGENTS.md](AGENTS.md):
- **Учебный сборщик** (`.agent/workflows/study-collector.md`): *«Готовлюсь к диффурам, выдай справочный»*, *«Что нового по БД с прошлого раза?»*
- **Правки расписания** (`.agent/workflows/schedule-override.md`): *«Завтра вторую пару отменили»*, *«В субботу можно не идти»*, *«Перенесли диффуры на пятницу в 302»*
- **Дедлайны и аудит** (`.agent/workflows/deadline-manage.md`): *«Препод по БД сказал сдать лабу 4 до пятницы»*, *«Проверь подозрительные дедлайны в Moodle»*, *«Закрыл c-01»*
- **Физкультура** (`.agent/workflows/pe-assistant.md`): *«Сегодня сходил на физру»*, *«Когда лучше сходить на ЛФК на этой неделе?»*
- **План на неделю** (`.agent/workflows/weekly-plan.md`): *«Прикинь план на неделю»*

### Основные CLI-команды

*(На Linux / macOS вместо `.\.venv\Scripts\studyhub.exe` используй `./.venv/bin/studyhub`.)*

| Задача | Команда |
| --- | --- |
| Открыть десктопный GUI | `.\.venv\Scripts\pythonw.exe -m studyhub ui` (Windows) / `./.venv/bin/python -m studyhub ui` (Linux/macOS) |
| Проверка конфига и `.env` | `.\.venv\Scripts\studyhub.exe config check` |
| Список / синк курса Moodle | `.\.venv\Scripts\studyhub.exe fetch --list-courses` / `--course "бд"` |
| Собрать `.md`-бандлы для NotebookLM | `.\.venv\Scripts\studyhub.exe bundle --course "бд" --plan plan.json` |
| Обновить расписание + `grid.md` + `grid.png` | `.\.venv\Scripts\studyhub.exe schedule sync` |
| Отправить PNG-сетку на неделю в Telegram | `.\.venv\Scripts\studyhub.exe schedule send --week [--next-week] [--with-md]` |
| Добавить правку расписания | `.\.venv\Scripts\studyhub.exe schedule override add-date --date 2027-02-15 --subject "матан" --status skip` |
| Физра: синк / импорт `.xlsx` / отметка / offset / статус | `.\.venv\Scripts\studyhub.exe pe sync` / `pe import file.xlsx` / `pe log` / `pe set-offset 12` / `pe status` |
| Дедлайны: список / добавить / Moodle пачкой / done / аудит | `.\.venv\Scripts\studyhub.exe deadline list` / `add ...` / `set-moodle --ids 101,102 --status ignored` / `done c-01` / `audit --json` |
| Компактный 0-токенный контекст недели | `.\.venv\Scripts\studyhub.exe plan context --days 7` |
| Утренняя сводка / тик монитора | `.\.venv\Scripts\studyhub.exe digest --dry-run` / `monitor run --no-llm --dry-run` |
| Проверить / установить обновление с GitHub | `.\.venv\Scripts\studyhub.exe update [--check-only]` |

---

## Если `api.telegram.org` недоступен без VPN (Cloudflare Worker за 2 минуты)

Бесплатного тарифа Cloudflare Workers (100 000 запросов/сутки) хватает с огромным запасом (StudyHub делает ~5–20 запросов в день):

1. Зайди в [dash.cloudflare.com](https://dash.cloudflare.com) → **Workers & Pages** → **Create** → **Start with Hello World!** (имя, например `tg-relay`).
2. Замени код воркера на:
   ```javascript
   export default {
     async fetch(request, env) {
       const url = new URL(request.url);
       if (!url.pathname.startsWith("/bot")) {
         return new Response("Not Found", { status: 404 });
       }
       if (env.PROXY_SECRET && request.headers.get("X-StudyHub-Secret") !== env.PROXY_SECRET) {
         return new Response("Forbidden", { status: 403 });
       }
       const target = new URL(url.pathname + url.search, "https://api.telegram.org");
       const headers = new Headers(request.headers);
       headers.delete("X-StudyHub-Secret");
       headers.delete("Host");
       return fetch(new Request(target, {
         method: request.method,
         headers,
         body: request.method === "GET" || request.method === "HEAD" ? undefined : request.body,
       }));
     },
   };
   ```
3. *(Рекомендуется)* В **Settings → Variables and Secrets** добавь секрет `PROXY_SECRET` (произвольная строка).
4. Нажми **Deploy**, скопируй URL `https://tg-relay.<поддомен>.workers.dev` и укажи его в GUI на вкладке **«Секреты»**:
   - в блоке **«Прокси для Telegram»** выбери **«Cloudflare Worker»**;
   - вставь URL воркера и строку **«Секрет прокси»** (та же строка, что `PROXY_SECRET`), затем нажми **«Сохранить»**.

---

## Подключение других агентов и внешнего секретаря

- **LLM CLI (Слой 2 монитора):** в `config.yaml -> llm.cli_command` поддерживаются `agy -p`, `claude -p`, `codex exec`, `gemini -p` (промпт всегда идёт через UTF-8 `stdin` без окон консоли).
- **Внешний агент-секретарь:** `output/schedule_agent.json` обновляется атомарно на 14–30 дней вперёд (детерминированные `id`, `blocks_time`, `pe_meta` для свободных окон физры, **без** синтетических слотов `Окно`).

---

## Для мейнтейнера: общий фид физкультуры (`pe-feed`) через GitHub Actions

Чтобы одногруппники получали актуальное расписание физкультуры ТГУ без создания собственного приложения в `dev.vk.com`:

1. Получи сервисный ключ доступа VK (Standalone / сервисный токен с доступом к чтению публичной стены `wall.get`).
2. Открой репозиторий на GitHub → **Settings → Secrets and variables → Actions → New repository secret**:
   - Name: `VK_ACCESS_TOKEN`
   - Secret: твой токен VK.
3. Workflow [`.github/workflows/update_pe_feed.yml`](.github/workflows/update_pe_feed.yml) запускается раз в сутки в `08:30 Asia/Tomsk` (и вручную через **Actions → Run workflow**), вызывает `studyhub pe build-feed --domain sportclubtsu` (строго 0 LLM, без `config.yaml`) и коммитит обновлённый `pe_feed.json` в отдельную ветку **`pe-feed`** (не засоряя `main`).
4. У всех пользователей в `config.example.yaml` уже прописан готовый URL:
   `https://raw.githubusercontent.com/ta1ren-dev/StudyHub/pe-feed/pe_feed.json`.

---

## Если что-то пошло не так (баг-репорты и диагностика)

- Все операционные ошибки и фоновые запуски пишутся в **`state/studyhub.log`** (ротация по 2 МБ, 3 архива; открыть папку в 1 клик можно кнопкой **«📂 Открыть папку логов»** на вкладке «Другое»). Все токены из `.env` и пароли прокси автоматически маскируются как `[REDACTED]`, поэтому при обращении с проблемой **прикладывай фрагмент `state/studyhub.log`** (всё равно мельком убедись, что там нет личных данных).
- Отключение фоновых задач: через тумблер **«Работа в фоне»** на вкладке «Другое» (на Windows также вручную `powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1 -Uninstall`, на Linux `systemctl --user disable --now studyhub-monitor.timer studyhub-digest.timer`, на macOS `launchctl bootout gui/$(id -u)/dev.studyhub.monitor` и `dev.studyhub.digest`).
- Разработка и тесты:
  ```powershell
  # Windows
  .\.venv\Scripts\pytest.exe
  .\.venv\Scripts\ruff.exe check src tests
  ```
  ```bash
  # Linux / macOS
  ./.venv/bin/pytest
  ./.venv/bin/ruff check src tests
  ```

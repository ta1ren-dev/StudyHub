# StudyHub — локальная система учебной автоматизации (ТГУ iDO + InTime)

Локальный модульный инструмент для студентов на **Windows 10** (Python 3.11+).

**Принцип Zero-Token-First:** опрос Moodle, скачивание файлов, SHA-256 детектор тихих правок, расписание InTime, защита от «ловушки правок» (PE Trap), утренняя сводка, мгновенные алерты по стоп-словам и сборка `.md`-бандлов для NotebookLM работают на чистом Python за **0 токенов LLM**.

LLM вызывается только в двух случаях:
1. **Слой 2 монитора** — один батч-запрос, только когда реально пришли новые сообщения Moodle (с предохранителем квоты > 15 сообщений).
2. **«Учебный сборщик»** — по твоему запросу в Antigravity (агент читает только компактный `manifest.json`, а Python собирает `.md`-бандлы).

---

## Быстрый старт за 10 минут

### 1. Клонирование и виртуальное окружение (Windows 10)

Требуется **Python 3.11+** (проверено вплоть до Python 3.14).

```powershell
git clone https://github.com/ta1ren-dev/StudyHub.git
cd StudyHub

python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"
```

Скопируй шаблоны конфигов (реальные файлы в `.gitignore` и никогда не попадут в Git):

```powershell
Copy-Item .env.example .env
Copy-Item config.example.yaml config.yaml
Copy-Item state\schedule_overrides.example.yaml state\schedule_overrides.yaml
```

---

### 2. Получение `MOODLE_TOKEN` в ТГУ iDO (через SSO)

ТГУ использует вход через `TSU.Accounts` (SSO), поэтому токен мобильного API получают через `launch.php`:

1. Открой браузер (Chrome/Edge), войди в [https://lms.tsu.ru](https://lms.tsu.ru) под своим аккаунтом ТГУ.
2. Нажми `F12` → вкладка **Network** (Сеть) → включи галочку **Preserve log** (Сохранять журнал).
3. Перейди в адресной строке на:
   ```text
   https://lms.tsu.ru/admin/tool/mobile/launch.php?service=moodle_mobile_app&passport=12345&urlscheme=moodlemobile
   ```
4. Браузер попытается открыть ссылку вида `moodlemobile://token=<BASE64_СТРОКА>` (на странице или в консоли/вкладке Network в заголовке `Location` последнего ответа). Скопируй всё, что идёт **после `token=`**.
5. Расшифруй Base64 **строго локально** в PowerShell (никогда не вставляй токен на онлайн-сайты Base64!):
   ```powershell
   $b64 = "<ВСТАВЬ_BASE64_ПОСЛЕ_token=>"; $b64 += "=" * ((4 - $b64.Length % 4) % 4); ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($b64)) -split ":::")[1]
   ```
6. Полученную 32-символьную строку запиши в `.env` в поле `MOODLE_TOKEN=...`.

> **Безопасность:** StudyHub отправляет `wstoken` / `token` строго в теле HTTP POST-запроса (никогда в URL) и маскирует все секреты из `.env` в логах (`state/studyhub.log`) и traceback.

---

### 3. Получение `group_id` в InTime и настройка подгрупп

1. Открой [https://intime.tsu.ru](https://intime.tsu.ru), выбери свою группу.
2. Нажми `F12` → **Network** → фильтр `Fetch/XHR` → обнови страницу.
3. Найди запрос `group?id=...&dateFrom=...&dateTo=...` и скопируй UUID из параметра `id=` (например, для группы `932501` это `700fdf13-3b8c-11f0-9dca-6cb3110a6d8e`).
4. Впиши его в `config.yaml` в `schedule.group_id` и укажи свои подгруппы:
   ```yaml
   schedule:
     group_id: "700fdf13-3b8c-11f0-9dca-6cb3110a6d8e"
     horizon_days: 14
     optional_blocks_time: false
     subgroups:
       default: "а"                 # твоя основная подгруппа ("а" / "б" / null = все)
       by_subject:
         "Иностранный язык": "а"    # или "б4", если ты во второй подгруппе английского
         "физической культуре": "Ф" # "Ф" — оставить физру; "none" — скрыть заглушку InTime
       unmatched_policy: "keep_and_warn"
     pe_group: null                 # резерв под Этап 2 (физкультура из ВК)
   ```

> **Почему важен `by_subject`:** в InTime ТГУ нестандартные теги подгрупп вроде `(б4)` на английском и `(Ф)` на физкультуре помечены `isSubgroup: true`. При `unmatched_policy: "keep_and_warn"` StudyHub не выкинет такие пары молча, а оставит их с предупреждением, пока ты не пропишешь правило.

---

### 4. Личный Telegram-бот (через `@BotFather`)

**У каждого одногруппника должен быть свой личный бот.** Нельзя шарить один `TELEGRAM_BOT_TOKEN` на группу: бот шлёт сообщения в один `TELEGRAM_CHAT_ID`, а общий токен даёт доступ ко всей переписке и быстро упрётся в лимиты Telegram.

1. Напиши [@BotFather](https://t.me/BotFather) команду `/newbot`, придумай имя (например, `My StudyHub Bot`) и username — скопируй токен в `.env` → `TELEGRAM_BOT_TOKEN=...`.
2. Открой своего нового бота и нажми **Start** (`/start`) — без этого бот не сможет написать тебе первым.
3. Узнай свой числовой `chat_id` через [@userinfobot](https://t.me/userinfobot) (или открыв `https://api.telegram.org/bot<TOKEN>/getUpdates` после `/start`) и впиши его в `.env` → `TELEGRAM_CHAT_ID=...`.

#### Если `api.telegram.org` недоступен без VPN (Cloudflare Worker за 2 минуты)

StudyHub шлёт ~5–20 исходящих запросов в сутки — бесплатного тарифа Cloudflare Workers (100 000 запросов/сутки) хватает с огромным запасом.

1. Зайди в [dash.cloudflare.com](https://dash.cloudflare.com) → **Workers & Pages** → **Create** → **Create Worker** (любое имя, например `tg-relay`).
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
3. *(Рекомендуется)* В **Settings → Variables and Secrets** добавь секрет `PROXY_SECRET` (любая случайная строка), чтобы чужие не могли использовать твой Worker.
4. Нажми **Deploy**, скопируй URL вида `https://tg-relay.<поддомен>.workers.dev` и пропиши:
   - в `config.yaml` → `notifiers.telegram.api_base_url: "https://tg-relay.<поддомен>.workers.dev"`;
   - в `.env` → `TELEGRAM_PROXY_SECRET=<твоя_случайная_строка>`.
5. Проверь доставку: `.\.venv\Scripts\studyhub.exe monitor test-notify`.

---

### 5. Обязательный чеклист перед включением фона

Выполни шаги строго по порядку:

```powershell
# 1. Проверь валидность config.yaml, наличие ключей в .env и бинарь LLM
.\.venv\Scripts\studyhub.exe config check

# 2. Посмотри список активных курсов Moodle и их ID
.\.venv\Scripts\studyhub.exe fetch --list-courses
```

3. **Обязательно заполни `moodle.tracked_courses` в `config.yaml`** (укажи 5–8 ID или названий курсов текущего семестра + обязательно `5605` «Деканат ИПМКН», если ты с ИПМКН). В iDO ТГУ большинство старых курсов не имеют `enddate` и числятся активными — без `tracked_courses` монитор будет сканировать ~20+ курсов и сотни лишних файлов.
   ```yaml
   moodle:
     active_only: true
     tracked_courses:
       - 5605   # Деканат ИПМКН
       - 6634   # Дифференциальные и разностные уравнения
       - 5874   # Базы данных
       - 6342   # Вычислительная математика
     course_aliases:
       диффуры: 6634
       бд: 5874
       вычмат: 6342
   ```

```powershell
# 4. Проверь расписание (создаст output/schedule_human.md и output/schedule_agent.json)
.\.venv\Scripts\studyhub.exe schedule sync
.\.venv\Scripts\studyhub.exe schedule show

# 5. Протестируй живую доставку в Telegram и Windows 10 Toast
.\.venv\Scripts\studyhub.exe monitor test-notify

# 6. Проверь утреннюю карточку (0 токенов, без отправки)
.\.venv\Scripts\studyhub.exe digest --dry-run

# 7. ВАЖНО: сделай тихий первый bootstrap (0 алертов, 0 вызовов LLM),
#    чтобы десятки старых непрочитанных уведомлений в iDO не улетели в Telegram!
.\.venv\Scripts\studyhub.exe monitor run --bootstrap

# 8. Зарегистрируй скрытые фоновые задачи в Планировщике Windows (без мигающих окон консоли)
powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1
```

Чтобы в любой момент полностью удалить фоновые задачи из Планировщика Windows:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1 -Uninstall
```

---

## Ежедневное использование

### В чате Antigravity (свободным текстом, без заучивания команд)

Агент автоматически распознаёт намерения по правилам из [AGENTS.md](AGENTS.md):
- **«Учебный сборщик»** (`.agent/workflows/study-collector.md`):
  - *«Готовлюсь к диффурам, выдай справочный»*
  - *«Собери материалы по БД для NotebookLM и накидай план»*
- **Правки расписания** (`.agent/workflows/schedule-override.md`):
  - *«Завтра вторую пару отменили»*
  - *«В субботу можно не идти на предпринимательство»*
  - *«На ближайшие 3 вторника физру пропускаю, но 19 числа обязательно иду»*
  - *«Перенесли диффуры на пятницу 14:45 в 302 (2)»*

### Основные CLI-команды

| Задача | Команда |
| --- | --- |
| Проверка конфига и `.env` | `.\.venv\Scripts\studyhub.exe config check` |
| Список курсов Moodle | `.\.venv\Scripts\studyhub.exe fetch --list-courses` |
| Скачать/обновить курс + `manifest.json` | `.\.venv\Scripts\studyhub.exe fetch --course "диффуры"` |
| Собрать `.md`-бандлы по плану | `.\.venv\Scripts\studyhub.exe bundle --course "диффуры" --plan plan.json` |
| Обновить расписание + экспорт | `.\.venv\Scripts\studyhub.exe schedule sync` |
| Показать пары на сегодня / неделю | `.\.venv\Scripts\studyhub.exe schedule show --today` / `--week` |
| Разовая правка даты | `.\.venv\Scripts\studyhub.exe schedule override add-date --date 2027-02-15 --subject "матан" --status skip` |
| Постоянное якорное правило | `.\.venv\Scripts\studyhub.exe schedule override add-rule --id pe-tue --weekday tuesday --time 10:35 --subject "физической культуре" --status skip` |
| Очистить просроченные правки | `.\.venv\Scripts\studyhub.exe schedule override prune` |
| Один тик монитора (без LLM / dry-run) | `.\.venv\Scripts\studyhub.exe monitor run --no-llm --dry-run` |
| Утренняя сводка (принудительно) | `.\.venv\Scripts\studyhub.exe digest --force` |
| Smoke-тест LLM-адаптера | `.\.venv\Scripts\studyhub.exe llm test` (или `--no-llm`) |

---

## Подключение других агентов

### Переключение LLM CLI (Слой 2 монитора)

В `config.yaml` в секции `llm:` можно указать любой поддерживаемый CLI-агент — промпт всегда передаётся через UTF-8 `stdin` без окон консоли (`CREATE_NO_WINDOW`):

```yaml
llm:
  enabled: true
  provider: "cli"           # или "mock" для работы полностью за 0 токенов
  cli_command: "agy -p"     # варианты: "agy -p", "claude -p", "codex exec"
  timeout_seconds: 120
```

- `agy -p` автоматически нормализуется в `--input-format text --output-format text --disable-slash-commands --print-timeout <N>s` для стабильного чтения UTF-8 из `stdin`.
- `claude -p` читает UTF-8 из `stdin` напрямую.
- `codex exec` автоматически дополняется `-` для чтения из `stdin`.
- Если LLM недоступен или превысил таймаут, Слой 1 (срочные стоп-слова) всё равно сработает мгновенно, а по остальным сообщениям придёт сырая сводка.

### Интеграция с внешним агентом-секретарём (`output/schedule_agent.json`)

При каждом `schedule sync` и тике монитора StudyHub атомарно обновляет строго типизированный файл **`output/schedule_agent.json`** на 14–30 дней вперёд:

- Детерминированные `id` событий (`intime:<uuid>` / `custom:...`) — внешний агент может строить стабильный дифф.
- `start_iso` / `end_iso` с явным смещением `+07:00` (`Asia/Tomsk`).
- `status`: `mandatory | normal | optional | skip` и готовый булев флаг **`blocks_time`** (`false` для `skip`, настраивается через `schedule.optional_blocks_time` для `optional`).
- `is_stale` + `stale_warning` (если InTime лежал и отдан кэш) и `warnings[]` (алерты PE Trap и несопоставленных подгрупп).

---

## Диагностика и разработка

- **Логи работы:** `state/studyhub.log` (ротация по 2 МБ, 3 архива, все токены замаскированы как `[REDACTED]`).
- **Защита от наложения тиков:** `state/monitor.lock` (если ПК завис или процесс упал, старый lock старше 15 минут снимается автоматически).
- **Антиспам при массовых рассылках вуза:** `seen_content_hashes` в `state/monitor_state.json` (TTL 72 часа: длинные объявления >50 символов дедуплицируются глобально по всем курсам; короткие ≤50 символов — с учётом `course_id` и автора).
- **Тесты и линтер:**
  ```powershell
  .\.venv\Scripts\pytest.exe
  .\.venv\Scripts\ruff.exe check src tests
  ```

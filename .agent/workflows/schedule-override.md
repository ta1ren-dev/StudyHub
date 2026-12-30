---
description: "Управление правками расписания одной фразой: разовые переносы/отмены, очереди на несколько недель вперёд, якорные правила с защитой от PE Trap и пересборка расписания."
---

# Workflow: Управление правками расписания (Schedule Override)

> **CLI:** на Windows — `.\.venv\Scripts\studyhub.exe` (Python: `.\.venv\Scripts\python.exe`), на Linux/macOS — `./.venv/bin/studyhub` (Python: `./.venv/bin/python`).

Выполняй этот сценарий при свободных запросах пользователя на изменение расписания: отмена пары, перенос на другую дату/аудиторию, пометка «по желанию» / «обязательно» / «пропуск», очередь правок на несколько недель вперёд или постоянное правило по дню недели (например: *«Завтра вторую пару отменили»*, *«В субботу можно не идти»*, *«На ближайшие 3 вторника физру скипаю, а 19 числа обязательно приду»*).

## Шаг 1. Проверь точную текущую дату и время (`Asia/Tomsk`)
Никогда не угадывай даты в уме для слов «завтра», «послезавтра», «в эту субботу», «через 2 вторника». Всегда сначала проверь системное время в часовом поясе `Asia/Tomsk`:
```powershell
.\.venv\Scripts\python.exe -c "from datetime import datetime; from zoneinfo import ZoneInfo; now = datetime.now(ZoneInfo('Asia/Tomsk')); print(now.strftime('%Y-%m-%d %A %H:%M %Z'))"
```

## Шаг 2. Сверь реальные названия предметов и слоты
Перед добавлением правки проверь точные названия предметов и время начала пар в `output/schedule_agent.json` (или через `studyhub schedule show --week`).
- Если `output/schedule_agent.json` отсутствует или не покрывает нужные пользователю даты, сначала выполни:
  ```powershell
  .\.venv\Scripts\studyhub.exe schedule sync --days 30
  ```
- Посмотри реальное поле `subject` и `start_iso` (в InTime ТГУ, например, физкультура называется `Элективные дисциплины по физической культуре и спорту` и начинается в `10:35` — поэтому якорь должен быть `"физической культуре"`, а не `"Физическая культура"`!).

## Шаг 3. Выбери нужную CLI-команду и внеси правки
Используй атомарные CLI-команды (не редактируй `state/schedule_overrides.yaml` вручную, если можно сделать через CLI):

1. **Разовая правка на дату (`queue`):**
   ```powershell
   .\.venv\Scripts\studyhub.exe schedule override add-date --date YYYY-MM-DD --subject "<подстрока_или_regex>" --status skip|optional|normal|mandatory [--time HH:MM] [--type lecture|practice|lab|other] [--room "<новая_ауд>"] [--note "<пояснение>"]
   ```
2. **Очередь правок на несколько недель вперёд:**
   - Вычисли точные даты `YYYY-MM-DD` для каждой упомянутой недели (проверив календарь через Python, не на глаз).
   - Выполни `add-date` для каждой даты по очереди (для переноса на другой день: `add-date --status skip` на старую дату + `add-custom` на новую дату/время/аудиторию).
3. **Дополнительная или перенесённая пара (`custom_events`):**
   ```powershell
   .\.venv\Scripts\studyhub.exe schedule override add-custom --date YYYY-MM-DD --start HH:MM --end HH:MM --subject "<предмет>" [--type practice] [--room "<ауд>"] [--teacher "<ФИО>"] [--status mandatory] [--note "<пояснение>"]
   ```
4. **Постоянное правило по дню недели (`recurring_rules` с защитой от PE Trap):**
   - Всегда задавай `--subject` (обязательный якорь) и по возможности `--time HH:MM` (якорь слота — при подмене предмета вузом правило проигнорируется и пришлёт критический алерт PE Trap!).
   ```powershell
   .\.venv\Scripts\studyhub.exe schedule override add-rule --id "<уникальный-slug>" --weekday monday..sunday --time HH:MM --subject "<якорь_предмета>" --status skip|optional|normal|mandatory [--until YYYY-MM-DD] [--note "<пояснение>"]
   ```
5. **Очистка просроченных дат (по запросу):**
   ```powershell
   .\.venv\Scripts\studyhub.exe schedule override prune
   ```

## Шаг 4. Пересобери локальное расписание
Сразу после добавления правок пересобери `output/schedule_human.md` и `output/schedule_agent.json`:
```powershell
.\.venv\Scripts\studyhub.exe schedule sync --offline
```
*(Если правка добавлена на даты дальше текущего кэша в `state/schedule_upstream.json`, выполни живой `.\.venv\Scripts\studyhub.exe schedule sync --days 30`.)*

## Шаг 5. Покажи пользователю результат для подтверждения
Прочитай обновлённый фрагмент `output/schedule_human.md` (только затронутые даты) и покажи его пользователю:
- перечисли, какие именно правила/даты добавлены;
- покажи, как затронутые пары теперь выглядят в расписании (статус `Пропуск` / `По желанию` / `Обязательно`, `blocks_time`, новая аудитория);
- если при пересборке сработал PE Trap или предупреждение по подгруппам — обязательно выдели это отдельно.

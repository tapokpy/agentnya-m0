# Карта Тифона и панели Олимпа — факты, R11–R13

Дата: 2026-12-06. Режим: **только чтение** (SSH на `olimp-01`, `docker exec` в
`agentnya-typhon`, `curl` к локальным портам, чтение исходников образа
`hermes-agent:2026.12.06-p0-04-0600`). Платных запросов не было: все обращения к
API-серверу либо без ключа (401), либо с заведомо пустым телом (400 `Missing 'input' field`)
— прогон не создавался. Конфигурация не менялась, контейнеры не перезапускались.

Секреты в документе не приводятся: только имена переменных, длины и хеши.

---

## 1. Реальный API Hermes на Тифоне

API-сервер **уже работает** внутри контейнера и слушает только петлевой интерфейс:

```
127.0.0.1:8642   hermes api_server (gateway run под s6)
127.0.0.11:...   docker DNS
127.0.0.1:45791  служебный сокет-порт
```

`GET /health` отвечает без авторизации: `{"status": "ok", "platform": "hermes-agent"}`.
Всё остальное — с `Authorization: Bearer <API_SERVER_KEY>`.

**Источник ключа.** `API_SERVER_KEY` **не** в окружении процесса: он лежит в
`/opt/data/.env` (1 строка, значение 64 символа) и читается через `get_secret`.
Пустой заголовок или чужой ключ дают `401 {"code": "gateway_auth_failed"}`.

Полная таблица маршрутов (из `api_server.py:64-70` в образе):

| Метод | Путь | Назначение |
| --- | --- | --- |
| POST | `/v1/runs` | запуск хода, `Idempotency-Key` |
| GET | `/v1/runs/{run_id}` | состояние прогона |
| GET | `/v1/runs/{run_id}/events` | SSE-поток событий |
| POST | `/v1/runs/{run_id}/approval` | ответ на запрос подтверждения |
| POST | `/v1/runs/{run_id}/steer` | правка хода на ходу |
| POST | `/v1/runs/{run_id}/stop` | остановка |
| POST | `/v1/runs/{run_id}/resolve-unknown` | ручное закрытие неопределённого исхода |
| GET | `/v1/models`, `/v1/capabilities`, `/v1/skills`, `/v1/toolsets` | справочные |
| POST | `/v1/chat/completions`, `/v1/responses` | Chat Completions-совместимые |

Маршрута «отправить сообщение в Telegram» в таблице **нет** (см. раздел 3).

### Запрос прогона

Тело: `input` (равнозначные синонимы `message`, `text`). Пустой `input` → `400
{"message": "Missing 'input' field"}` — проверено живьём, прогон не создаётся.
Идемпотентность: заголовок `Idempotency-Key` (`api_server_openai_routes.py:1120`),
ответ `202 {run_id, status, replayed}` + заголовок `Idempotency-Replayed`.

### Формат usage (проверено в образе)

`_USAGE_FIELDS` (`api_server_runs.py:130-135`) — ровно пять ключей:

```
input_tokens   ← session_prompt_tokens
output_tokens  ← session_completion_tokens
total_tokens   ← session_total_tokens
cache_read_tokens  ← session_cache_read_tokens
cache_write_tokens ← session_cache_write_tokens
```

`_run_usage()` (`:913`) читает их с **агента прогона**, а не с живого чат-агента: в
`/v1/runs` на каждый прогон создаётся новый агент (`_create_agent`), поэтому это
расход хода, а не lifetime-сумма. Нечисловой/отсутствующий счётчик отдаётся как `0`.

Модель, которая отвечала, берётся из `runtime: {provider, model}` (`_served_runtime`,
`:923-928`); поле `model` в записи прогона только повторяет запрос. Поэтому «отчёт
принят» допустим лишь при непустой `runtime.model` — иначе это не подтверждение.

В Chat Completions-совместимых маршрутах те же числа называются `prompt_tokens /
completion_tokens / total_tokens` (`api_server.py:610-616`). В плагине `budget-gate`
учёт ведётся по `cache_read_tokens / input_tokens / cache_write_tokens / output_tokens`
— то есть по тому же источнику, что и `/v1/runs`.

**Что из этого исправлено в Mini App (`server/core.py`):**

- `_usage()` принимает только этот формат и требует `total >= input + output`;
  пустой/частичный/отрицательный/нечисловой ответ → `None` → бюджет `unknown`, а не `0`;
- отчёт (`_stage_report`) уходит только по подтверждённому usage и непустой модели;
  `cache_write_tokens` больше не теряется, `cache_read` не превышает `input`;
- `ReserveRequest.est_output_tokens` (по умолчанию 4000) уходит в панель — без него
  панель бронировала только вход.

## 2. Единственный владелец учёта бюджета

Владелец — **агент, плагин `budget-gate`**, а не Mini App.

Живые подтверждения (02:5x UTC):

```
hermes plugins list --plain --no-bundled
  enabled      user     1.0.0    budget-gate

GET /agents/me   (X-Agent-Token из секрета тенанта)
  {"id": 4, "slug": "typhon", "name": "Тифон", "model": "deepseek-flash"}

GET /budget
  {"date": "2026-12-06", "limit_usd": 1.0, "spent_usd": 0.115309,
   "reserved_usd": 0.001582, "left_usd": 0.883109, "pct": 11.7, "blocked": false}
```

Токен Тифона в панели и токен в окружении агента совпадают (SHA-256 `87717ae5…`);
`SIDECAR_URL = http://172.20.0.1:8791` без учётных данных в URL.

Плагин `budget-gate` (`provides_hooks: pre_llm_call, post_api_request, post_llm_call`)
делает всё, что делает учёт:

- `pre_llm_call` → `POST /budget/reserve {turn_id, model, est_input_tokens,
  est_output_tokens}`; `429 budget_exhausted` или недоступная панель → ответ не
  отправляется (fail-closed), человек получает понятную фразу;
- `post_api_request` копит `cache_read_tokens`, `input_tokens + cache_write_tokens`,
  `output_tokens` по `turn_id`;
- `post_llm_call` → один `POST /usage {turn_id, cache_hit_tokens, cache_miss_tokens,
  completion_tokens}` и `POST /messages {turn_id, channel, user_chars, answer_chars}`.

`turn_id` — ключ идемпотентности всей цепочки; панель пишет деньги ровно один раз
на `turn_id` и дубль возвращает как `duplicate: true`.

**Вывод для Mini App: режим `agent` (по умолчанию), собственный reserve/report
выключен.** Двойной учёт (Mini App + плагин) запрещён: он бы взял вторую бронь и
второй расход на тот же ход. Mini App показывает состояние из `GET /budget`
(только чтение) и не пишет в `budget_holds`/`usage_log`.

Контракт панели, который Mini App обязан понимать (сверено с `panel/sidecar.py`):

| Маршрут | Ответ | Особенность |
| --- | --- | --- |
| `POST /budget/reserve` | `{ok: true, est_usd, duplicate, spent_usd, left_usd, pct}` | `est_usd` агента игнорируется, считается `max_cost_usd(model, tin, tout)`; нужны оба счётчика; `429 budget_exhausted`, `503 budget_unavailable` |
| `POST /usage` | `{cost_usd, phase, auto_stop, model, breakdown, spent_today_usd, left_today_usd}` | **без `ok`**; пустой ответ — не успех; `409 turn_id_required / no_hold` |
| `POST /messages` | `{ok: true, id, cost_usd}` | тексты не хранятся, только длины |

**Ловушка, на которой мы спотыкались:** `SIDECAR_TOKEN` есть в окружении агентских
процессов (32 символа), но **не** в окружении обычной `docker exec` оболочки — оттуда
любой запрос к панели даёт `401 {"error": "нужен корректный токен панели"}`. Это не
расхождение токенов, а пустая переменная в шелле. Диагностика — по SHA-256, не по
значению.

## 3. Доставка через Telegram gateway

В API-сервере **нет** маршрута отправки сообщения: `send_message` намеренно не
является модель-инструментом (`gateway/outbound/send.py`), а HTTP-таблица содержит
только `runs / models / skills / toolsets / chat / responses`. Значит «доставка» —
это отдельный узкий адаптер, а не «агент сам написал в чат».

Фактический механизм в образе — CLI `hermes send` (тот же файл `send.py`, cron-доставка
и kanban-нотификатор используют те же helpers):

```
hermes send --to telegram:<chat_id> --json "<текст>"
```

Проверено без отправки: `hermes send --list` показывает единственную цель
`telegram:Николай (dm)`; `--json` отдаёт результат адаптера с `message_id`
(в `senders.py:266` и соседних ветках). Кода возврата: `0` — доставлено, `1` —
ошибка доставки, `2` — ошибка вызова.

Чего у CLI **нет**: ключа идемпотентности. Поэтому правила для Mini App:

1. `operation_id` (он же `turn_id` цепочки) — единственный идентификатор доставки;
   в своей БД Mini App пишет `delivery_receipt` (operation_id → message_id/ошибка);
2. перед повтором — чтение своего receipt, а не повторная отправка;
3. таймаут/нечитаемый ответ → `delivery_status = "unknown"` и запись в `reconcile`,
   **без** автоматического повтора: двойное сообщение человеку дороже, чем задержка;
4. стиль/настройки помечаются применёнными (`applied`) только после `sent`
   (сейчас ставится `pending_delivery` — этого и требует R12).

Проверка «доставка работает» без отправки в чат: `hermes send --list` (цель на месте),
`hermes send --json --to telegram:<id>` — с уже согласованным тестовым текстом.

## 4. Применение персональных настроек

Ключевой факт из образа: блок памяти в системный промпт берётся из **снимка на момент
создания агента** (`tools/memory_tool_store.py:655-658`: «Frozen load-time snapshot (NOT
live state — mid-session writes don't touch it, preserving the prefix cache)»).
Перечитывание — только при пересборке промпта (компакция, новый агент).

Отсюда честная схема для Mini App:

- **Прогон через API** (`/v1/runs`) создаёт **нового** агента на каждый запрос, поэтому
  файл настроек читается сразу — «следующий ход» видит новые настройки без перезапуска;
- **живой Telegram-чат** держит долгоживущий агент: запись файла в середине сессии
  подхватится только после пересборки (рестарт гейтвея или сброс сессии). Поэтому
  «применено» нельзя выдавать по одному успешному прогону — нужен version ack и
  отдельная проверка в обычном чате.

Безопасный порядок применения (реализуемо без правок конфигурации Тифона):

1. настройки живут в БД Mini App с версией (уже есть, оптимистичная блокировка);
2. запись в файл агента — атомарно: `tmp` + `os.replace`, предыдущая версия рядом
   (`*.prev`), в тексте маркер `<!-- prefs:version=N -->`;
3. содержимое проверяется по белому списку полей и длине, никакой исполняемой
   разметки — файл читает модель;
4. **ack**: после записи файл читается обратно, версия из маркера сравнивается с
   ожидаемой; совпало → `applied_version`, не совпало/ошибка → `application_status =
   "failed"` и откат на `*.prev`;
5. проверка «дошло до живого чата» — отдельный обычный ход без расхода (см. протокол,
   шаг 6): тот же вопрос, что и до правки, и сверка, изменился ли стиль ответа.

Пока запись в файлы запрещена, в коде остаётся только честный статус
`pending_delivery` — ложное «applied» ревьюер справедливо не принимает.

## 5. Что исправлено по R11–R13 (в этой ветке)

| Замечание | Что сделано | Чем проверено |
| --- | --- | --- |
| R11.1 верхняя оценка брони | `est_output_tokens` (по умолчанию 4000) в запросе резерва; ноль заменяется на 1 | `test_r09_reserve_uses_panel_contract` требует `> 0` |
| R11.2 формат usage | строгий разбор пяти полей + `total >= input + output`; нет данных → `unknown`, а не `0`; отчёт запрещён без подтверждённой модели | `test_r09_missing_usage_is_unknown_not_zero`, `test_r09_usage_requires_cost_not_flag`, `test_r09_messages_requires_ok_and_id` |
| R11.2 один владелец | `BudgetGateway.owns_accounting`, режим `agent` (по умолчанию) / `own`; учёт хода одним `turn_id` | контракт + живая сверка `/agents/me`, `/budget` |
| R11.3 готовность | `readiness()` на реальных пробах (`executor.probe()`, `budget.probe()`, доставка, воркеры), кеш `_probe_cache`; в live при непройденных пробах приём платного действия закрыт (`503 SERVICE_UNAVAILABLE`), повтор известного ключа читается; `StubExecutor.probe() = False` | `test_r11_execute_not_ready_spends_nothing` (0 резервов, 0 прогонов), `test_r11_repeat_of_known_operation_reads_while_not_ready` |
| R12 доставка | `send` → `unknown` без повтора + `reconcile(delivery)`; `applied` только по `sent` | `test_r12_delivery_unknown_keeps_prefs_pending` |
| R12 run_id | сохраняется сразу после ответа `/v1/runs` (`on_started`), пишется под арендой | `test_r11_run_id_saved_right_after_accept` |
| R12 CLI | `--queue-max`, `--stop-timeout`, `--budget-mode` передаются в `build_service` | запуск с ключами |
| R12 demo/live | `meta.mode` + `Store.bind_mode()`: одна база — один режим, при расхождении старт отказ | `test_r12_one_db_one_mode` |
| R12 cleanup | удаляются только операции с подтверждённым бюджетом и без открытой сверки | `test_r13_cleanup_keeps_evidence` |
| R13 аренда | продление по таймауту прогона (`lease_ttl = max(ttl, run_timeout*2+60)`), CAS-переходы стадий, сохранение `run_id` под арендой | `test_r10_lease_takeover_midrun_is_unknown_for_execution`, `test_r13_cleanup_keeps_unknown_evidence` |

Тесты на этой ветке:

```
python3 tests/test_m1.py        # 55 тестов: 54 passed, 0 failed, 1 skipped (B12)
python3 tests/test_r07_r10.py   # 34 теста: OK (R07–R13)
```

## 6. Протокол точной проверки (всё, кроме шага 6, — без денег)

Все команды выполняются с `olimp-01`, режим только чтение.

1. **Контейнер и образ**
   `docker ps --filter name=agentnya-typhon --format '{{.Image}} {{.Status}} {{.RunningFor}}'`
   → образ и время старта; `docker inspect -f '{{.RestartCount}}' agentnya-typhon` → `0`.
2. **API-сервер живой и закрыт**
   `docker exec agentnya-typhon curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8642/health` → `200`;
   тот же запрос к `/v1/runs` **без ключа** → `401`; с ключом и `-d '{}'` → `400 Missing 'input' field`
   (прогон не создан, расход `0`).
3. **Учёт закреплён за агентом**
   `hermes plugins list --plain --no-bundled` → строка `enabled user 1.0.0 budget-gate`;
   `GET /agents/me` с токеном тенанта → `{"slug": "typhon"}`;
   `GET /budget` → `limit_usd 1.0`, `blocked false`, `reserved_usd` меняется на ходах.
4. **Доставка готова, но не стреляет**
   `hermes send --list` → `telegram:Николай (dm)`; `hermes send --help` — без отправки.
5. **Настройки применяются только при сборке агента**
   чтение `tools/memory_tool_store.py:655-658` и `agent/agent_init.py:1139` → снимок;
   вывод: следующий прогон `/v1/runs` видит новые настройки, живой чат — после пересборки.
6. **Один живой сквозной запрос (только после согласования)**
   - окно: `GET /budget` до и после; ожидаем ровно один новый `usage_log` за ход;
   - запрос: `POST /v1/runs` с `Idempotency-Key: b12-<дата>` и `input` = согласованный
     текст; заголовок `Authorization: Bearer` — на стороне Тифона, не в чате;
   - ожидание: `202 {run_id, status}`, затем `GET /v1/runs/{run_id}` → `succeeded`,
     `usage` с ненулевым `input_tokens`, `runtime.model = deepseek-flash`;
   - доставка: `hermes send --to telegram:<chat_id> --json` → `message_id`, одно сообщение
     (сверить `messages` в панели: `+1` строка, `turn_id` тот же);
   - бюджет: `spent_usd` вырос на `cost_usd` этого `turn_id`, `reserved_usd` вернулся
     к исходному порядку, дублей нет (`duplicate` не появлялся);
   - контроль обычного чата: до/после — тот же вопрос в живом Telegram-чате, ответ
     не изменился (настройки не писались), рестартов не было.

**Откат** (только Тифон, по отдельному разрешению): доставку выключить удалением
`delivery` из `make_server(...)`; исполнителя вернуть на `StubExecutor`; файл настроек
— `*.prev`; состояние базы Mini App не трогать (`meta.mode` не даст смешать demo/live).

## 7. Что осталось невозможным без разрешения

- B12 (живой сквозной запрос) — нужен один платный ход; ждёт согласования.
- Запись персональных настроек в файл агента — запрещена, поэтому статус
  `pending_delivery` остаётся честным.
- Проверка «стиль виден в обычном Telegram-чате» — требует пересборки агента
  (рестарт) либо подтверждения, что это отдельный шаг.
- B14 (полный каталог сайта) — следующая очередь, вне текущей правки.

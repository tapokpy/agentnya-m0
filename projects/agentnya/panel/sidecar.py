#!/usr/bin/env python3
"""Сайдкар панели Олимпа: три агента, ключи и учёт денег.

Запускается на 127.0.0.1:8791, наружу не смотрит. Браузер ходит сюда только
через прокси webui: /api/extensions/olimp-panel/sidecar/*.

Маршруты:
  GET    /health            — жив ли
  GET    /agents            — агенты, лимит и расход в долларах
  GET    /prices            — прайс DeepSeek, по которому считаем
  POST   /agents            — создать агента (имя, ключ DeepSeek, токен бота, лимит $/день)
  POST   /agents/<id>/probe — проверить ключ и токен живыми запросами
  POST   /usage             — агент сообщает расход токенов, считаем деньги
  DELETE /agents/<id>       — удалить агента вместе с файлом секретов

Деньги считаем по официальному прайсу DeepSeek: отдельно вход из кеша, вход без
кеша и выход; в часы пика (01–04 и 06–10 UTC, пн–пт) ставка двойная, вне пика
вдвое дешевле. Секреты в БД не пишутся — только путь к файлу 0600 и хвост ключа.
"""
from __future__ import annotations

import base64
import csv
import html
import hmac
import io
import itertools
import json
import os
import re
import secrets
import subprocess
import sys
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get('SIDECAR_PORT') or 8791)
# HOST: по умолчанию только локально; в контейнерной схеме — адрес шлюза docker-сети,
# чтобы агенты могли присылать расход, но панель не торчала наружу (P0-13, проверка 5).
HOST = os.environ.get('SIDECAR_HOST') or '127.0.0.1'
# A02 (ТЗ P0-01): дневной лимит тестового пользователя — 1 USD. Ноль в базе
# читается как «лимит не задан» и заменяется этим значением: «без лимита»
# больше не существует, иначе панель молча разрешает неограниченный расход.
DEFAULT_DAILY_LIMIT_USD = float(os.environ.get('SIDECAR_DEFAULT_LIMIT_USD') or 1.0)
# Порог предупреждений: на них агент получает событие в панели и флаг в ответе.
BUDGET_WARN_PCTS = (80, 100)   # одно предупреждение 80%, 100% — сообщение о блокировке
# A02/P0-07: потолок выходных токенов в оценке — верхнюю границу задаёт сервер,
# иначе агент присылает «сколько выйдет» и бронь занижается.
MAX_OUTPUT_TOKENS = int(os.environ.get('SIDECAR_MAX_OUTPUT_TOKENS') or 8192)
# Пути берём из окружения: в рабочей среде это /opt/data, в тестах — временный каталог.
BASE = Path(os.environ.get('SIDECAR_BASE') or '/opt/data/projects/agentnya')
DB = Path(os.environ.get('SIDECAR_DB') or (BASE / 'panel.db'))
SECRETS = Path(os.environ.get('SIDECAR_SECRETS') or '/opt/data/secrets/tenants')
TOKEN_FILE = Path(os.environ.get('SIDECAR_TOKEN_FILE') or '/opt/data/webui-state/sidecar-auth/olimp-panel.token')

# Ссылки на образ сверяются тем же модулем, что и в update.sh (R10): один формат.
_DEPLOY_DIR = Path(__file__).resolve().parent.parent / 'deploy'
if str(_DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(_DEPLOY_DIR))

# Выпуски навыков (ТЗ 1.0): ядро в releases.py рядом, состояние — в releases.db.
_PANEL_DIR = Path(__file__).resolve().parent
if str(_PANEL_DIR) not in sys.path:
    sys.path.insert(0, str(_PANEL_DIR))
import releases as rel_mod  # noqa: E402
try:
    import image_ref
except Exception as _e:  # noqa: BLE001
    image_ref = None
    print('sidecar: модуль deploy/image_ref.py не загружен: ' + str(_e), file=sys.stderr)
MAX_AGENTS = 4
DEPLOY_HOST = 'root@45.15.186.128'
DEPLOY_KEY = '/opt/data/.ssh/id_ed25519'
DEPLOY_SCRIPTS = '/opt/data/projects/agentnya/deploy'
DEPLOY_FILES = ('compose.agent.template.yaml', 'config.example.yaml', 'add-agent.sh',
                'update.sh', 'backup.sh', 'restore.sh')
# Часовой пояс бюджетных суток: по умолчанию Минск (UTC+3), меняется переменной окружения,
# чтобы «полночь» была зафиксирована конфигурацией, а не тем, где запущен сервис.
TZ_HOURS = float(os.environ.get('SIDECAR_TZ_HOURS') or 3)
MSK = timezone(timedelta(hours=TZ_HOURS))
# Окно опоздания расписания: задача готова с назначенного времени и ещё столько секунд.
# Пропущенное окно не догоняется автоматически — пропуск попадает в отчёт.
SCHEDULE_LATE_S = int(os.environ.get('SCHEDULE_LATE_S') or 600)
# Захват, не подтверждённый за это время, считается неизвестным и не повторяется.
SCHEDULE_STALE_S = int(os.environ.get('SCHEDULE_STALE_S') or 3600)


def schedule_now() -> datetime:
    """Текущее время в общем поясе панели (МСК). Отдельная функция — тесты её подменяют."""
    return datetime.now(MSK)
UTC = timezone.utc
EXPORTS = BASE / 'exports'  # сюда кладём usage_data_*.zip из консоли DeepSeek

# Прайс DeepSeek, доллары за 1M токенов. Сверено 04.12.2026 с
# https://api-docs.deepseek.com/quick_start/pricing — здесь ставки ПИКА; вне пика вдвое дешевле.
PRICES = {
    'deepseek-flash': {'hit': 0.006, 'miss': 0.3, 'out': 1.2},
    'deepseek-v4-pro': {'hit': 0.044, 'miss': 1.32, 'out': 3.96},
}
PEAK_HOURS_UTC = ((1, 4), (6, 10))  # пн–пт; праздники КНР — целиком вне пика

TRANSLIT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e', 'ж': 'zh',
    'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o',
    'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'h', 'ц': 'c',
    'ч': 'ch', 'ш': 'sh', 'щ': 'sch', 'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu',
    'я': 'ya', ' ': '-', '_': '-',
}


def slugify(name: str) -> str:
    out = ''.join(TRANSLIT.get(ch, ch) for ch in name.strip().lower())
    out = re.sub(r'[^a-z0-9-]+', '-', out).strip('-')
    return out[:32] or 'agent'


# ---------------------------------------------------------------- схема и миграции
# R02: сначала создаём ВСЕ таблицы, только потом доводим столбцы. Раньше PRAGMA по
# ещё не созданной events возвращал пусто, и ALTER падал на свежей базе. Миграции
# повторяемые: каждый столбец добавляется лишь когда его нет, данные не трогаются.
SCHEMA_VERSION = 2

CREATE_STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS tenants(
        id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, display_name TEXT,
        profile_path TEXT, bot_token_ref TEXT, plan TEXT DEFAULT 'test',
        quota_tokens_day INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
        created_at TEXT DEFAULT (datetime('now')))''',
    '''CREATE TABLE IF NOT EXISTS usage_daily(
        tenant_id INTEGER, date TEXT, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0, PRIMARY KEY (tenant_id, date))''',
    '''CREATE TABLE IF NOT EXISTS usage_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER, ts TEXT,
        model TEXT, cache_hit INTEGER, cache_miss INTEGER, tokens_out INTEGER,
        phase TEXT, cost_usd REAL)''',
    '''CREATE TABLE IF NOT EXISTS holidays(date TEXT PRIMARY KEY, note TEXT)''',
    '''CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT (datetime('now')),
        actor TEXT, tenant_id INTEGER, action TEXT, result TEXT, severity TEXT DEFAULT 'info')''',
    # A01: содержания переписки в базе нет. user_text/answer_text остались только
    # в старых базах и обнуляются миграцией; длина строки — единственное, что нужно
    # панели для «сколько было текста».
    '''CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER NOT NULL,
        ts TEXT DEFAULT (datetime('now')), channel TEXT DEFAULT 'telegram',
        user_text TEXT, answer_text TEXT, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0, rating INTEGER, rated_at TEXT,
        user_chars INTEGER DEFAULT 0, answer_chars INTEGER DEFAULT 0,
        turn_id TEXT, error_code TEXT)''',
    '''CREATE TABLE IF NOT EXISTS schedules(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER NOT NULL, title TEXT,
        prompt TEXT, at_time TEXT, days TEXT DEFAULT '1234567', enabled INTEGER DEFAULT 1,
        last_run TEXT, created_at TEXT DEFAULT (datetime('now')),
        status TEXT DEFAULT 'idle', claimed_at TEXT, run_date TEXT, last_note TEXT)''',
    '''CREATE TABLE IF NOT EXISTS agent_skills(
        tenant_id INTEGER NOT NULL, name TEXT NOT NULL, enabled INTEGER DEFAULT 1,
        updated_at TEXT, PRIMARY KEY(tenant_id, name))''',
    '''CREATE TABLE IF NOT EXISTS deploys(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER, slug TEXT,
        state TEXT DEFAULT 'running', step TEXT, started_at TEXT, finished_at TEXT,
        output TEXT, image TEXT)''',
    # расход по счёту DeepSeek: часы из официального экспорта, ступень цены уже с валютой
    '''CREATE TABLE IF NOT EXISTS ds_hours(
        date TEXT, hour TEXT, key_name TEXT, hit INTEGER DEFAULT 0, miss INTEGER DEFAULT 0,
        out_tok INTEGER DEFAULT 0, requests INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0,
        currency TEXT, PRIMARY KEY (date, hour, key_name))''',
    '''CREATE TABLE IF NOT EXISTS ds_imports(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, file TEXT, hours INTEGER,
        keys INTEGER, total_usd REAL)''',
    '''CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)''',
    '''CREATE TABLE IF NOT EXISTS key_map(
        key_name TEXT PRIMARY KEY, tenant_id INTEGER)''',
    # A02: бронь бюджета до платного запроса. Строка живёт от reserve до settle,
    # поэтому параллельные запросы видят уже занятые деньги и не проскакивают мимо лимита.
    '''CREATE TABLE IF NOT EXISTS budget_holds(
        tenant_id INTEGER NOT NULL, turn_id TEXT NOT NULL, date TEXT NOT NULL,
        est_usd REAL NOT NULL, created_at TEXT, settled INTEGER DEFAULT 0,
        PRIMARY KEY(tenant_id, turn_id))''',
    # P0-06: инициативные обращения — не больше одного в сутки на агента, сводка и
    # рефлексия тоже по разу в сутки. Строка через день снимается планировщиком.
    # P0-12: оценка ответа и предложения — без текста переписки; эскалация ждёт согласия
    '''CREATE TABLE IF NOT EXISTS feedback(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER NOT NULL, kind TEXT NOT NULL,
        turn_id TEXT, text TEXT, created_at TEXT)''',
    '''CREATE TABLE IF NOT EXISTS escalations(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER NOT NULL, summary TEXT,
        status TEXT DEFAULT 'awaiting_consent', created_at TEXT, decided_at TEXT)''',
    # P0-03: привязка бота по одноразовому секрету и знакомство с профилем
    '''CREATE TABLE IF NOT EXISTS bindings(
        tenant_id INTEGER PRIMARY KEY, secret TEXT, created_at TEXT, used_at TEXT,
        tg_id TEXT, fails INTEGER DEFAULT 0)''',
    '''CREATE TABLE IF NOT EXISTS onboarding(
        tenant_id INTEGER PRIMARY KEY, step INTEGER DEFAULT 0, profile TEXT,
        skipped TEXT, updated_at TEXT, confirmed_at TEXT)''',
    '''CREATE TABLE IF NOT EXISTS initiatives(
        tenant_id INTEGER NOT NULL, date TEXT NOT NULL, kind TEXT NOT NULL,
        created_at TEXT, PRIMARY KEY(tenant_id, date, kind))''',
)

# столбцы, добавленные после первой версии схемы; каждая строка идемпотентна
COLUMN_MIGRATIONS = (
    ('tenants', (('model', "TEXT DEFAULT 'deepseek-flash'"), ('key_ref', 'TEXT'),
                 ('key_mask', 'TEXT'), ('bot_mask', 'TEXT'), ('bot_username', 'TEXT'),
                 ('probe', 'TEXT'), ('updated_at', 'TEXT'),
                 ('quota_usd_day', 'REAL DEFAULT 0'),
                 ('paused', 'INTEGER DEFAULT 0'), ('paused_reason', 'TEXT'),
                 ('last_seen_at', 'TEXT'), ('agent_token', 'TEXT'),
                 ('allow_users', "TEXT DEFAULT ''"), ('allow_ids', "TEXT DEFAULT ''"),
                 ('persona', 'TEXT'), ('stop_until', 'TEXT'),
                 # P0-03: кто привязал бота и подтверждён ли профиль знакомства
                 ('owner_tg', 'TEXT'), ('profile_confirmed_at', 'TEXT'))),
    ('usage_daily', (('cost_peak_usd', 'REAL DEFAULT 0'), ('cost_offpeak_usd', 'REAL DEFAULT 0'))),
    # A01: длина вместо содержания; A02: ключ идемпотентности одного запроса
    ('messages', (('user_chars', 'INTEGER DEFAULT 0'), ('answer_chars', 'INTEGER DEFAULT 0'),
                  ('turn_id', 'TEXT'), ('error_code', 'TEXT'))),
    ('usage_log', (('turn_id', 'TEXT'),)),
    ('events', (('severity', "TEXT DEFAULT 'info'"),)),
    # R10: фактическая версия образа каждого развёрнутого агента
    ('deploys', (('image', 'TEXT'),)),
    # R11: устойчивый захват задания расписания и подтверждение результата
    ('schedules', (('status', "TEXT DEFAULT 'idle'"), ('claimed_at', 'TEXT'),
                   ('run_date', 'TEXT'), ('last_note', 'TEXT'),
                   ('consent_at', 'TEXT'), ('requested_by', "TEXT DEFAULT 'owner'"))),
)


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}


def _backup_before_migration(con: sqlite3.Connection) -> Path | None:
    """Копия файла базы рядом, до любых изменений схемы. Возвращает путь или None."""
    if not DB.exists() or DB.stat().st_size == 0:
        return None
    stamp = datetime.now(MSK).strftime('%Y%m%d-%H%M%S')
    dst = DB.with_name(f'{DB.name}.bak-{stamp}')
    try:
        with sqlite3.connect(dst) as copy:
            con.backup(copy)
        dst.chmod(0o600)
    except Exception:
        return None
    return dst


def _redact_message_texts(con: sqlite3.Connection) -> int:
    """A01: убрать содержание переписки из старых строк, сохранив статистику.

    Удалять историю целиком нельзя (аудит и оценки нужны), поэтому строка
    остаётся, а текст заменяется длиной. Флаг в settings делает миграцию
    повторяемой: при втором старте она уже ничего не трогает.
    """
    if con.execute("SELECT 1 FROM settings WHERE k='a01_messages_redacted'").fetchone():
        return 0
    have = _columns(con, 'messages')
    n = 0
    if {'user_text', 'answer_text'} <= have:
        rows = con.execute(
            'SELECT id, length(COALESCE(user_text, \'\')), length(COALESCE(answer_text, \'\')) '
            'FROM messages').fetchall()
        for mid, ulen, alen in rows:
            con.execute('UPDATE messages SET user_chars=?, answer_chars=?, user_text=NULL, '
                        'answer_text=NULL WHERE id=?', (ulen, alen, mid))
        n = len(rows)
    con.execute("INSERT INTO settings(k, v) VALUES ('a01_messages_redacted', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (now_msk(),))
    if n:
        event(con, None, 'скрыть переписку',
              f'A01: текст убран из {n} старых сообщений, статистика сохранена')
    return n


def _apply_schema(con: sqlite3.Connection) -> None:
    for ddl in CREATE_STATEMENTS:
        con.execute(ddl)
    for table, cols in COLUMN_MIGRATIONS:
        have = _columns(con, table)
        if not have:  # таблицы нет — это ошибка схемы, молча продолжать нельзя
            raise RuntimeError(f'таблица {table} не создана')
        for col, ddl in cols:
            if col not in have:
                con.execute(f'ALTER TABLE "{table}" ADD COLUMN {col} {ddl}')
    # один запрос — одна строка расхода, даже если агент повторит отчёт после сбоя сети
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS usage_log_turn '
                'ON usage_log(tenant_id, turn_id) WHERE turn_id IS NOT NULL')
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS messages_turn '
                'ON messages(tenant_id, turn_id) WHERE turn_id IS NOT NULL')
    _redact_message_texts(con)
    con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')


def _migrate_budget_holds(con: sqlite3.Connection) -> None:
    """P0-07: ключ брони — пара (агент, turn_id).

    Раньше `turn_id` был глобальным первичным ключом: агент Б с тем же turn_id получал
    «уже забронировано» и видел чужую бронь. Переносим таблицу, дубли по паре схлопываем.
    """
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='budget_holds'"
                      ).fetchone()
    if not row or 'turn_id TEXT PRIMARY KEY' not in (row[0] or ''):
        return
    con.executescript("""
        CREATE TABLE budget_holds_new(
            tenant_id INTEGER NOT NULL, turn_id TEXT NOT NULL, date TEXT NOT NULL,
            est_usd REAL NOT NULL, created_at TEXT, settled INTEGER DEFAULT 0,
            PRIMARY KEY(tenant_id, turn_id));
        INSERT OR IGNORE INTO budget_holds_new(tenant_id, turn_id, date, est_usd, created_at, settled)
            SELECT tenant_id, turn_id, date, est_usd, created_at, settled FROM budget_holds;
        DROP TABLE budget_holds;
        ALTER TABLE budget_holds_new RENAME TO budget_holds;
    """)


def init_db() -> sqlite3.Connection:
    BASE.mkdir(parents=True, exist_ok=True)
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=10)
    # P0-11: несколько агентов пишут одновременно. WAL убирает блокировку «читатель
    # против писателя», synchronous=NORMAL снимает лишний fsync на каждую запись.
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('PRAGMA busy_timeout=5000')
    try:
        exists = DB.exists() and bool(con.execute(
            'SELECT count(*) FROM sqlite_master WHERE type="table"').fetchone()[0])
        if exists:
            ver = con.execute('PRAGMA user_version').fetchone()[0]
            if ver < SCHEMA_VERSION and _backup_before_migration(con) is None:
                raise RuntimeError('резервная копия перед миграцией не создана — обновление схемы отменено')
        # R02: явная транзакция до первого DDL. `with con` открывает транзакцию только
        # вокруг DML, поэтому CREATE/ALTER уходили в автокоммит — после сбоя на третьем
        # ALTER база оставалась с половиной новой схемы. Теперь либо вся схема, либо
        # ни одной таблицы.
        con.execute('BEGIN IMMEDIATE')
        try:
            _apply_schema(con)
            # агентам, созданным до появления токена отчётности, выпускаем его сейчас
            for tid_, key_ref in con.execute(
                    'SELECT id, key_ref FROM tenants WHERE agent_token IS NULL').fetchall():
                tok_ = secrets.token_urlsafe(24)
                con.execute('UPDATE tenants SET agent_token=? WHERE id=?', (tok_, tid_))
                envp = Path(key_ref or '')
                if envp.is_file():
                    keep = [l for l in envp.read_text().splitlines() if not l.startswith('SIDECAR_TOKEN=')]
                    keep += [f'SIDECAR_TOKEN={tok_}', 'SIDECAR_URL=http://127.0.0.1:8791']
                    envp.write_text('\n'.join(keep) + '\n')
                    envp.chmod(0o600)
            # стоп «на сегодня» снимается сам, автостоп по лимиту — с началом новых суток
            con.execute("UPDATE tenants SET paused=0, paused_reason=NULL, stop_until=NULL, "
                        "status='готов к развёртыванию' WHERE stop_until IS NOT NULL AND stop_until<=?",
                        (now_msk(),))
            con.execute("UPDATE tenants SET paused=0, paused_reason=NULL, status='готов к развёртыванию' "
                        "WHERE paused=1 AND paused_reason='лимит исчерпан' AND id NOT IN "
                        "(SELECT tenant_id FROM usage_daily WHERE date=?)", (today_msk(),))
            con.execute('COMMIT')
        except BaseException:
            try:
                con.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            raise
    except Exception:
        con.close()
        raise
    _migrate_budget_holds(con)
    return con


def event(con, tenant_id, action, result, severity='info'):
    con.execute('INSERT INTO events(actor, tenant_id, action, result, ts, severity) VALUES (?,?,?,?,?,?)',
                ('панель', tenant_id, action, result, now_msk(), severity))
    con.commit()


def mask(v: str) -> str:
    v = v.strip()
    return ('•' * max(0, len(v) - 4)) + v[-4:] if len(v) > 4 else '•' * len(v)


def schedule_state(row, now: datetime | None = None) -> dict | None:
    """Состояние расписания на момент now (R11).

    Готово только в окне [назначенное время, +SCHEDULE_LATE_S]; раньше — ещё нельзя,
    позже — пропущено и автоматически не догоняется. Получение конфига ничего не
    запускает: исполнение начинается с отдельного захвата.
    """
    now = now or schedule_now()
    sid, title, prompt, at_time, days, last_run, status, claimed_at, run_date = row
    if str(now.isoweekday()) not in (days or '1234567'):
        return None
    try:
        hh, mm = at_time.split(':')
        at = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    except (ValueError, AttributeError):
        return {'id': sid, 'title': title, 'prompt': prompt, 'at_time': at_time,
                'due': False, 'missed': False, 'running': False, 'error': 'at_time'}
    day = now.strftime('%Y-%m-%d')
    delta = (now - at).total_seconds()
    done_today = (last_run or '').startswith(day)
    running = (status or 'idle') == 'running' and (run_date or '') == day
    # неопределённый исход: не повторяем сами, ждём ручного разбора
    blocked = (status or '') == 'unknown' and (run_date or '') == day
    stale = False
    if running and claimed_at:
        try:
            claimed = datetime.fromisoformat(claimed_at)
            stale = (now - claimed).total_seconds() > SCHEDULE_STALE_S
        except ValueError:
            stale = True
    return {'id': sid, 'title': title, 'prompt': prompt, 'at_time': at_time,
            'blocked': bool(blocked and not done_today),
            'due': bool(0 <= delta <= SCHEDULE_LATE_S and not done_today
                        and not running and not blocked),
            'missed': bool(delta > SCHEDULE_LATE_S and not done_today and not running),
            'running': bool(running and not stale),
            'stale': stale, 'done_today': bool(done_today)}


def _clear_stale(con, now: datetime) -> None:
    """Зависший захват: исход неизвестен, повторять автоматически нельзя."""
    cutoff = (now - timedelta(seconds=SCHEDULE_STALE_S)).isoformat(timespec='seconds')
    con.execute("UPDATE schedules SET status='unknown', last_note='захват истёк' "
                "WHERE status='running' AND (claimed_at IS NULL OR claimed_at < ?)", (cutoff,))


def now_msk() -> str:
    return datetime.now(MSK).strftime('%Y-%m-%d %H:%M:%S')


def today_msk() -> str:
    return datetime.now(MSK).strftime('%Y-%m-%d')


def month_msk() -> str:
    return datetime.now(MSK).strftime('%Y-%m')


def is_peak(at: datetime, holidays: set[str]) -> bool:
    """Пик: 01–04 и 06–10 UTC, только будни, кроме праздников КНР."""
    u = at.astimezone(UTC)
    if u.weekday() >= 5 or u.strftime('%Y-%m-%d') in holidays:
        return False
    return any(a <= u.hour < b for a, b in PEAK_HOURS_UTC)


def peak_info(at: datetime | None = None) -> dict:
    """Пик по Минску: идёт ли, когда кончится/начнётся и сколько минут осталось."""
    now = (at or datetime.now(MSK)).astimezone(MSK)
    u = now.astimezone(UTC)
    def in_peak(x: datetime) -> bool:
        return x.weekday() < 5 and any(a <= x.hour < b for a, b in PEAK_HOURS_UTC)
    cur = in_peak(u)
    hour = u.replace(minute=0, second=0, microsecond=0)
    boundary = None
    state = cur
    for _ in range(8 * 24):  # горизонт — неделя вперёд
        nxt = hour + timedelta(hours=1)
        if in_peak(nxt) != state:
            boundary = nxt
            break
        hour = nxt
    if boundary is None:
        return {'peak_now': cur, 'windows_msk': _peak_windows_msk(),
                'next_change_msk': None, 'minutes': None,
                'text': 'ставка пика' if cur else 'вне пика'}
    delta = int(round((boundary - u).total_seconds() / 60))
    msk_txt = boundary.astimezone(MSK).strftime('%H:%M')
    if cur:
        text = f'пик, до {msk_txt} МСК'
    else:
        text = f'вне пика, пик с {msk_txt} МСК'
    return {'peak_now': cur, 'windows_msk': _peak_windows_msk(),
            'next_change_msk': boundary.astimezone(MSK).strftime('%Y-%m-%d %H:%M'),
            'minutes': delta, 'text': text}


def _peak_windows_msk() -> list[list[str]]:
    return [[f'{(a + 3) % 24:02d}:00', f'{(b + 3) % 24:02d}:00'] for a, b in PEAK_HOURS_UTC]


# --- контейнеры агентов на сервере ---
_CONT_CACHE: dict[str, tuple[float, str]] = {}
_CONT_TTL = 20.0
_PROBE_CACHE: dict[str, tuple[float, dict]] = {}


def ssh_run(cmd: str, timeout: int = 240, stdin_data: str | None = None) -> tuple[int, str]:
    args = ['ssh', '-i', DEPLOY_KEY, '-o', 'StrictHostKeyChecking=no',
            '-o', 'ConnectTimeout=10', '-o', 'BatchMode=yes', DEPLOY_HOST, cmd]
    try:
        p = subprocess.run(args, input=stdin_data, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or '') + (p.stderr or '')
    except subprocess.TimeoutExpired:
        return 124, 'ssh: таймаут ' + str(timeout) + ' с'
    except Exception as e:  # noqa: BLE001
        return 1, 'ssh: ' + str(e)


def container_state(slug: str, fresh: bool = False, timeout: int = 20) -> str:
    """Правда о контейнере: running / exited / created / missing / unknown (20 с кеша)."""
    if os.environ.get('SIDECAR_NO_SSH') == '1':   # тесты: сервер не трогаем вовсе
        return 'unknown'
    now = time.time()
    if not fresh:
        hit = _CONT_CACHE.get(slug)
        if hit and now - hit[0] < _CONT_TTL:
            return hit[1]
    rc, out = ssh_run("docker inspect -f '{{.State.Status}}' agentnya-" + slug, timeout=timeout)
    if rc == 124:
        st = 'unknown'
    elif rc != 0:
        st = 'missing'
    else:
        st = ((out or '').strip().splitlines() or [''])[-1].strip() or 'unknown'
        if st not in ('running', 'exited', 'created', 'paused', 'restarting', 'dead'):
            st = 'unknown'
    _CONT_CACHE[slug] = (now, st)
    return st


def container_stop(slug: str) -> tuple[bool, str]:
    """Остановить контейнер и перепроверить: вернули True, только если он реально стоит."""
    st = container_state(slug, fresh=True)
    if st == 'missing':
        return True, 'контейнера нет'
    if st != 'running':
        return True, 'уже стоял (' + st + ')'
    ssh_run('docker stop -t 20 agentnya-' + slug, timeout=90)
    st2 = container_state(slug, fresh=True)
    if st2 == 'running':
        return False, 'docker stop не сработал, контейнер работает'
    return True, 'контейнер остановлен (' + st2 + ')'


def container_start(slug: str) -> tuple[bool, str]:
    st = container_state(slug, fresh=True)
    if st == 'missing':
        return False, 'контейнера нет — нужен разворот'
    if st == 'running':
        return True, 'уже работал'
    rc, out = ssh_run('docker start agentnya-' + slug, timeout=90)
    st2 = container_state(slug, fresh=True)
    if st2 != 'running':
        return False, 'docker start не поднял: ' + (out.strip()[-200:] or st2)
    return True, 'контейнер запущен'


def cost_usd(model: str, cache_hit: int, cache_miss: int, tokens_out: int,
             at: datetime | None = None, holidays: set[str] | None = None) -> dict:
    """Ровно как у DeepSeek: вход из кеша, вход без кеша, выход; коэффициент 1.0 пик / 0.5 вне пика."""
    at = at or datetime.now(UTC)
    prices = PRICES.get(model) or PRICES['deepseek-flash']
    peak = is_peak(at, holidays if holidays is not None else set())
    k = 1.0 if peak else 0.5
    hit_cost = cache_hit / 1_000_000 * prices['hit'] * k
    miss_cost = cache_miss / 1_000_000 * prices['miss'] * k
    out_cost = tokens_out / 1_000_000 * prices['out'] * k
    return {'peak': peak, 'cost_usd': round(hit_cost + miss_cost + out_cost, 6),
            'hit_cost': round(hit_cost, 6), 'miss_cost': round(miss_cost, 6),
            'out_cost': round(out_cost, 6)}


def max_cost_usd(model: str, est_in: int, est_out: int,
                 at: datetime | None = None, holidays: set[str] | None = None) -> float:
    """Худшая цена запроса: весь вход без кеша, весь выход, пиковая ставка.

    A02 требует резервировать максимально возможную стоимость, поэтому оценка
    не оптимистичная: кеш не учитываем, скидку вне пика тоже.
    """
    at = at or datetime.now(UTC)
    holidays = holidays if holidays is not None else set()
    c = cost_usd(model if model in PRICES else 'deepseek-flash', 0, max(0, est_in),
                 max(0, est_out), at, holidays)
    return round(max(c['cost_usd'], 0.0), 6)


def budget_state(con: sqlite3.Connection, tid: int, date: str | None = None) -> dict:
    """Сколько денег на сегодня: лимит, потрачено, забронировано, остаток, процент.

    Лимит 0 в базе означает «не задан» и подменяется DEFAULT_DAILY_LIMIT_USD:
    неограниченного расхода в системе нет.
    """
    date = date or today_msk()
    row = con.execute('SELECT quota_usd_day FROM tenants WHERE id=?', (tid,)).fetchone()
    limit = float(row[0] or 0) if row else 0.0
    if limit <= 0:
        limit = DEFAULT_DAILY_LIMIT_USD
    spent = float(con.execute('SELECT COALESCE(SUM(cost_usd),0) FROM usage_daily '
                              'WHERE tenant_id=? AND date=?', (tid, date)).fetchone()[0] or 0)
    reserved = float(con.execute('SELECT COALESCE(SUM(est_usd),0) FROM budget_holds '
                                 'WHERE tenant_id=? AND date=? AND settled=0',
                                 (tid, date)).fetchone()[0] or 0)
    used = spent + reserved
    pct = (used / limit * 100.0) if limit > 0 else 100.0
    return {'date': date, 'limit_usd': round(limit, 4), 'spent_usd': round(spent, 6),
            'reserved_usd': round(reserved, 6),
            'left_usd': round(max(0.0, limit - used), 6),
            'pct': round(pct, 1), 'blocked': used >= limit - 1e-9}


def probe_deepseek(key: str) -> tuple[bool, str]:
    req = urllib.request.Request('https://api.deepseek.com/models',
                                 headers={'Authorization': f'Bearer {key}'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)
        models = [m.get('id') for m in data.get('data', [])][:4]
        return True, 'ключ рабочий, модели: ' + ', '.join(m for m in models if m)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return False, 'ключ не принят (401)'
        if e.code == 402:
            return False, 'нет баланса (402)'
        return False, f'ответ DeepSeek {e.code}'
    except UnicodeEncodeError:
        return False, 'в ключе нелатинские символы'
    except Exception as e:  # noqa: BLE001
        return False, f'нет связи с DeepSeek: {type(e).__name__}'


def probe_telegram(token: str) -> tuple[bool, str, str | None]:
    url = f'https://api.telegram.org/bot{token}/getMe'
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.load(r)
        if not data.get('ok'):
            return False, 'бот не принят: ' + str(data.get('description'))[:80], None
        uname = (data.get('result') or {}).get('username')
        return True, f'бот @{uname} отвечает', uname
    except urllib.error.HTTPError as e:
        return False, f'токен не принят ({e.code})', None
    except Exception as e:  # noqa: BLE001
        return False, f'нет связи с Telegram: {type(e).__name__}', None


AGENT_COLS = ('id', 'slug', 'display_name', 'model', 'key_mask', 'bot_mask', 'bot_username',
              'quota_usd_day', 'status', 'probe', 'created_at', 'updated_at', 'key_ref', 'bot_token_ref',
              'paused', 'paused_reason', 'last_seen_at', 'allow_users')


# --- расход по счёту DeepSeek: читаем официальный экспорт из консоли ---
# usage_data_*.zip (cost-*.csv + amount-*.csv) кладётся в EXPORTS или грузится из панели.
# В amount строки разложены по ступеням цены, ступень = валюта (доллары / юани); строки cost дают
# фактическую сумму за час — по ней и опознаём, какая ступень в какой валюте. Юани переводим в
# доллары по курсу из самого экспорта (6.667). Итог — цифра DeepSeek, а не наша оценка.
FX_DEFAULT = 6.667
_BAL = {'ts': 0.0, 'data': None}
_BAL_LOCK = threading.Lock()
_SEEN: set = set()


def get_fx() -> float:
    con = init_db()
    row = con.execute("SELECT v FROM settings WHERE k='fx_cny_usd'").fetchone()
    try:
        v = float(row[0]) if row else FX_DEFAULT
    except (TypeError, ValueError):
        v = FX_DEFAULT
    return v if 1.0 < v < 100.0 else FX_DEFAULT


def set_fx(v: float) -> float:
    if not 1.0 < v < 100.0:
        raise ValueError('курс юаня: число больше 1 и меньше 100')
    con = init_db()
    con.execute("INSERT INTO settings(k, v) VALUES('fx_cny_usd', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (f'{v:.4f}',))
    con.commit()
    return v


def _csv_dicts(name: str, data: bytes) -> list:
    return list(csv.DictReader(io.StringIO(data.decode('utf-8-sig', 'replace'))))


def _hour_key(iso: str):
    """'2026-12-05T01:00:00+03:00' -> ('2026-12-05', '2026-12-05 01:00') по Минску."""
    try:
        at = datetime.fromisoformat((iso or '').strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=MSK)
    m = at.astimezone(MSK).replace(minute=0, second=0, microsecond=0)
    return m.strftime('%Y-%m-%d'), m.strftime('%Y-%m-%d %H:%M')


def _files_from_blob(data: bytes, filename: str) -> dict:
    if data[:2] == b'PK':
        out = {}
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for n in z.namelist():
                if n.lower().endswith('.csv'):
                    out[Path(n).name] = z.read(n)
        return out
    return {(filename or 'export.csv'): data}


def _currency_of_tiers(tiers: dict, costs: dict) -> dict:
    """Какая ступень цены в какой валюте.

    Ступень в экспорте — это тип токена, а валюта запроса видна в строках cost. Если валют две
    (часть запросов в юанях, часть в долларах), подбираем разбиение ступеней так, чтобы суммы
    сошлись с cost: юаневая ступень ровно в 6.667 раза дороже долларовой.
    """
    prices = sorted(tiers)
    curs = [c for c, v in (costs or {}).items() if v > 0]
    if not prices:
        return {}
    if not curs:
        return {p: 'USD' for p in prices}
    if len(curs) == 1 or len(prices) > 10:
        return {p: curs[0] for p in prices}
    best, best_err = None, None
    for combo in itertools.product(curs, repeat=len(prices)):
        sums: dict = {}
        for p, cur in zip(prices, combo):
            sums[cur] = sums.get(cur, 0.0) + tiers[p]
        err = sum(abs(sums.get(c, 0.0) - costs[c]) / max(costs[c], 1e-12) for c in curs)
        if best_err is None or err < best_err:
            best, best_err = combo, err
    return dict(zip(prices, best or []))


def parse_export(files: dict) -> dict:
    """Файлы экспорта -> строки (дата, час, ключ, токены, запросы, доллары, валюты)."""
    fx = get_fx()
    cost_rows, amt_rows = [], []
    for name, data in files.items():
        rows = _csv_dicts(name, data)
        if not rows:
            continue
        cols = set(rows[0])
        if 'currency' in cols:
            cost_rows.extend(rows)
        elif 'api_key_name' in cols:
            amt_rows.extend(rows)
    hours: dict = {}

    def slot(hk):
        return hours.setdefault(hk, {'tiers': {}, 'cost': {}, 'keys': {}})

    for r in amt_rows:
        hk = _hour_key(r.get('start_time_iso') or '')
        if not hk:
            continue
        h = slot(hk)
        key = (r.get('api_key_name') or '').strip()
        k = h['keys'].setdefault(key, {'hit': 0, 'miss': 0, 'out': 0, 'req': 0, 'tiers': {}})
        kind = (r.get('type') or '').strip()
        try:
            amount = float(r.get('amount') or 0)
            price = float(r.get('price') or 0)
        except ValueError:
            continue
        if kind == 'request_count':
            k['req'] += int(amount)
            continue
        if kind == 'input_cache_hit_tokens':
            k['hit'] += int(amount)
        elif kind == 'input_cache_miss_tokens':
            k['miss'] += int(amount)
        elif kind == 'output_tokens':
            k['out'] += int(amount)
        else:
            continue
        p = round(price, 12)
        k['tiers'][p] = k['tiers'].get(p, 0.0) + price * amount
        h['tiers'][p] = h['tiers'].get(p, 0.0) + price * amount

    for r in cost_rows:
        hk = _hour_key(r.get('start_time_iso') or '')
        if not hk:
            continue
        h = slot(hk)
        cur = (r.get('currency') or 'USD').strip().upper()
        try:
            h['cost'][cur] = h['cost'].get(cur, 0.0) + float(r.get('cost') or 0)
        except ValueError:
            continue

    rows = []
    for (date, hour), h in sorted(hours.items()):
        cur_of = _currency_of_tiers(h['tiers'], h['cost'])
        curs = ','.join(sorted(set(h['cost']) or set(cur_of.values()) or {'USD'}))
        if not h['keys']:
            total = sum(c / fx if cur == 'CNY' else c for cur, c in h['cost'].items())
            rows.append((date, hour, '', 0, 0, 0, 0, round(total, 6), curs))
            continue
        for key, k in h['keys'].items():
            usd = sum(v / fx if cur_of.get(p) == 'CNY' else v for p, v in k['tiers'].items())
            rows.append((date, hour, key, k['hit'], k['miss'], k['out'], k['req'],
                         round(usd, 6), curs))
    return {'rows': rows, 'fx': fx, 'files': list(files)}


def import_export(data: bytes, filename: str) -> dict:
    files = _files_from_blob(data, filename or 'export.zip')
    if not files:
        raise ValueError('в архиве нет csv — нужен экспорт DeepSeek (usage_data_*.zip)')
    parsed = parse_export(files)
    rows = parsed['rows']
    if not rows:
        raise ValueError('строк расхода нет: в файле не нашлось колонок currency/api_key_name')
    con = init_db()
    for date, hour in {(r[0], r[1]) for r in rows}:
        con.execute('DELETE FROM ds_hours WHERE date=? AND hour=?', (date, hour))
    con.executemany('INSERT OR REPLACE INTO ds_hours(date, hour, key_name, hit, miss, out_tok, '
                    'requests, cost_usd, currency) VALUES (?,?,?,?,?,?,?,?,?)', rows)
    total = round(sum(r[7] for r in rows), 4)
    hours = len({(r[0], r[1]) for r in rows})
    keys = len({r[2] for r in rows})
    prev = con.execute('SELECT id FROM ds_imports WHERE file=? AND hours=? AND total_usd=? '
                       'ORDER BY id DESC LIMIT 1', (filename, hours, total)).fetchone()
    if not prev:
        con.execute('INSERT INTO ds_imports(ts, file, hours, keys, total_usd) VALUES (?,?,?,?,?)',
                    (now_msk(), filename, hours, keys, total))
    con.commit()
    return {'file': filename, 'hours': hours, 'keys': keys, 'usd': total,
            'fx': parsed['fx'], 'files': parsed['files']}


def scan_exports() -> list:
    """Папка EXPORTS: каждый новый файл один раз импортируем, дальше следим за изменениями."""
    done = []
    if not EXPORTS.exists():
        try:
            EXPORTS.mkdir(parents=True, exist_ok=True)
        except OSError:
            return done
    try:
        files = sorted(p for p in EXPORTS.iterdir() if p.is_file()
                       and p.suffix.lower() in ('.zip', '.csv') and not p.name.startswith('.'))
    except OSError:
        return done
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        tag = (p.name, int(st.st_mtime))
        if tag in _SEEN:
            continue
        try:
            res = import_export(p.read_bytes(), p.name)
            done.append(res)
        except Exception as e:  # noqa: BLE001 — битый файл не должен валить сторож
            done.append({'file': p.name, 'error': f'{type(e).__name__}: {e}'})
        _SEEN.add(tag)
    return done


def _agent_of_key(con, key: str, tmap: list):
    row = con.execute('SELECT tenant_id FROM key_map WHERE key_name=?', (key,)).fetchone()
    if row:
        t = con.execute('SELECT id, display_name FROM tenants WHERE id=?', (row[0],)).fetchone()
        return t if t else None
    norm = re.sub(r'[^a-z0-9]', '', key.lower())
    if not norm:
        return None
    best = None
    for slug, dn, tid in tmap:
        for cand in (slug, dn):
            c = re.sub(r'[^a-z0-9]', '', (cand or '').lower())
            if c and (c == norm or c in norm or norm in c):
                if best is None or len(c) > best[0]:
                    best = (len(c), (tid, dn))
    return best[1] if best else None


def _tenant_key() -> str:
    try:
        for p in sorted(SECRETS.glob('*.env')):
            for line in p.read_text().splitlines():
                if line.startswith('DEEPSEEK_API_KEY='):
                    v = line.split('=', 1)[1].strip().strip('"\'')
                    if v.startswith('sk-'):
                        return v
    except OSError:
        pass
    return ''


def deepseek_balance(force: bool = False) -> dict:
    """Онлайн-остаток на счёте DeepSeek по ключу агента; кеш 4 минуты."""
    now = time.time()
    with _BAL_LOCK:
        if not force and _BAL['data'] and now - _BAL['ts'] < 240:
            return _BAL['data']
    key = _tenant_key()
    data = {'ok': False, 'text': 'ключ DeepSeek не найден', 'items': [], 'total_usd': None}
    if key:
        req = urllib.request.Request('https://api.deepseek.com/user/balance',
                                     headers={'Authorization': 'Bearer ' + key})
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                j = json.load(r)
            fx = get_fx()
            items, total = [], 0.0
            for b in j.get('balance_infos') or []:
                cur = (b.get('currency') or 'USD').upper()
                try:
                    amt = float(b.get('total_balance') or 0)
                except (TypeError, ValueError):
                    amt = 0.0
                total += amt / fx if cur == 'CNY' else amt
                items.append({'currency': cur, 'amount': amt})
            data = {'ok': bool(j.get('is_available')), 'text': 'остаток на счёте DeepSeek',
                    'items': items, 'total_usd': round(total, 2), 'ts': now_msk()}
        except Exception as e:  # noqa: BLE001
            data = {'ok': False, 'text': 'DeepSeek не ответил: ' + type(e).__name__,
                    'items': [], 'total_usd': None, 'ts': now_msk()}
    with _BAL_LOCK:
        _BAL['ts'], _BAL['data'] = now, data
    return data


def account_summary() -> dict:
    """Расход по счёту из экспорта: сегодня, 7 дней, месяц, по ключам и по агентам."""
    con = init_db()
    today = today_msk()
    week_start = (datetime.now(MSK) - timedelta(days=6)).strftime('%Y-%m-%d')
    tmap = con.execute('SELECT slug, display_name, id FROM tenants').fetchall()

    def by_key(cond, args):
        return {r[0]: r for r in con.execute(
            'SELECT key_name, COALESCE(SUM(cost_usd),0), COALESCE(SUM(hit),0), '
            'COALESCE(SUM(miss),0), COALESCE(SUM(out_tok),0), COALESCE(SUM(requests),0) '
            'FROM ds_hours WHERE ' + cond + ' GROUP BY key_name', args)}

    t = by_key('date=?', (today,))
    w = by_key('date>=?', (week_start,))
    mo = by_key('date>=?', (month_msk() + '-01',))
    raw = sorted(set(t) | set(w) | set(mo), key=lambda k: -(w.get(k) or (0, 0))[1])
    amap = {k: _agent_of_key(con, k, tmap) for k in raw}
    mine = {k for k in raw if amap[k]}          # только ключи детей Геры
    keys = []
    for key in raw:
        agent = amap[key]
        if not agent:                           # расходы на остальное в админке Олимпа не считаем
            continue
        keys.append({
            'key': key or '(без ключа)',
            'agent_id': agent[0] if agent else None,
            'agent': agent[1] if agent else '',
            'today_usd': round((t.get(key) or (0, 0))[1], 4),
            'week_usd': round((w.get(key) or (0, 0))[1], 4),
            'month_usd': round((mo.get(key) or (0, 0))[1], 4),
            'hit': int((w.get(key) or (0, 0, 0))[2]),
            'miss': int((w.get(key) or (0, 0, 0, 0))[3]),
            'out': int((w.get(key) or (0, 0, 0, 0, 0))[4]),
            'requests': int((w.get(key) or (0, 0, 0, 0, 0, 0))[5]),
        })
    days = []
    for i in range(6, -1, -1):
        d = (datetime.now(MSK) - timedelta(days=i)).strftime('%Y-%m-%d')
        cur = by_key('date=?', (d,))
        v = sum((r or (0, 0))[1] for k, r in cur.items() if k in mine)
        days.append({'date': d, 'usd': round(v or 0, 4)})
    last = con.execute('SELECT ts, file, hours, keys, total_usd FROM ds_imports '
                       'ORDER BY id DESC LIMIT 1').fetchone()
    return {
        'today_usd': round(sum(k['today_usd'] for k in keys), 4),
        'week_usd': round(sum(k['week_usd'] for k in keys), 4),
        'month_usd': round(sum(k['month_usd'] for k in keys), 4),
        'days': days,
        'keys': keys,
        'fx': get_fx(),
        'scope': 'дети Геры',
        'agents_today_usd': round(sum(k['today_usd'] for k in keys), 4),
        'last': ({'ts': last[0], 'file': last[1], 'hours': last[2], 'keys': last[3],
                  'usd': round(last[4] or 0, 4)} if last else None),
        'imports_dir': str(EXPORTS),
        'balance': deepseek_balance(),
    }


def exports_watch() -> None:
    """Фон: раз в две минуты подбираем новые экспорты и обновляем остаток на счёте."""
    while True:
        try:
            scan_exports()
        except Exception:  # noqa: BLE001
            pass
        try:
            deepseek_balance(force=True)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(120)


def health_of(d: dict) -> tuple[str, str]:
    """Светофор: ok — всё живо, warn — проверялся/неясно, bad — доступы или лимит, stop — выключен."""
    probe = (d.get('probe') or '').lower()
    if d.get('paused'):
        return 'stop', 'остановлен' + (': ' + d['paused_reason'] if d.get('paused_reason') else '')
    if d.get('over_limit'):
        return 'bad', 'лимит исчерпан'
    if any(w in probe for w in ('401', '402', 'не принят', 'нет связи', 'не похож', 'нелатинские')):
        return 'bad', d.get('probe') or 'ошибка доступов'
    if 'рабочий' in probe and 'отвечает' in probe:
        return 'ok', 'ключ и бот живые'
    if probe:
        return 'warn', d.get('probe')
    return 'warn', 'не проверялся'


def agent_dict(row, spent_day=0.0, spent_month=0.0, tokens_in=0, tokens_out=0) -> dict:
    d: dict = dict(zip(AGENT_COLS, row))
    limit = float(d.get('quota_usd_day') or 0)
    d['limit_usd'] = round(limit, 2)
    d['spent_today_usd'] = round(spent_day, 4)
    d['spent_month_usd'] = round(spent_month, 4)
    d['left_today_usd'] = round(max(0.0, limit - spent_day), 4) if limit else None
    d['used_pct'] = round(min(100.0, spent_day / limit * 100), 1) if limit else None
    d['over_limit'] = bool(limit and spent_day >= limit)
    d['tokens_today_in'] = tokens_in
    d['tokens_today_out'] = tokens_out
    d['paused'] = bool(d.get('paused'))
    d['paused_reason'] = d.get('paused_reason') or ''
    d['health'], d['health_text'] = health_of(d)
    d['needs_attention'] = d['health'] in ('bad',)
    return d


_RELEASE_SVC = None
RELEASE_LIVE = os.environ.get('OLIMP_RELEASES_LIVE') == '1'


def release_service():
    """Один сервис на процесс. Живой ssh — только при OLIMP_RELEASES_LIVE=1."""
    global _RELEASE_SVC
    if _RELEASE_SVC is None:
        store = rel_mod.Store(Path(os.environ.get('SIDECAR_RELEASES_DB') or (BASE / 'releases.db')))
        if RELEASE_LIVE:
            executor = rel_mod.SshExecutor(DEPLOY_HOST, key=str(DEPLOY_KEY))
        else:
            # демо-режим: установка идёт в локальный каталог, живые дети не затрагиваются
            executor = rel_mod.LocalExecutor(BASE / 'children-local', autocreate=True)
        roots = [p for p in (os.environ.get('SIDECAR_SKILLS_DIRS')
                             or '/opt/data/skills').split(':') if p]
        _RELEASE_SVC = rel_mod.ReleaseService(store, executor,
                                             allowed_roots=[Path(p) for p in roots],
                                             announce_auto=False)
    return _RELEASE_SVC


def child_lookup(cid):
    con = init_db()
    row = con.execute('SELECT id, slug, display_name FROM tenants WHERE id=?',
                      (str(cid),)).fetchone()
    if not row:
        return None
    return {'id': str(row[0]), 'slug': row[1], 'name': row[2]}


EXCLUDED_FROM_AUTO_UPDATE = {'gera'}   # P0-10: Геру автоматическими обновлениями не трогаем


def release_children(ids):
    out = []
    for cid in ids or []:
        ch = child_lookup(cid)
        if not ch:
            raise rel_mod.ReleaseError('no_child', f'ребёнка {cid} нет в панели', 404)
        if (ch.get('slug') or '').lower() in EXCLUDED_FROM_AUTO_UPDATE:
            raise rel_mod.ReleaseError(
                'self_excluded', 'Гера исключена из автоматических обновлений', 409)
        out.append(ch)
    return out


def notify_admin(action: str, detail: str, severity: str = 'critical') -> None:
    """Уведомление администратора о сбое обновления: событие панели + внешний канал."""
    con = init_db()
    event(con, None, action[:80], detail[:400], severity)
    cmd = os.environ.get('NOTIFY_CMD')
    if not cmd:
        return
    env = dict(os.environ, MSG=f'[{severity}] {action} — {detail}')
    try:
        subprocess.run(cmd, shell=True, env=env, timeout=30, check=False)
    except Exception as exc:  # noqa: BLE001 — уведомление не должно менять исход обновления
        print(f'уведомление не ушло: {exc}', file=sys.stderr)


def release_watch(run: dict) -> dict:
    """После шага обновления: при остановке или сбое — сообщение администратору."""
    state = (run or {}).get('state')
    if state in ('failed', 'stopped'):
        notify_admin('обновление остановлено',
                     f"выпуск {(run.get('release_id') or '')[:12]}, {run.get('note') or state}")
    return run


def release_tick_all(announce: bool = True) -> None:
    svc = release_service()
    with svc.store.con() as con:
        runs = [r[0] for r in con.execute("SELECT run_id FROM runs WHERE state='running'")]
    for rid in runs:
        try:
            release_watch(svc.tick(rid, child_lookup))
        except Exception as e:  # noqa: BLE001
            svc.store.journal('такт', 'сбой', run_id=rid, reason=str(e)[:200])
            notify_admin('такт обновления сорвался', f'{rid}: {e}'[:300], 'warning')
    if announce:
        try:
            svc.send_announcements(child_lookup)
        except Exception as e:  # noqa: BLE001
            svc.store.journal('анонс', 'сбой', reason=str(e)[:200])


def release_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        release_tick_all()
        stop.wait(5.0)


class Handler(BaseHTTPRequestHandler):
    server_version = 'olimp-panel/1.1'

    def log_message(self, *a):  # noqa: D102 — тишина в логах, чтобы не светить пути
        return

    # --- служебное ---
    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _token_state(self) -> str:
        """'ok' | 'missing' | 'bad' — без побочных эффектов, состояние помним."""
        if getattr(self, '_tok_state', None):
            return self._tok_state
        try:
            expected = TOKEN_FILE.read_text().strip()
        except OSError:
            self._tok_state = 'missing'
            sys.stderr.write('[sidecar] токен панели не прочитан: ' + str(TOKEN_FILE) + '\n')
            return self._tok_state
        got = (self.headers.get('X-Hermes-Sidecar-Token') or '').strip()
        if not expected:
            self._tok_state = 'missing'
            sys.stderr.write('[sidecar] файл токена панели пуст: ' + str(TOKEN_FILE) + '\n')
        elif got and hmac.compare_digest(got, expected):
            self._tok_state = 'ok'
        else:
            self._tok_state = 'bad'
        return self._tok_state

    def _token_ok(self) -> bool:
        """Админский токен обязателен всегда (R03).

        Раньше при отсутствующем файле токена проверка возвращала True и панель
        открывалась целиком, включая деплой и ssh-статусы. Теперь «файла нет» —
        это закрытый доступ, а не открытый.
        """
        return self._token_state() == 'ok'

    def _deny_auth(self):
        state = self._token_state()
        if state == 'missing':
            return self._json(503, {'error': 'доступ к панели не настроен: выпустите токен '
                                             'скриптом scripts/sidecar_token.py'})
        if self._agent_token_ok():
            # токен агента валиден, но прав на этот маршрут не даёт
            return self._json(403, {'error': 'токен агента не даёт прав на этот маршрут'})
        return self._json(401, {'error': 'нужен корректный токен панели'})

    def _body(self) -> dict:
        n = int(self.headers.get('Content-Length') or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode() or '{}')
        except Exception:  # noqa: BLE001
            return {}

    # --- чтение ---
    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        # открыт только признак жизни: его дёргает мониторинг без секретов
        if path == '/health':
            return self._json(200, {'ok': True, 'service': 'olimp-panel', 'max_agents': MAX_AGENTS,
                                    'peak_hours_utc': PEAK_HOURS_UTC})
        if path == '/pult':
            # страница-оболочка без данных: доступ к данным всё равно по токену
            return self.serve_pult()
        if path == '/help':
            # P0-12: справка — статический текст, личных данных не содержит
            return self.help_topics()
        admin = self._token_ok()
        if not admin:
            # R04: без токена ни один путь данных не отвечает; R05: агент видит только себя
            if not self._agent_token_ok():
                return self._deny_auth()
            if path == '/budget':
                return self.budget_view()
            m0 = re.fullmatch(r'/agents/(\d+)/onboarding', path)
            if m0 and self._tid_ok(int(m0.group(1))):
                return self.onboarding_get(int(m0.group(1)))
            if path == '/agents/me':
                con = init_db()
                row = con.execute('SELECT id, slug, display_name, model FROM tenants WHERE slug=?',
                                  (getattr(self, '_agent_slug', ''),)).fetchone()
                if not row:
                    return self._json(404, {'error': 'агента нет'})
                return self._json(200, {'id': row[0], 'slug': row[1], 'name': row[2], 'model': row[3]})
            m = re.fullmatch(r'/agents/(\d+)/config', path)
            if m and self._tid_ok(int(m.group(1))):
                return self.agent_config(int(m.group(1)))
            # F17: без списка заданий агент не знает, что забирать. Только свой tenant.
            m = re.fullmatch(r'/agents/(\d+)/schedules', path)
            if m and self._tid_ok(int(m.group(1))):
                return self.schedules_list(int(m.group(1)))
            if path == '/agents/' + str(getattr(self, '_agent_id', '')) + '/usage7':
                return self.usage7(int(self._agent_id))
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        if path == '/prices':
            return self._json(200, {'prices': PRICES, 'peak_hours_utc': PEAK_HOURS_UTC,
                                    'note': 'ставки пика; вне пика вдвое дешевле; '
                                            'праздники КНР — вне пика (таблица holidays)'})
        if path in ('/agents', '/'):
            return self.agents_list()
        if path == '/account':
            return self._json(200, account_summary())
        if path == '/balance':
            return self._json(200, deepseek_balance(force=True))
        if path == '/usage/imports':
            con = init_db()
            rows = con.execute('SELECT ts, file, hours, keys, total_usd FROM ds_imports '
                               'ORDER BY id DESC LIMIT 20').fetchall()
            return self._json(200, {'imports': [
                {'ts': r[0], 'file': r[1], 'hours': r[2], 'keys': r[3], 'usd': round(r[4] or 0, 4)}
                for r in rows]})
        if path == '/usage':
            return self.usage_days()
        if path == '/budget':
            return self.budget_view()
        if path == '/events':
            return self.events_json()
        if path == '/report':
            return self.report()
        if path == '/report.html':
            return self.report_html()
        if path == '/agents/me':
            return self._json(400, {'error': '/agents/me — для токена агента, не админа'})
        if path == '/releases':
            return self.releases_list()
        m = re.fullmatch(r'/releases/(rel-[0-9a-f]{20})', path)
        if m:
            return self.release_card(m.group(1))
        m = re.fullmatch(r'/releases/(rel-[0-9a-f]{20})/journal', path)
        if m:
            return self._json(200, {'journal': release_service().store.journal_list(
                200, m.group(1))})
        if path == '/children':
            return self.children_cards()
        m = re.fullmatch(r'/runs/(run-[0-9a-f]{12})', path)
        if m:
            return self.run_card(m.group(1))
        if path == '/issues':
            return self._json(200, {'issues': release_service().issues(
                (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                 .get('status') or [None])[0])})
        if path == '/journal':
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            limit = int((q.get('limit') or ['100'])[0] or 100)
            return self._json(200, {'journal': release_service().store.journal_list(
                min(limit, 500), (q.get('release_id') or [None])[0])})
        m = re.fullmatch(r'/agents/(\d+)/deploy_status', path)
        if m:
            return self.deploy_status(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/container', path)
        if m:
            return self.container_status(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/usage7', path)
        if m:
            return self.usage7(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/messages', path)
        if m:
            return self.messages_list(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/schedules', path)
        if m:
            return self.schedules_list(int(m.group(1)))
        # P0-06: недельная ревизия автоматизаций — только предложения
        m = re.fullmatch(r'/agents/(\d+)/automations/review', path)
        if m:
            return self.automations_review(int(m.group(1)))
        if path == '/skills/catalog':
            return self.skills_catalog()
        m = re.fullmatch(r'/agents/(\d+)/channels', path)
        if m:
            return self.channels_status(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/skills', path)
        if m:
            return self.skills_list(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/feedback', path)
        if m:
            return self.feedback_list(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/escalations', path)
        if m:
            return self.escalation_list(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/onboarding', path)
        if m:
            return self.onboarding_get(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/persona', path)
        if m:
            return self.persona_get(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/settings', path)
        if m:
            return self.agent_settings(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/config', path)
        if m:
            return self.agent_config(int(m.group(1)))
        return self._json(404, {'error': 'нет такого пути'})

    # ---------------------------------------------------------------- выпуски навыков

    def serve_pult(self):
        page = Path(__file__).resolve().parent / 'olimp-pult.html'
        if not page.is_file():
            return self._json(404, {'error': 'страница пульта не установлена'})
        body = page.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def releases_list(self):
        svc = release_service()
        out = []
        for r in svc.store.releases():
            r['installed_count'] = 0
            with svc.store.con() as con:
                r['installed_count'] = con.execute(
                    'SELECT count(*) FROM child_skills WHERE skill_id=? AND release_id=?',
                    (r['skill_id'], r['release_id'])).fetchone()[0]
                r['pending_announcements'] = con.execute(
                    "SELECT count(*) FROM announcements WHERE release_id=? AND state IN "
                    "('pending','unknown','error','sending')", (r['release_id'],)).fetchone()[0]
            out.append(r)
        return self._json(200, {'mode': 'ssh' if RELEASE_LIVE else 'demo', 'releases': out})

    def release_card(self, rid):
        svc = release_service()
        try:
            rel = svc.store.release(rid)
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        with svc.store.con() as con:
            runs = [dict(r) for r in con.execute(
                'SELECT * FROM runs WHERE release_id=? ORDER BY started_at DESC LIMIT 10', (rid,))]
            for r in runs:
                r['counts'] = {st: n for st, n in con.execute(
                    'SELECT state, count(*) FROM recipients WHERE run_id=? GROUP BY state',
                    (r['run_id'],))}
            installed = [dict(r) for r in con.execute(
                'SELECT child_id, version, installed_at FROM child_skills WHERE skill_id=?',
                (rel['skill_id'],))]
        # manifest оставляем: владелец видит текст анонса и проверки до установки
        return self._json(200, {'release': rel, 'runs': runs, 'installed': installed,
                                'announcements': svc.announcements(rid),
                                'journal': svc.store.journal_list(50, rid),
                                'mode': 'ssh' if RELEASE_LIVE else 'demo'})

    def children_cards(self):
        svc = release_service()
        con = init_db()
        rows = con.execute('SELECT id, slug, display_name, paused FROM tenants '
                           'ORDER BY id').fetchall()
        ids = [str(r[0]) for r in rows]
        summary = svc.child_summary(ids)
        with svc.store.con() as scon:
            latest = {r[0]: dict(r) for r in scon.execute(
                'SELECT skill_id, release_id, version FROM releases r1 WHERE created_at = '
                '(SELECT max(created_at) FROM releases r2 WHERE r2.skill_id=r1.skill_id)')}
        cards = []
        for r in rows:
            cid = str(r[0])
            ch = {'id': cid, 'slug': r[1], 'name': r[2]}
            cont = container_state(r[1])
            if RELEASE_LIVE:
                probe = self._probe_cached(ch)
            else:
                # демо-режим: настоящая доступность — по контейнеру, а не по площадке
                probe = {'available': cont == 'running', 'busy': False, 'engine': cont,
                         'free_mb': 0,
                         'reason': '' if cont == 'running' else f'контейнер: {cont}'}
            sm = summary.get(cid) or {}
            updates = []
            for s in sm.get('skills') or []:
                top = latest.get(s['skill_id'])
                if top and top['release_id'] != s.get('release_id'):
                    updates.append({'skill_id': s['skill_id'], 'from': s.get('version'),
                                    'to': top['version']})
            cards.append({
                'id': cid, 'slug': r[1], 'name': r[2], 'paused': bool(r[3]),
                'available': probe.get('available'), 'busy': probe.get('busy'),
                'engine': probe.get('engine'), 'free_mb': probe.get('free_mb'),
                'reason': probe.get('reason') or '',
                'checked_at': now_msk(), 'skills': sm.get('skills') or [],
                'last_op': sm.get('last_op'), 'issues_open': sm.get('issues_open') or 0,
                'last_announcement': sm.get('last_announcement'),
                'operation': sm.get('operation'), 'updates': updates,
                'container': cont, 'probe_mode': 'ssh' if RELEASE_LIVE else 'demo',
            })
        return self._json(200, {'children': cards, 'mode': 'ssh' if RELEASE_LIVE else 'demo'})

    def _probe_cached(self, child):
        now = time.time()
        hit = _PROBE_CACHE.get(child['slug'])
        if hit and now - hit[0] < 30:
            return hit[1]
        try:
            probe = release_service().ex.probe(child) or {}
        except Exception as e:  # noqa: BLE001
            probe = {'available': False, 'busy': False, 'engine': '', 'free_mb': 0,
                     'reason': str(e)[:200]}
        _PROBE_CACHE[child['slug']] = (now, probe)
        return probe

    def run_card(self, run_id):
        try:
            run = release_service().run(run_id)
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        names = {}
        for rec in run['recipients']:
            ch = child_lookup(rec['child_id'])
            names[rec['child_id']] = (ch or {}).get('name') or rec['child_id']
        for rec in run['recipients']:
            rec['child_name'] = names[rec['child_id']]
        run['journal'] = release_service().store.journal_list(100)
        run['journal'] = [j for j in run['journal'] if j['run_id'] == run_id]
        return self._json(200, run)

    def release_build(self):
        data = self._body()
        svc = release_service()
        skill_id = (data.get('skill_id') or '').strip()
        root = svc.allowed_roots[0] if svc.allowed_roots else Path('/opt/data/skills')
        src = (data.get('dir') or '').strip() or str(Path(root) / skill_id)
        try:
            rel = svc.build(skill_dir=Path(src), skill_id=skill_id,
                            version=(data.get('version') or '1.0.0').strip(),
                            title=(data.get('title') or skill_id).strip(),
                            summary=(data.get('summary') or '').strip(),
                            changelog=(data.get('changelog') or '').strip(),
                            created_by='владелец',
                            required_connections=data.get('connections') or [],
                            checks=data.get('checks') or [],
                            announcement=data.get('announcement') or {})
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        rel.pop('manifest', None)
        return self._json(200, rel)

    def release_action(self, rid, action):
        data = self._body()
        svc = release_service()
        try:
            if action in ('approve', 'ready'):
                rel = svc.approve(rid) if action == 'approve' else svc.set_ready(rid)
                rel.pop('manifest', None)
                return self._json(200, rel)
            kids = release_children(data.get('children') or [])
            if action == 'install':
                run = svc.install(rid, kids)
            else:
                run = svc.rollback(rid, kids)
            run = svc.tick(run['run_id'], child_lookup)
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        return self._json(200, release_watch(run))

    def run_action(self, run_id, action):
        svc = release_service()
        try:
            run = svc.stop(run_id) if action == 'stop' else svc.retry_failed(run_id)
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        return self._json(200, release_watch(run))

    def announce_send(self):
        data = self._body()
        svc = release_service()
        res = svc.send_announcements(child_lookup, release_id=data.get('release_id'))
        return self._json(200, {'sent': res})

    def issue_open(self):
        data = self._body()
        svc = release_service()
        try:
            iss = svc.open_issue(child_id=str(data.get('child_id') or ''),
                                 body=(data.get('body') or '').strip(),
                                 category=(data.get('category') or 'проблема').strip(),
                                 release_id=data.get('release_id'),
                                 version=(data.get('version') or '').strip(),
                                 context=(data.get('context') or '').strip())
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        return self._json(200, iss)

    def issue_status(self, iid):
        data = self._body()
        try:
            iss = release_service().set_issue(iid, (data.get('status') or 'triage'),
                                              data.get('release_id'),
                                              bool(data.get('ask_verify')))
        except rel_mod.ReleaseError as e:
            return self._json(e.status, {'error': e.message, 'code': e.code})
        return self._json(200, iss)

    def agents_list(self):
        con = init_db()
        rows = con.execute('SELECT ' + ', '.join(AGENT_COLS) + ' FROM tenants ORDER BY id').fetchall()
        out = []
        for r in rows:
            tid = r[0]
            day = con.execute('SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(tokens_in),0), '
                              'COALESCE(SUM(tokens_out),0) FROM usage_daily WHERE tenant_id=? AND date=?',
                              (tid, today_msk())).fetchone()
            mon = con.execute('SELECT COALESCE(SUM(cost_usd),0) FROM usage_daily '
                              'WHERE tenant_id=? AND date LIKE ?', (tid, month_msk() + '%')).fetchone()
            week = con.execute("SELECT COALESCE(SUM(cost_usd),0) FROM usage_daily "
                               "WHERE tenant_id=? AND date>=date('now','-6 day')", (tid,)).fetchone()
            d = agent_dict(r, day[0], mon[0], day[1], day[2])
            d['spent7_usd'] = round(week[0] or 0, 4)
            dep = con.execute('SELECT state, step, started_at, finished_at FROM deploys '
                              'WHERE tenant_id=? ORDER BY id DESC LIMIT 1', (tid,)).fetchone()
            if dep:
                st, step, started, fin = dep
                if st == 'running':
                    d['last_deploy'] = 'идёт: ' + (step or 'подготовка')
                elif st == 'ok':
                    d['last_deploy'] = 'готов ' + (fin or started or '')[:16]
                else:
                    d['last_deploy'] = 'сбой ' + (fin or started or '')[:16]
                d['deploy_state'] = st
                d['deploy_step'] = step
            out.append(d)
        # правда о контейнерах: панель не должна верить одному флагу
        host_ok = True
        for d in out:
            if not host_ok:
                d['container'] = 'unknown'
                continue
            st = container_state(d['slug'])
            d['container'] = st
            if st == 'unknown':
                host_ok = False
            elif d['paused'] and st == 'running':
                d['health'], d['health_text'] = 'warn', 'стоп в панели, но контейнер работает'
            elif not d['paused'] and st in ('exited', 'created', 'dead'):
                d['health'], d['health_text'] = 'warn', 'контейнер стоит (' + st + '), агент не отвечает'
            elif not d['paused'] and st == 'missing':
                d['health'] = 'warn' if d['health'] == 'ok' else d['health']
                d['health_text'] = d['health_text'] + ' · контейнера нет'
            d['needs_attention'] = d['health'] in ('bad',)
        acct = account_summary()
        for d in out:
            acc = next((k for k in acct['keys'] if k.get('agent_id') == d['id']), None)
            d['billed_today_usd'] = acc['today_usd'] if acc else 0.0
            d['billed_week_usd'] = acc['week_usd'] if acc else 0.0
            d['agent_key'] = acc['key'] if acc else ''
        return self._json(200, {
            'agents': out, 'max_agents': MAX_AGENTS,
            'free_slots': max(0, MAX_AGENTS - len(out)),
            'total_today_usd': acct['today_usd'],
            'total_agents_today_usd': round(sum(a['spent_today_usd'] for a in out), 4),
            'total_estimate_today_usd': round(sum(a['spent_today_usd'] for a in out), 4),
            'total_limit_usd': round(sum(a['limit_usd'] for a in out), 2),
            'total_7d_usd': acct['week_usd'],
            'account': acct,
            'peak': peak_info(),
        })

    # --- запись ---
    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path in ('/budget/reserve', '/usage', '/messages'):
            try:
                allowed = self._token_ok() or self._agent_token_ok()
            except sqlite3.Error as e:
                sys.stderr.write(f'[sidecar] учёт недоступен: {e.__class__.__name__}\n')
                return self._json(503, {'error': 'учёт бюджета недоступен — платный запрос запрещён '
                                                '(fail-closed)', 'code': 'budget_unavailable'})
            if not allowed:
                return self._json(403, {'error': 'нужен токен агента (X-Agent-Token) или токен сайдкара'})
            if path == '/budget/reserve':
                return self.budget_reserve()
            if path == '/usage':
                return self.record_usage()
            return self.post_message()
        # F17: агент забирает и закрывает СВОЁ задание. Раньше эти два маршрута стояли
        # после админского барьера, и валидный токен агента получал 403, не доходя до
        # проверки своего tenant — расписание не мог выполнить никто, кроме админа.
        # `_tid_ok` внутри методов по-прежнему отсекает чужой tenant.
        m = re.fullmatch(r'/agents/(\d+)/schedules/(\d+)/(claim|done)', path)
        if m and not self._token_ok():
            if not self._agent_token_ok():
                return self._deny_auth()
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            if m.group(3) == 'claim':
                return self.claim_schedule(int(m.group(1)), int(m.group(2)))
            return self.finish_schedule(int(m.group(1)), int(m.group(2)))
        m = re.fullmatch(r'/agents/(\d+)/skills', path)
        if m and self._agent_token_ok():
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            return self.skills_report(int(m.group(1)))
        # P0-06: отметка инициативы — агент ставит её себе сам, до админского барьера
        m = re.fullmatch(r'/agents/(\d+)/initiative', path)
        if m and not self._token_ok():
            if not self._agent_token_ok():
                return self._deny_auth()
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            return self.initiative_claim(int(m.group(1)))
        # P0-12: оценка, предложение и согласие на эскалацию — со стороны агента
        m = re.fullmatch(r'/agents/(\d+)/(feedback|escalation)', path)
        if m and not self._token_ok():
            if not self._agent_token_ok():
                return self._deny_auth()
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            tid = int(m.group(1))
            return self.feedback_add(tid) if m.group(2) == 'feedback' else self.escalation_open(tid)
        # P0-03: привязка бота и знакомство — агент действует за себя
        m = re.fullmatch(r'/agents/(\d+)/bind', path)
        if m and not self._token_ok():
            if not self._agent_token_ok():
                return self._deny_auth()
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            return self.bind_claim(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/onboarding', path)
        if m and not self._token_ok():
            if not self._agent_token_ok():
                return self._deny_auth()
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            return self.onboarding_update(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/escalation/(\d+)/decide', path)
        if m and not self._token_ok():
            if not self._agent_token_ok():
                return self._deny_auth()
            if not self._tid_ok(int(m.group(1))):
                return self._json(403, {'error': 'токен другого агента'})
            return self.escalation_decide(int(m.group(1)), int(m.group(2)))
        if not self._token_ok():
            return self._deny_auth()
        if path in ('/releases/build', '/releases', ):
            return self.release_build()
        m = re.fullmatch(r'/releases/(rel-[0-9a-f]{20})/(approve|ready|install|rollback)', path)
        if m:
            return self.release_action(m.group(1), m.group(2))
        m = re.fullmatch(r'/runs/(run-[0-9a-f]{12})/(stop|retry)', path)
        if m:
            return self.run_action(m.group(1), m.group(2))
        if path == '/announcements/send':
            return self.announce_send()
        if path == '/announcements/retry':
            data = self._body()
            try:
                res = release_service().retry_announcement(data.get('release_id') or '',
                                                           str(data.get('child_id') or ''))
            except rel_mod.ReleaseError as e:
                return self._json(e.status, {'error': e.message, 'code': e.code})
            return self._json(200, res)
        if path == '/issues':
            return self.issue_open()
        m = re.fullmatch(r'/issues/(\d+)/status', path)
        if m:
            return self.issue_status(int(m.group(1)))
        if path == '/usage/import':
            data = self._body()
            try:
                raw = base64.b64decode(data.get('data_b64') or '', validate=True)
            except Exception:  # noqa: BLE001
                return self._json(400, {'error': 'файл не разобрать: нужен base64 от zip/csv'})
            try:
                res = import_export(raw, (data.get('filename') or 'export.zip').strip())
            except ValueError as e:
                return self._json(400, {'error': str(e)})
            con0 = init_db()
            event(con0, None, 'импорт расхода',
                  f"{res['file']}: {res['hours']} ч, ${res['usd']:.4f}")
            return self._json(200, dict(res, account=account_summary()))
        if path == '/usage/rescan':
            return self._json(200, {'imported': scan_exports(), 'account': account_summary()})
        if path == '/fx':
            data = self._body()
            try:
                v = set_fx(float(data.get('rate') or 0))
            except (TypeError, ValueError) as e:
                return self._json(400, {'error': str(e) if isinstance(e, ValueError)
                                        and 'курс' in str(e) else 'курс: число от 1 до 100'})
            con0 = init_db()
            event(con0, None, 'курс юаня', f'¥ → $: {v}')
            return self._json(200, {'fx': v, 'account': account_summary()})
        if path == '/agents':
            return self.create_agent()
        m = re.fullmatch(r'/agents/(\d+)/probe', path)
        if m:
            return self.probe_agent(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/deploy', path)
        if m:
            return self.deploy_agent(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/(start|stop|stop_today)', path)
        if m:
            if m.group(2) == 'stop_today':
                return self.stop_today(int(m.group(1)))
            return self.toggle_agent(int(m.group(1)), m.group(2) == 'start')
        m = re.fullmatch(r'/agents/(\d+)/schedules', path)
        if m:
            return self.add_schedule(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/schedules/(\d+)/claim', path)
        if m:
            return self.claim_schedule(int(m.group(1)), int(m.group(2)))
        m = re.fullmatch(r'/agents/(\d+)/schedules/(\d+)/done', path)
        if m:
            return self.finish_schedule(int(m.group(1)), int(m.group(2)))
        # P0-06: подтверждение предложенной агентом автоматизации — только владелец
        m = re.fullmatch(r'/agents/(\d+)/schedules/(\d+)/approve', path)
        if m:
            return self.approve_schedule(int(m.group(1)), int(m.group(2)))
        m = re.fullmatch(r'/agents/(\d+)/initiative', path)
        if m:
            return self.initiative_claim(int(m.group(1)))
        # остановка и подтверждение исполнения — только через claim/done, не через PATCH
        m = re.fullmatch(r'/agents/(\d+)/skills', path)
        if m:
            return self.skills_report(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/bind/secret', path)
        if m:
            return self.bind_secret(int(m.group(1)))
        m = re.fullmatch(r'/messages/(\d+)/rating', path)
        if m:
            return self.rate_message(int(m.group(1)))
        return self._json(404, {'error': 'нет такого пути'})

    def do_PATCH(self):  # noqa: N802
        path0 = urllib.parse.urlparse(self.path).path
        # P0-03: знакомство агент ведёт сам — PATCH /agents/{id}/onboarding доступен ему
        if not self._token_ok():
            m0 = re.fullmatch(r'/agents/(\d+)/onboarding', path0)
            if m0 and self._agent_token_ok() and self._tid_ok(int(m0.group(1))):
                return self.onboarding_update(int(m0.group(1)))
            return self._json(403, {'error': 'нет токена сайдкара'})
        path = path0
        m = re.fullmatch(r'/agents/(\d+)', path)
        if m:
            return self.set_limit(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/allow', path)
        if m:
            return self.set_allow(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/settings', path)
        if m:
            return self.update_agent(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/persona', path)
        if m:
            return self.persona_set(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/schedules/(\d+)', path)
        if m:
            return self.toggle_schedule(int(m.group(1)), int(m.group(2)))
        m = re.fullmatch(r'/agents/(\d+)/skills/([\w-]+)', path)
        if m:
            return self.skill_toggle(int(m.group(1)), m.group(2))
        m = re.fullmatch(r'/agents/(\d+)/onboarding', path)
        if m:
            return self.onboarding_update(int(m.group(1)))
        m = re.fullmatch(r'/agents/(\d+)/channels/([a-z]+)', path)
        if m:
            return self.channel_disconnect(int(m.group(1)), m.group(2))
        return self._json(404, {'error': 'нет такого пути'})

    def do_DELETE(self):  # noqa: N802
        if not self._token_ok():
            return self._json(403, {'error': 'нет токена сайдкара'})
        path = urllib.parse.urlparse(self.path).path
        ms = re.fullmatch(r'/agents/(\d+)/schedules/(\d+)', path)
        if ms:
            con0 = init_db()
            cur = con0.execute('DELETE FROM schedules WHERE id=? AND tenant_id=?',
                               (int(ms.group(2)), int(ms.group(1))))
            con0.commit()
            if not cur.rowcount:
                return self._json(404, {'ok': False, 'error': 'задачи нет', 'id': int(ms.group(2))})
            return self._json(200, {'ok': True, 'id': int(ms.group(2))})
        m = re.fullmatch(r'/agents/(\d+)', path)
        if not m:
            return self._json(404, {'error': 'нет такого пути'})
        con = init_db()
        tid = int(m.group(1))
        row = con.execute('SELECT slug, key_ref FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if (q.get('confirm') or [''])[0] != row[0]:
            return self._json(400, {'error': 'удаление без подтверждения: нужен ?confirm=<slug>'})
        if row[1]:
            Path(row[1]).unlink(missing_ok=True)
        con.execute('DELETE FROM tenants WHERE id=?', (tid,))
        con.execute('DELETE FROM usage_daily WHERE tenant_id=?', (tid,))
        event(con, tid, 'удалить агента', 'файл секретов и расход удалены')
        return self._json(200, {'ok': True})

    # --- развёртывание на сервере (вариант 3: контейнер на агента) ---
    def _ssh(self, cmd, timeout=240, stdin_data=None):
        return ssh_run(cmd, timeout=timeout, stdin_data=stdin_data)

    def _tenant_slug(self, tid):
        con = init_db()
        row = con.execute('SELECT slug FROM tenants WHERE id=?', (tid,)).fetchone()
        return row[0] if row else None

    def container_status(self, tid):
        slug = self._tenant_slug(tid)
        if not slug:
            return self._json(404, {'error': 'агента нет'})
        rc, out = self._ssh("docker inspect -f '{{.State.Running}} {{.RestartCount}} {{.State.Status}}' "
                            'agentnya-' + slug, timeout=30)
        if rc != 0:
            return self._json(200, {'slug': slug, 'exists': False, 'running': False,
                                    'detail': out.strip()[:200]})
        parts = out.split()
        return self._json(200, {'slug': slug, 'exists': True,
                                'running': parts[0] == 'true',
                                'restarts': int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0,
                                'status': parts[2] if len(parts) > 2 else 'unknown'})

    def _recreate(self, slug: str, step=None) -> tuple[bool, str]:
        """Залить ключи, подтянуть свежий репозиторий и пересоздать контейнер из state/current-image."""
        says = step or (lambda _t: None)
        envp = SECRETS / (slug + '.env')
        if not envp.exists():
            return False, 'нет файла ключей ' + str(envp)
        says('ключи')
        rc, out1 = self._ssh("umask 077; cat > /srv/agentnya/secrets/" + slug + '.env', stdin_data=envp.read_text())
        if rc != 0:
            return False, 'сервер не принял ключи: ' + out1[-300:]
        says('репозиторий')
        rc_pull, pull = self._ssh('cd /srv/agentnya && git pull -q --ff-only origin main 2>&1; '
                                  'chmod +x deploy/*.sh 2>/dev/null; echo ok; git log -1 --oneline',
                                  timeout=180)
        pull_tail = '\n'.join((pull or '').strip().splitlines()[-2:])
        if rc_pull != 0:
            pull_tail = 'репозиторий не обновился: ' + pull_tail
        rc_tag, tag_raw = self._ssh('cat /srv/agentnya/state/current-image 2>/dev/null || true',
                                    timeout=30)
        tag_raw = (tag_raw or '').strip().splitlines()[-1].strip() if tag_raw.strip() else ''
        # R10: молча подставлять latest нельзя — версия должна быть зафиксирована
        if image_ref is None:
            return False, 'не загружен модуль проверки ссылок deploy/image_ref.py'
        if not tag_raw:
            return False, ('на сервере нет /srv/agentnya/state/current-image: '
                           'принятой версии нет, разворот не начат — сначала update.sh')
        try:
            ref = image_ref.parse(tag_raw)
        except ValueError as exc:
            return False, 'state/current-image недопустим: ' + str(exc) + '; образ не подменяем'
        tag = image_ref.image_name(ref['ref'])
        says('контейнер на ' + tag)
        rc, out = self._ssh('cd /srv/agentnya && IMAGE=' + tag + ' ./deploy/add-agent.sh ' + slug, timeout=300)
        body = '\n'.join(out.strip().splitlines()[-12:])
        if rc != 0:
            return False, 'add-agent.sh завершился с кодом ' + str(rc) + '\n' + body
        # F14: `{{.Id}}` контейнера — это ID самого контейнера, а закреплён у нас ID
        # образа. Сравнивать их нельзя: успешный разворот всегда выглядел бы ошибкой.
        # Сверяем `.Image` (ID образа, на котором реально работает контейнер) и,
        # информационно, `.Config.Image` — ссылку, с которой его создали.
        _, live_img = self._ssh('docker inspect -f "{{.Image}}" agentnya-' + slug + ' 2>/dev/null || true',
                                timeout=30)
        _, live_ref = self._ssh('docker inspect -f "{{.Config.Image}}" agentnya-' + slug + ' 2>/dev/null || true',
                                timeout=30)
        live_img = (live_img or '').strip().splitlines()[-1].strip() if (live_img or '').strip() else ''
        live_ref = (live_ref or '').strip().splitlines()[-1].strip() if (live_ref or '').strip() else ''
        if not live_img:
            return False, ('не удалось прочитать образ контейнера agentnya-' + slug +
                           ': пустой ответ docker — сверка версии не выполнена\n' + body)
        if live_img != ref['digest']:
            return False, ('контейнер работает не на принятой версии: ' + live_img +
                           ' вместо ' + ref['digest'] + '\n' + body)
        # готовность приложения, а не только факт создания контейнера
        _, ready = self._ssh('docker exec agentnya-' + slug +
                             ' hermes gateway status >/dev/null 2>&1; echo rc=$?', timeout=60)
        ready = (ready or '').strip().splitlines()[-1].strip() if (ready or '').strip() else ''
        if ready != 'rc=0':
            return False, ('контейнер на принятой версии, но приложение не ответило '
                           '(hermes gateway status: ' + (ready or 'нет ответа') + ')\n' + body)
        self.last_image = ref['ref']
        return True, ('версия ' + ref['ref'] + ' · ' + (live_ref or ref['ref']) + '\n' +
                      (('репозиторий: ' + pull_tail + '\n') if pull_tail else '') + body)

    def deploy_agent(self, tid):
        slug = self._tenant_slug(tid)
        if not slug or not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,30}', slug):
            return self._json(400, {'error': 'slug агента пустой или недопустимый'})
        con = init_db()
        cur = con.execute("INSERT INTO deploys(tenant_id, slug, state, step, started_at) "
                          "VALUES(?,?,?,?,?)",
                          (tid, slug, 'running', 'очередь', now_msk()))
        dep_id = cur.lastrowid
        con.commit()
        threading.Thread(target=self._deploy_job, args=(dep_id, tid, slug), daemon=True).start()
        return self._json(202, {'ok': True, 'state': 'running', 'deploy_id': dep_id, 'slug': slug,
                                'message': 'разворот пошёл: ключи, репозиторий, образ, контейнер'})

    def _deploy_job(self, dep_id, tid, slug):
        """Фоновый разворот: пишет в deploys шаг, потом итог и хвост лога."""
        def step(text):
            c = init_db()
            c.execute('UPDATE deploys SET step=? WHERE id=?', (text, dep_id))
            c.commit()
            c.close()
        self.last_image = ''
        ok, tail = self._recreate(slug, step)
        c = init_db()
        c.execute('UPDATE deploys SET state=?, step=?, finished_at=?, output=?, image=? WHERE id=?',
                  ('ok' if ok else 'error', 'развёрнут' if ok else 'сбой', now_msk(), tail[-3000:],
                   getattr(self, 'last_image', '') or '', dep_id))
        event(c, tid, 'развернуть на сервере', ('успех\n' if ok else 'сбой\n') + tail[-300:],
              'info' if ok else 'error')
        c.commit()
        c.close()

    def deploy_status(self, tid):
        con = init_db()
        row = con.execute('SELECT id, slug, state, step, started_at, finished_at, output FROM deploys '
                          'WHERE tenant_id=? ORDER BY id DESC LIMIT 1', (tid,)).fetchone()
        if not row:
            return self._json(200, {'state': 'none'})
        return self._json(200, {'deploy_id': row[0], 'slug': row[1], 'state': row[2], 'step': row[3],
                                'started_at': row[4], 'finished_at': row[5],
                                'output': (row[6] or '')[-1500:]})

    def update_agent(self, tid: int):
        """Правка существующего агента: имя, модель, лимит, доступ, ключ DeepSeek, токен бота, персона."""
        data = self._body()
        con = init_db()
        row = con.execute('SELECT slug, key_ref, allow_users, model, quota_usd_day, display_name, persona, '
                          'key_mask, bot_mask, bot_username FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        slug, env_path, cur_allow, cur_model, cur_limit, cur_name, cur_persona, key_mask, bot_mask, uname = row
        env_path = Path(env_path or '')
        env = {}
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                if '=' in line and not line.lstrip().startswith('#'):
                    k, v = line.split('=', 1)
                    env[k.strip()] = v

        name = (data.get('display_name') or cur_name or '').strip()[:60]
        model = (data.get('model') or cur_model or 'deepseek-flash').strip()
        raw_limit = data.get('quota_usd_day', None)
        limit = float(raw_limit) if raw_limit not in (None, '') else float(cur_limit or 0)
        allow = data.get('allow_users')
        allow = (cur_allow or '') if allow is None else str(allow).strip()[:300]
        key = (data.get('deepseek_key') or '').strip()
        bot = (data.get('bot_token') or '').strip()
        persona = data.get('persona')
        persona = cur_persona if persona is None else str(persona).strip()[:2000]

        if not name:
            return self._json(400, {'error': 'нужно имя агента'})
        if model not in PRICES:
            return self._json(400, {'error': 'модель не из прайса: ' + ', '.join(PRICES)})
        if limit < 0:
            return self._json(400, {'error': 'лимит в долларах не бывает отрицательным'})
        if key and not re.fullmatch(r'sk-[A-Za-z0-9_\-]{20,}', key):
            return self._json(400, {'error': 'ключ DeepSeek: sk- и дальше латиница/цифры, без пробелов'})
        if bot and not re.fullmatch(r'\d{6,}:[A-Za-z0-9_-]{30,}', bot):
            return self._json(400, {'error': 'токен бота не похож на телеграмный (123456789:AA…)'})

        notes = []
        if key:
            ok_k, msg_k = probe_deepseek(key)
            notes.append('DeepSeek: ' + msg_k)
            if not ok_k:
                return self._json(400, {'error': 'новый ключ DeepSeek не работает: ' + msg_k})
            env['DEEPSEEK_API_KEY'] = key
            key_mask = mask(key)
        if bot:
            ok_b, msg_b, new_uname = probe_telegram(bot)
            notes.append('Telegram: ' + msg_b)
            if not ok_b:
                return self._json(400, {'error': 'новый токен бота не работает: ' + msg_b})
            env['TELEGRAM_BOT_TOKEN'] = bot
            bot_mask = mask(bot)
            uname = new_uname or uname
        env['MODEL'] = model
        env['DAILY_LIMIT_USD'] = str(limit)
        env['ALLOW_USERS'] = allow
        env.setdefault('SIDECAR_URL', 'http://127.0.0.1:8791')
        if not env.get('SIDECAR_TOKEN'):
            env['SIDECAR_TOKEN'] = secrets.token_urlsafe(24)
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text(''.join(f'{k}={v}\n' for k, v in env.items()))
        env_path.chmod(0o600)

        con.execute('UPDATE tenants SET display_name=?, model=?, quota_usd_day=?, allow_users=?, allow_ids=?, '
                    'key_mask=?, bot_mask=?, bot_username=?, persona=?, updated_at=? WHERE id=?',
                    (name, model, limit, allow, ','.join(self._allow_ids(allow)), key_mask, bot_mask, uname,
                     persona, now_msk(), tid))
        event(con, tid, 'правка агента',
              f'{name} · {model} · ${limit:.2f}/день' + (', новый ключ' if key else '')
              + (', новый бот' if bot else ''))
        if not env_path.exists():
            return self._json(500, {'error': 'файл ключей не записался'})

        # env читается только при старте процесса — пересоздаём контейнер
        ok, tail = self._recreate(slug)
        if ok:
            self.apply_allow(slug, allow)
        row = con.execute('SELECT ' + ', '.join(AGENT_COLS) + ' FROM tenants WHERE id=?', (tid,)).fetchone()
        return self._json(200 if ok else 502, {
            'ok': ok, 'agent': agent_dict(row), 'recreated': ok,
            'probe': ' · '.join(notes), 'output': tail[:1000],
            'error': None if ok else 'настройки сохранены, но контейнер не перезапустился',
        })

    def create_agent(self):
        data = self._body()
        name = (data.get('display_name') or '').strip()
        key = (data.get('deepseek_key') or '').strip()
        bot = (data.get('bot_token') or '').strip()
        model = (data.get('model') or 'deepseek-flash').strip()
        limit = float(data.get('quota_usd_day') or DEFAULT_DAILY_LIMIT_USD)
        allow = (data.get('allow_users') or '').strip()[:300]
        if not name:
            return self._json(400, {'error': 'нужно имя агента'})
        if not re.fullmatch(r'sk-[A-Za-z0-9_\-]{20,}', key):
            return self._json(400, {'error': 'ключ DeepSeek: sk- и дальше латиница/цифры, без пробелов'})
        if not re.fullmatch(r'\d{6,}:[A-Za-z0-9_-]{30,}', bot):
            return self._json(400, {'error': 'токен бота не похож на телеграмный (123456789:AA…)'})
        if model not in PRICES:
            return self._json(400, {'error': 'модель не из прайса: ' + ', '.join(PRICES)})
        if limit < 0:
            return self._json(400, {'error': 'лимит в долларах не бывает отрицательным'})

        con = init_db()
        count = con.execute('SELECT COUNT(*) FROM tenants').fetchone()[0]
        if count >= MAX_AGENTS:
            return self._json(409, {'error': f'уже {count} агента — больше {MAX_AGENTS} не создаём'})
        slug = slugify(name)
        if con.execute('SELECT 1 FROM tenants WHERE slug=?', (slug,)).fetchone():
            slug = f'{slug}-{count + 1}'

        SECRETS.mkdir(parents=True, exist_ok=True)
        env_file = SECRETS / f'{slug}.env'
        agent_token = secrets.token_urlsafe(24)
        env_file.write_text(f'DEEPSEEK_API_KEY={key}\nTELEGRAM_BOT_TOKEN={bot}\nMODEL={model}\n'
                            f'DAILY_LIMIT_USD={limit}\nSIDECAR_URL=http://127.0.0.1:8791\n'
                            f'SIDECAR_TOKEN={agent_token}\nALLOW_USERS={allow}\n')
        env_file.chmod(0o600)

        ok_k, msg_k = probe_deepseek(key)
        ok_b, msg_b, uname = probe_telegram(bot)
        probe = f'DeepSeek: {msg_k} · Telegram: {msg_b}'
        cur = con.execute(
            'INSERT INTO tenants(slug, display_name, model, key_ref, bot_token_ref, key_mask, bot_mask, '
            'bot_username, quota_usd_day, status, probe, updated_at, created_at, agent_token, allow_users) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (slug, name, model, str(env_file), str(env_file), mask(key), mask(bot), uname, limit,
             'готов к развёртыванию' if (ok_k and ok_b) else 'проверить доступы', probe,
             now_msk(), now_msk(), agent_token, allow))
        tid = cur.lastrowid
        event(con, tid, 'добавить агента', f'{slug}: лимит ${limit:.2f}/день · {probe[:100]}')
        row = con.execute('SELECT ' + ', '.join(AGENT_COLS) + ' FROM tenants WHERE id=?', (tid,)).fetchone()
        return self._json(201, {'agent': agent_dict(row), 'probe_ok': ok_k and ok_b})

    def record_usage(self):
        """Агент присылает расход токенов одного ответа — считаем деньги и копим в сутки.

        A02: деньги пишутся ровно один раз на turn_id. Повтор отчёта после
        сетевого сбоя возвращает прежнюю сумму и ничего не добавляет; бронь
        бюджета, взятая перед запросом, здесь закрывается.
        """
        data = self._body()
        tid, row, denied = self._tenant_for_write(data)
        if denied:            # ответ уже отправлен, обработчик обязан выйти
            return None
        con = init_db()
        _, model_default, limit = row
        model = (data.get('model') or model_default or 'deepseek-flash').strip()
        if model not in PRICES:
            return self._json(400, {'error': 'модель не из прайса: ' + model})
        turn_id = str(data.get('turn_id') or '').strip()[:64] or None
        admin = self._token_ok()
        if not turn_id and not admin:
            return self._json(409, {'error': 'нужен turn_id: расход без брони не принимается',
                                    'code': 'turn_id_required'})
        hold = None
        if turn_id:
            hold = con.execute('SELECT est_usd FROM budget_holds '
                               'WHERE tenant_id=? AND turn_id=?', (tid, turn_id)).fetchone()
            if hold is None and not admin:
                return self._json(409, {'error': 'нет брони на этот turn_id — платный запрос '
                                                 'не подтверждён', 'code': 'no_hold'})
        if turn_id:
            dup = con.execute('SELECT cost_usd, ts FROM usage_log WHERE tenant_id=? AND turn_id=?',
                              (tid, turn_id)).fetchone()
            if dup:
                st = budget_state(con, tid)
                return self._json(200, {'cost_usd': round(dup[0] or 0, 6), 'duplicate': True,
                                        'ts': dup[1], **st})
        hit = int(data.get('cache_hit_tokens') or data.get('prompt_cache_hit_tokens') or 0)
        miss = int(data.get('cache_miss_tokens') or data.get('prompt_cache_miss_tokens')
                   or data.get('prompt_tokens') or 0)
        out = int(data.get('completion_tokens') or data.get('tokens_out') or 0)
        if min(hit, miss, out) < 0:
            return self._json(400, {'error': 'токены не могут быть отрицательными'})
        at = datetime.now(UTC)
        if data.get('at'):
            try:
                at = datetime.fromisoformat(str(data['at']).replace('Z', '+00:00'))
                if at.tzinfo is None:
                    at = at.replace(tzinfo=UTC)
            except ValueError:
                return self._json(400, {'error': 'at не разобрать, нужен ISO-8601'})
        holidays = {r[0] for r in con.execute('SELECT date FROM holidays')}
        c = cost_usd(model, hit, miss, out, at, holidays)
        date = at.astimezone(MSK).strftime('%Y-%m-%d')
        before = budget_state(con, tid, date)['pct']
        con.execute('INSERT INTO usage_log(tenant_id, ts, model, cache_hit, cache_miss, tokens_out, '
                    'phase, cost_usd, turn_id) VALUES (?,?,?,?,?,?,?,?,?)',
                    (tid, at.strftime('%Y-%m-%d %H:%M:%S'), model, hit, miss, out,
                     'пик' if c['peak'] else 'вне пика', c['cost_usd'], turn_id))
        con.execute('''INSERT INTO usage_daily(tenant_id, date, tokens_in, tokens_out, cost_usd,
                       cost_peak_usd, cost_offpeak_usd) VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(tenant_id, date) DO UPDATE SET
                         tokens_in = tokens_in + excluded.tokens_in,
                         tokens_out = tokens_out + excluded.tokens_out,
                         cost_usd = cost_usd + excluded.cost_usd,
                         cost_peak_usd = cost_peak_usd + excluded.cost_peak_usd,
                         cost_offpeak_usd = cost_offpeak_usd + excluded.cost_offpeak_usd''',
                    (tid, date, hit + miss, out, c['cost_usd'],
                     c['cost_usd'] if c['peak'] else 0.0, 0.0 if c['peak'] else c['cost_usd']))
        if hold and c['cost_usd'] > float(hold[0]) + 1e-9:
            event(con, tid, 'расход выше брони',
                  f"оценка ${float(hold[0]):.4f}, факт ${c['cost_usd']:.4f} — оценка занижена")
        if turn_id:   # бронь закрыта: деньги уже в usage_daily
            con.execute('UPDATE budget_holds SET settled=1 WHERE tenant_id=? AND turn_id=?',
                        (tid, turn_id))
        con.commit()
        st = budget_state(con, tid, date)
        con.execute('UPDATE tenants SET last_seen_at=?, updated_at=?, status=? WHERE id=?',
                    (now_msk(), now_msk(), 'работает', tid))
        # предупреждения 80/95/100 — по одному событию на порог в сутки
        warnings = []
        for pct in BUDGET_WARN_PCTS:
            if before < pct <= st['pct']:
                warnings.append(pct)
                seen = con.execute(
                    "SELECT 1 FROM events WHERE tenant_id=? AND action=? AND substr(ts,1,10)=?",
                    (tid, f'бюджет {pct}%', date)).fetchone()
                if not seen:
                    event(con, tid, f'бюджет {pct}%',
                          f"расход ${st['spent_usd']:.4f} из ${st['limit_usd']:.2f} за {date}",
                          severity='bad' if pct >= 100 else 'info')
        auto_stop = ''
        if limit and st['spent_usd'] >= st['limit_usd']:
            was = con.execute('SELECT paused FROM tenants WHERE id=?', (tid,)).fetchone()[0]
            if not was:
                con.execute("UPDATE tenants SET paused=1, paused_reason='лимит исчерпан', "
                            "status='остановлен по лимиту' WHERE id=?", (tid,))
                event(con, tid, 'автостоп по лимиту',
                      f"расход ${st['spent_usd']:.4f} при лимите ${st['limit_usd']:.2f}/день",
                      severity='bad')
                auto_stop = 'лимит исчерпан — агент остановлен'
        con.commit()
        return self._json(200, {'cost_usd': c['cost_usd'], 'phase': 'пик' if c['peak'] else 'вне пика',
                                'auto_stop': auto_stop, 'warnings_pct': warnings,
                                'model': model, 'breakdown': {'cache_hit': c['hit_cost'],
                                                             'cache_miss': c['miss_cost'],
                                                             'output': c['out_cost']},
                                **st, 'spent_today_usd': st['spent_usd'],
                                'limit_usd': st['limit_usd'],
                                'over_limit': bool(st['pct'] >= 100),
                                'left_today_usd': st['left_usd']})

    def budget_reserve(self):
        """A02: бронь максимальной стоимости запроса до обращения к модели.

        Проверка и запись брони идут одной транзакцией BEGIN IMMEDIATE, поэтому
        два параллельных запроса не могут оба увидеть «остаток есть». Если база
        не отвечает, ответ — 503: агент обязан остановиться, а не тратить вслепую.
        """
        data = self._body()
        try:
            tid, row, err = self._tenant_for_write(data)
        except sqlite3.Error as e:
            sys.stderr.write(f'[sidecar] учёт бюджета недоступен: {e.__class__.__name__}\n')
            return self._json(503, {'error': 'учёт бюджета недоступен — платный запрос запрещён '
                                            '(fail-closed)', 'code': 'budget_unavailable'})
        if err:
            return err
        turn_id = str(data.get('turn_id') or '').strip()[:64]
        if not turn_id:
            return self._json(400, {'error': 'нужен turn_id: без него нет защиты от двойного списания'})
        model = (data.get('model') or (row[1] if row else '') or 'deepseek-flash').strip()
        admin = self._token_ok()
        try:
            est = float(data.get('est_usd') or 0)
            tin = int(data.get('est_input_tokens') or 0)
            tout = int(data.get('est_output_tokens') or 0)
        except (TypeError, ValueError):
            return self._json(400, {'error': 'est_usd и оценки токенов должны быть числами'})
        if not admin:
            # A02/P0-07: агенту заявленный est_usd не верим — верхнюю оценку считает панель
            # по токенам с потолком выхода. Иначе бронь занижается и дневной лимит пробивается.
            if not (tin or tout):
                return self._json(400, {'error': 'нужна серверная оценка: est_input_tokens '
                                                 'и est_output_tokens', 'code': 'estimate_required'})
            tout = min(tout, MAX_OUTPUT_TOKENS)
            _c = init_db()
            holidays = {r[0] for r in _c.execute('SELECT date FROM holidays')}
            _c.close()
            est = max_cost_usd(model, tin, tout, datetime.now(UTC), holidays)
        elif est <= 0 and (tin or tout):
            tout = min(tout, MAX_OUTPUT_TOKENS)
            _c = init_db()
            holidays = {r[0] for r in _c.execute('SELECT date FROM holidays')}
            _c.close()
            est = max_cost_usd(model, tin, tout, datetime.now(UTC), holidays)
        if est <= 0:
            return self._json(400, {'error': 'нужна оценка: est_usd или est_input_tokens+est_output_tokens'})
        try:
            con = init_db()
            con.isolation_level = None
            con.execute('BEGIN IMMEDIATE')
            try:
                held = con.execute('SELECT est_usd, date FROM budget_holds '
                                   'WHERE tenant_id=? AND turn_id=?', (tid, turn_id)).fetchone()
                if held:
                    con.execute('COMMIT')
                    st = budget_state(con, tid)
                    con.close()
                    return self._json(200, {'ok': True, 'est_usd': round(held[0], 6),
                                            'duplicate': True, **st})
                date = today_msk()
                st = budget_state(con, tid, date)
                if st['spent_usd'] + st['reserved_usd'] + est > st['limit_usd'] + 1e-9:
                    con.execute('ROLLBACK')
                    con.close()
                    return self._json(429, {
                        'error': f"дневной лимит ${st['limit_usd']:.2f} исчерпан: "
                                 f"израсходовано ${st['spent_usd']:.4f}, "
                                 f"забронировано ${st['reserved_usd']:.4f}, "
                                 f"запрос стоит до ${est:.4f}",
                        'code': 'budget_exhausted', 'est_usd': round(est, 6), **st})
                con.execute('INSERT INTO budget_holds(turn_id, tenant_id, date, est_usd, created_at) '
                            'VALUES (?,?,?,?,?)', (turn_id, tid, date, est, now_msk()))
                con.execute('COMMIT')
            except Exception:
                con.execute('ROLLBACK')
                raise
        except sqlite3.Error as e:
            sys.stderr.write(f'[sidecar] учёт бюджета недоступен: {e.__class__.__name__}\n')
            return self._json(503, {'error': 'учёт бюджета недоступен — платный запрос запрещён '
                                            '(fail-closed)', 'code': 'budget_unavailable'})
        st = budget_state(con, tid)
        con.close()
        crossed = [p for p in BUDGET_WARN_PCTS if st['pct'] >= p]
        return self._json(200, {'ok': True, 'est_usd': round(est, 6),
                                'warnings_pct': crossed, **st})

    def budget_view(self):
        """Текущее состояние бюджета: агенту — своё, админу — по slug."""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if self._token_ok():
            slug = (q.get('agent') or [''])[0].strip()
            con = init_db()
            row = con.execute('SELECT id FROM tenants WHERE slug=?', (slug,)).fetchone()
            if not row:
                return self._json(404, {'error': 'агента нет: ' + (slug or '—')})
            return self._json(200, budget_state(con, int(row[0])))
        if not self._agent_token_ok():
            return self._deny_auth()
        con = init_db()
        st = budget_state(con, int(self._agent_id))
        con.close()
        return self._json(200, st)

    # --- новые ручки админки (блок управления агентами) ---
    def _tenant_for_write(self, data: dict):
        """R05: агент пишет расход и сообщения только за себя; админ — за кого укажет.

        Токен агента больше не даёт права выбрать чужой tenant_id из тела запроса.

        Возвращает `(tenant_id, row, denied)`. Третий элемент — **bool**, а не ответ
        `_json`: `_json` пишет в сокет и возвращает None, поэтому прежний вариант
        `if err:` пропускал отказ дальше и вызывающий падал на `row=None`
        (`TypeError`, обработчик обрывался после уже отправленного 403).
        Отказ уже записан в ответ — вызывающему остаётся только выйти.
        """
        slug = (data.get('agent') or data.get('slug') or '').strip()
        con = init_db()
        if self._token_ok():
            row = con.execute('SELECT id, model, quota_usd_day FROM tenants '
                              'WHERE slug=? OR lower(display_name)=lower(?)', (slug, slug)).fetchone()
            if not row:
                self._json(404, {'error': 'агента нет: ' + (slug or '—')})
                return None, None, True
            return int(row[0]), row, False
        if not self._agent_token_ok():
            self._deny_auth()
            return None, None, True
        if slug:
            own = con.execute('SELECT slug, display_name FROM tenants WHERE id=?',
                              (self._agent_id,)).fetchone()
            names = {str(own[0]).lower(), str(own[1] or '').lower()} if own else set()
            if slug.lower() not in names:
                self._json(403, {'error': 'токен агента пишет только за своего агента'})
                return None, None, True
        row = con.execute('SELECT id, model, quota_usd_day FROM tenants WHERE id=?',
                          (self._agent_id,)).fetchone()
        if not row:
            self._json(404, {'error': 'агента нет'})
            return None, None, True
        return int(row[0]), row, False

    def _agent_token_ok(self) -> bool:
        """Агент отчитывается о расходе своим токеном из tenant-env, а не админским."""
        got = (self.headers.get('X-Agent-Token') or '').strip()
        if not got:
            return False
        con = init_db()
        row = con.execute('SELECT id, slug FROM tenants WHERE agent_token=?', (got,)).fetchone()
        if not row:
            return False
        self._agent_id, self._agent_slug = int(row[0]), row[1]
        return True

    def _tid_ok(self, tid: int) -> bool:
        """R05: данные агента доступны только ему самому; админ видит всех."""
        if self._token_ok():
            return True
        if not self._agent_token_ok():
            return False
        return int(getattr(self, '_agent_id', -1)) == int(tid)

    def set_limit(self, tid: int):
        data = self._body()
        con = init_db()
        row = con.execute('SELECT slug, key_ref, quota_usd_day FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        try:
            limit = float(data.get('quota_usd_day'))
        except (TypeError, ValueError):
            return self._json(400, {'error': 'лимит — число в долларах'})
        if limit < 0:
            return self._json(400, {'error': 'лимит не бывает отрицательным'})
        old = float(row[2] or 0)
        con.execute("UPDATE tenants SET quota_usd_day=?, updated_at=?, "
                    "paused=CASE WHEN paused_reason='лимит исчерпан' THEN 0 ELSE paused END, "
                    "paused_reason=CASE WHEN paused_reason='лимит исчерпан' THEN NULL ELSE paused_reason END, "
                    "status=CASE WHEN paused_reason='лимит исчерпан' THEN 'готов к развёртыванию' ELSE status END "
                    "WHERE id=?", (limit, now_msk(), tid))
        env_file = Path(row[1] or '')
        if env_file.exists():
            keep = [l for l in env_file.read_text().splitlines() if not l.startswith('DAILY_LIMIT_USD=')]
            keep.append(f'DAILY_LIMIT_USD={limit}')
            env_file.write_text('\n'.join(keep) + '\n')
            env_file.chmod(0o600)
        event(con, tid, 'изменить лимит', f'${old:.2f} → ${limit:.2f} в день')
        return self._json(200, {'ok': True, 'limit_usd': limit})

    @staticmethod
    def _allow_ids(text: str) -> list[str]:
        """Из «123456789, @nick» берём только числовые ID: Telegram-гейт сверяет user_id.
        Ник оставляем как справку, но ограничение работает по ID."""
        out = []
        for part in re.split(r'[,;\s]+', text or ''):
            part = part.strip().lstrip('@')
            if re.fullmatch(r'\d{4,15}', part) and part not in out:
                out.append(part)
        return out

    def apply_allow(self, slug: str, allow: str) -> tuple[bool, str]:
        """Прописать allow_from в config.yaml живого контейнера. Пусто — снять ограничение."""
        rc0, st = self._ssh("docker inspect -f '{{.State.Running}}' agentnya-" + slug, timeout=20)
        if rc0 != 0 or 'true' not in st:
            return True, 'агент не запущен — применится при развёртывании'
        ids = self._allow_ids(allow)
        if ids:
            inner = "hermes config set telegram.allow_from '" + json.dumps(ids) + "'"
        else:
            inner = 'hermes config unset telegram.allow_from'
        rc, out = self._ssh('docker exec agentnya-' + slug + ' ' + inner + ' 2>&1 | tail -2', timeout=90)
        return rc == 0, out.strip()[-300:]

    def agent_settings(self, tid: int):
        """Текущие настройки агента для формы: без секретов, ключи только маской."""
        con = init_db()
        row = con.execute('SELECT id, slug, display_name, model, quota_usd_day, allow_users, persona, '
                          'key_mask, bot_mask, bot_username, status FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        keys = ('id', 'slug', 'display_name', 'model', 'quota_usd_day', 'allow_users', 'persona',
                'key_mask', 'bot_mask', 'bot_username', 'status')
        d = dict(zip(keys, row))
        d['models'] = list(PRICES)
        return self._json(200, {'agent': d})

    def set_allow(self, tid: int):
        """Кому агент отвечает: список ID и/или ников Telegram. Пусто — отвечает всем."""
        data = self._body()
        allow = (data.get('allow_users') or '').strip()[:300]
        con = init_db()
        row = con.execute('SELECT slug, key_ref, allow_users FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        slug, env_path, old = row[0], Path(row[1] or ''), (row[2] or '')
        ids = self._allow_ids(allow)
        con.execute('UPDATE tenants SET allow_users=?, allow_ids=?, updated_at=? WHERE id=?',
                    (allow, ','.join(ids), now_msk(), tid))
        if env_path.exists():
            keep = [l for l in env_path.read_text().splitlines() if not l.startswith('ALLOW_USERS=')]
            keep.append('ALLOW_USERS=' + allow)
            env_path.write_text('\n'.join(keep) + '\n')
            env_path.chmod(0o600)
        ok, detail = self.apply_allow(slug, allow)
        event(con, tid, 'изменить доступ', (old or 'все') + ' → ' + (allow or 'все'))
        nick_only = [p.strip() for p in re.split(r'[,;\s]+', allow) if p.strip().startswith('@')]
        return self._json(200, {
            'ok': True, 'allow_users': allow, 'ids': ids, 'applied': ok, 'detail': detail,
            'note': ('Агент ограничен этими ID.' if ids else
                     'Список пуст — отвечает всем.') +
                    (' Ники в ID не переводятся: укажите числовой ID.' if nick_only and not ids else ''),
        })

    def toggle_agent(self, tid: int, start: bool):
        con = init_db()
        row = con.execute('SELECT slug FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        slug = row[0]
        if start:
            con.execute("UPDATE tenants SET paused=0, paused_reason=NULL, stop_until=NULL, "
                        "status='готов к развёртыванию', updated_at=? WHERE id=?", (now_msk(), tid))
            ok, note = container_start(slug)
            st = container_state(slug, fresh=True)
            event(con, tid, 'запустить агента', note, 'info' if ok else 'error')
            return self._json(200 if ok else 502, {
                'ok': ok, 'paused': False, 'container': st, 'note': note,
                'status': 'работает' if ok else 'флаг снят',
                'error': None if ok else 'флаг снят, но контейнер не поднялся: ' + note})
        con.execute("UPDATE tenants SET paused=1, paused_reason='остановлен вручную', status='остановлен', "
                    "updated_at=? WHERE id=?", (now_msk(), tid))
        ok, note = container_stop(slug)
        st = container_state(slug, fresh=True)
        event(con, tid, 'остановить агента', note, 'info' if ok else 'error')
        return self._json(200 if ok else 502, {
            'ok': ok, 'paused': True, 'container': st, 'note': note,
            'status': 'остановлен' if ok else 'контейнер ещё работает',
            'error': None if ok else 'флаг поставлен, но агент продолжает работать: ' + note})

    def events_json(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        agent = (q.get('agent') or [''])[0]
        try:
            limit = min(200, max(1, int((q.get('limit') or ['30'])[0])))
        except ValueError:
            limit = 30
        con = init_db()
        sql = ('SELECT e.ts, e.actor, e.tenant_id, e.action, e.result, e.severity, t.display_name '
               'FROM events e LEFT JOIN tenants t ON t.id=e.tenant_id')
        args: list = []
        if agent.isdigit():
            sql += ' WHERE e.tenant_id=?'
            args.append(int(agent))
        sql += ' ORDER BY e.id DESC LIMIT ?'
        args.append(limit)
        rows = con.execute(sql, args).fetchall()
        return self._json(200, {'events': [
            {'ts': r[0], 'actor': r[1], 'tenant_id': r[2], 'action': r[3], 'result': r[4],
             'severity': r[5] or 'info', 'agent': r[6]} for r in rows]})

    def usage7(self, tid: int):
        con = init_db()
        rows = con.execute("SELECT date, cost_usd, cost_peak_usd, cost_offpeak_usd, tokens_in, tokens_out "
                           "FROM usage_daily WHERE tenant_id=? AND date>=date('now','-6 day') ORDER BY date",
                           (tid,)).fetchall()
        days = [{'date': r[0], 'cost_usd': round(r[1] or 0, 4), 'peak_usd': round(r[2] or 0, 4),
                 'offpeak_usd': round(r[3] or 0, 4), 'tokens_in': r[4] or 0, 'tokens_out': r[5] or 0}
                for r in rows]
        return self._json(200, {'days': days, 'total_usd': round(sum(d['cost_usd'] for d in days), 4)})

    def usage_days(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            days = min(90, max(1, int((q.get('days') or ['7'])[0])))
        except ValueError:
            days = 7
        con = init_db()
        rows = con.execute('SELECT date, SUM(cost_usd), SUM(cost_peak_usd), SUM(cost_offpeak_usd), '
                           'SUM(tokens_in), SUM(tokens_out) FROM usage_daily '
                           'GROUP BY date ORDER BY date DESC LIMIT ?', (days,)).fetchall()
        rows.reverse()
        return self._json(200, {
            'days': [{'date': r[0], 'cost_usd': round(r[1] or 0, 4), 'peak_usd': round(r[2] or 0, 4),
                      'offpeak_usd': round(r[3] or 0, 4), 'tokens_in': r[4], 'tokens_out': r[5]}
                     for r in rows],
            'total_usd': round(sum(r[1] or 0 for r in rows), 4)})

    def _month_rows(self, month: str, tid=None):
        con = init_db()
        m = re.fullmatch(r'\d{4}-\d{2}', month)
        if not m:
            month = now_msk()[:7]
        sql = ('SELECT tenant_id, date, cost_usd, cost_peak_usd, cost_offpeak_usd, tokens_in, tokens_out '
               "FROM usage_daily WHERE substr(date,1,7)=?")
        args: list = [month]
        if tid:
            sql += ' AND tenant_id=?'
            args.append(tid)
        rows = con.execute(sql + ' ORDER BY date', args).fetchall()
        return con, month, rows

    def _report_data(self, month: str, tid):
        con, month, rows = self._month_rows(month, tid)
        agents = con.execute('SELECT id, display_name, model, quota_usd_day FROM tenants' +
                             (' WHERE id=?' if tid else ''), (tid,) if tid else ()).fetchall()
        out = []
        for aid, name, model, limit in agents:
            mine = [r for r in rows if r[0] == aid]
            req = con.execute("SELECT COUNT(*) FROM usage_log WHERE tenant_id=? AND substr(ts,1,7)=?",
                              (aid, month)).fetchone()[0]
            acts = con.execute("SELECT action, COUNT(*) FROM events WHERE tenant_id=? AND substr(ts,1,7)=? "
                               "GROUP BY action ORDER BY 2 DESC LIMIT 6", (aid, month)).fetchall()
            out.append({
                'agent': name, 'model': model, 'limit_usd_day': float(limit or 0),
                'days': len(mine), 'requests': req,
                'cost_usd': round(sum(r[2] or 0 for r in mine), 4),
                'peak_usd': round(sum(r[3] or 0 for r in mine), 4),
                'offpeak_usd': round(sum(r[4] or 0 for r in mine), 4),
                'tokens_in': sum(r[5] or 0 for r in mine), 'tokens_out': sum(r[6] or 0 for r in mine),
                'by_day': [{'date': r[1], 'cost_usd': round(r[2] or 0, 4)} for r in mine],
                'actions': [{'action': a, 'count': c} for a, c in acts],
            })
        return {'month': month, 'agents': out, 'total_usd': round(sum(a['cost_usd'] for a in out), 4)}

    def report(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        tid = (q.get('agent') or [''])[0]
        return self._json(200, self._report_data((q.get('month') or [now_msk()[:7]])[0],
                                                 int(tid) if tid.isdigit() else None))

    def report_html(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        tid = (q.get('agent') or [''])[0]
        month = (q.get('month') or [now_msk()[:7]])[0]
        payload = self._report_data(month, int(tid) if tid.isdigit() else None)
        months = {'01': 'январь', '02': 'февраль', '03': 'март', '04': 'апрель', '05': 'май', '06': 'июнь',
                  '07': 'июль', '08': 'август', '09': 'сентябрь', '10': 'октябрь', '11': 'ноябрь', '12': 'декабрь'}
        mm = payload.get('month') or month
        title = f"{months.get(mm[5:7], mm[5:7])} {mm[:4]}"
        cards, tables = [], []
        for a in payload.get('agents', []):
            cards.append(
                '<div class="card"><div class="nm">' + html.escape(a['agent']) + '</div>'
                '<div class="cost">' + f"{a['cost_usd']:.4f} $" + '</div>'
                '<div class="sub">' + f"дней в работе: {a['days']} · запросов: {a['requests']}" + '</div>'
                '<div class="sub">' + ('вход %s / выход %s токенов' % (f"{a['tokens_in']:,}".replace(',', ' '),
                                                                     f"{a['tokens_out']:,}".replace(',', ' '))) + '</div>'
                '<div class="sub">' + f"пик {a['peak_usd']:.4f} $ · вне пика {a['offpeak_usd']:.4f} $" + '</div>'
                '</div>')
            if a['by_day']:
                rows = ''.join('<tr><td>' + d['date'] + '</td><td>' + f"{d['cost_usd']:.4f} $" + '</td></tr>'
                               for d in a['by_day'])
                tables.append('<h3>' + html.escape(a['agent']) + ' — по дням</h3><table><tr><th>День</th><th>Стоимость</th></tr>'
                              + rows + '</table>')
            if a['actions']:
                tables.append('<h3>' + html.escape(a['agent']) + ' — что делал</h3><ul>' +
                              ''.join('<li>' + html.escape(x['action']) + ' — ' + str(x['count']) + ' раз</li>'
                                      for x in a['actions']) + '</ul>')
        doc = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<title>Отчёт за {title}</title><style>
body{{font:15px/1.6 -apple-system,"Segoe UI",Arial,sans-serif;color:#1c2430;max-width:760px;margin:32px auto;padding:0 20px}}
h1{{font-size:24px;margin:0 0 4px}} .lead{{color:#5b6675;margin-bottom:24px}}
.cards{{display:flex;gap:14px;flex-wrap:wrap;margin:18px 0}}
.card{{border:1px solid #dfe4ea;border-radius:10px;padding:14px 18px;min-width:200px}}
.nm{{font-weight:600}} .cost{{font-size:22px;font-weight:700;margin:4px 0}}
.sub{{color:#5b6675;font-size:13px}}
table{{border-collapse:collapse;width:100%;margin:8px 0 20px}}
th,td{{border-bottom:1px solid #e8ecf1;padding:7px 8px;text-align:left;font-size:14px}}
th{{color:#5b6675;font-size:12px;text-transform:uppercase;letter-spacing:.04em}}
h3{{font-size:15px;margin:20px 0 6px}} ul{{margin:6px 0 18px;padding-left:20px}}
.how{{background:#f5f7fa;border-radius:10px;padding:14px 18px;font-size:13.5px;color:#3a4554;margin-top:26px}}
footer{{color:#8b95a3;font-size:12px;margin-top:26px}}
@media print{{body{{margin:0}} .how{{break-inside:avoid}}}}
</style></head><body>
<h1>Отчёт за {title}</h1>
<div class="lead">Агенты на платформе Агентня · расход считается по фактическим токенам</div>
<div class="cards">{''.join(cards) or '<div class="card">Расхода за месяц нет</div>'}</div>
<div class="lead">Итого за месяц: <b>{payload.get('total_usd', 0):.4f} $</b></div>
{''.join(tables)}
<div class="how"><b>Как проверить</b><br>
1. Стоимость = токены (вход из кеша, вход без кеша, выход) × цена модели по прайсу DeepSeek.<br>
2. Пиковые часы — 01:00–04:00 и 06:00–10:00 UTC по будням, в них ставка выше; в отчёте расход в пик и вне пика дан отдельно.<br>
3. Каждая строка расхода — отдельный запрос агента, он виден в журнале панели с ценой и временем.</div>
<footer>Подготовлено автоматически {now_msk()} · данные из журнала панели агентов</footer>
</body></html>"""
        body = doc.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    # --- сообщения агента, оценки, расписание, навыки, персона ---
    def post_message(self):
        """Техническая статистика ответа: канал, длины, токены, цена, ошибка.

        A01: текст запроса и ответа панель не принимает и не хранит. Поля
        user_text/answer_text остаются в запросе только для совместимости со
        старыми агентами — из них берётся длина, содержимое отбрасывается.
        Деньги считает /usage; здесь только привязка к turn_id.
        """
        data = self._body()
        tid, row, denied = self._tenant_for_write(data)
        if denied:            # ответ уже отправлен, обработчик обязан выйти
            return None
        con = init_db()
        _, model_default, _limit = row
        model = (data.get('model') or model_default or 'deepseek-flash').strip()
        turn_id = str(data.get('turn_id') or '').strip()[:64] or None
        if turn_id:
            dup = con.execute('SELECT id, cost_usd FROM messages WHERE tenant_id=? AND turn_id=?',
                              (tid, turn_id)).fetchone()
            if dup:
                return self._json(200, {'ok': True, 'id': dup[0],
                                        'cost_usd': round(dup[1] or 0, 6), 'duplicate': True})
        try:
            uchars = int(data.get('user_chars')
                         if data.get('user_chars') is not None
                         else len(str(data.get('user_text') or '')))
            achars = int(data.get('answer_chars')
                         if data.get('answer_chars') is not None
                         else len(str(data.get('answer_text') or '')))
        except (TypeError, ValueError):
            return self._json(400, {'error': 'длины сообщений — целые числа'})
        uchars, achars = max(0, uchars), max(0, achars)
        hit = int(data.get('cache_hit_tokens') or data.get('prompt_cache_hit_tokens') or 0)
        miss = int(data.get('cache_miss_tokens') or data.get('prompt_cache_miss_tokens')
                   or data.get('prompt_tokens') or 0)
        out = int(data.get('completion_tokens') or data.get('tokens_out') or 0)
        cost = 0.0
        if turn_id:
            u = con.execute('SELECT cost_usd FROM usage_log WHERE tenant_id=? AND turn_id=?',
                            (tid, turn_id)).fetchone()
            if u:
                cost = float(u[0] or 0)
        elif hit or miss or out:   # старый клиент без turn_id: цена справочно, в сутки не идёт
            at = datetime.now(UTC)
            holidays = {r[0] for r in con.execute('SELECT date FROM holidays')}
            if model in PRICES:
                cost = cost_usd(model, hit, miss, out, at, holidays)['cost_usd']
        cur = con.execute('INSERT INTO messages(tenant_id, ts, channel, user_chars, answer_chars, '
                          'tokens_in, tokens_out, cost_usd, turn_id, error_code) '
                          'VALUES (?,?,?,?,?,?,?,?,?,?)',
                          (tid, now_msk(), (data.get('channel') or 'telegram')[:20],
                           uchars, achars, hit + miss, out, cost, turn_id,
                           str(data.get('error_code') or '').strip()[:40] or None))
        con.commit()
        return self._json(200, {'ok': True, 'id': cur.lastrowid, 'cost_usd': round(cost, 6)})

    def messages_list(self, tid: int):
        """A01: только статистика — без текста запросов, ответов и ошибок."""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            limit = min(100, max(1, int((q.get('limit') or ['20'])[0])))
        except ValueError:
            limit = 20
        con = init_db()
        rows = con.execute('SELECT id, ts, channel, user_chars, answer_chars, tokens_in, tokens_out, '
                           'cost_usd, rating, turn_id, error_code FROM messages '
                           'WHERE tenant_id=? ORDER BY id DESC LIMIT ?', (tid, limit)).fetchall()
        tot = con.execute('SELECT COUNT(*), COALESCE(SUM(cost_usd),0), '
                          'SUM(CASE WHEN rating=1 THEN 1 ELSE 0 END), '
                          'SUM(CASE WHEN rating=-1 THEN 1 ELSE 0 END) FROM messages WHERE tenant_id=?',
                          (tid,)).fetchone()
        n = tot[0] or 0
        return self._json(200, {'messages': [
            {'id': r[0], 'ts': r[1], 'channel': r[2],
             'user_chars': r[3] or 0, 'answer_chars': r[4] or 0,
             'tokens_in': r[5], 'tokens_out': r[6], 'cost_usd': round(r[7] or 0, 6),
             'rating': r[8], 'turn_id': r[9], 'error_code': r[10]}
            for r in rows],
            'count': n, 'cost_usd': round(tot[1] or 0, 4),
            'avg_cost_usd': round((tot[1] or 0) / n, 6) if n else 0,
            'good': tot[2] or 0, 'bad': tot[3] or 0,
            'privacy': 'содержание переписки не хранится (A01)'})

    def rate_message(self, mid: int):
        data = self._body()
        try:
            rating = int(data.get('rating') or 0)
        except (TypeError, ValueError):
            return self._json(400, {'error': 'оценка: 1 — хорошо, -1 — плохо, 0 — снять'})
        if rating not in (-1, 0, 1):
            return self._json(400, {'error': 'оценка: 1 — хорошо, -1 — плохо, 0 — снять'})
        con = init_db()
        row = con.execute('SELECT tenant_id FROM messages WHERE id=?', (mid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'сообщения нет'})
        con.execute('UPDATE messages SET rating=?, rated_at=? WHERE id=?',
                    (rating or None, now_msk(), mid))
        con.commit()
        return self._json(200, {'ok': True, 'rating': rating or None})

    def schedules_list(self, tid: int):
        con = init_db()
        rows = con.execute('SELECT id, title, prompt, at_time, days, enabled, last_run, status, run_date FROM schedules '
                           'WHERE tenant_id=? ORDER BY at_time', (tid,)).fetchall()
        return self._json(200, {'schedules': [
            {'id': r[0], 'title': r[1], 'prompt': r[2], 'at_time': r[3], 'days': r[4],
             'enabled': bool(r[5]), 'last_run': r[6], 'status': r[7] or 'idle',
             'run_date': r[8]} for r in rows]})

    def add_schedule(self, tid: int):
        data = self._body()
        title = (data.get('title') or '').strip()[:80]
        prompt = (data.get('prompt') or '').strip()[:2000]
        at_time = (data.get('at_time') or '').strip()
        days = (data.get('days') or '1234567').strip()
        if not title or not prompt:
            return self._json(400, {'error': 'нужны название и что делать'})
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', at_time):
            return self._json(400, {'error': 'время в виде ЧЧ:ММ'})
        if not re.fullmatch(r'[1-7]{1,7}', days):
            return self._json(400, {'error': 'дни — цифры 1..7, например 12345'})
        con = init_db()
        if not con.execute('SELECT 1 FROM tenants WHERE id=?', (tid,)).fetchone():
            return self._json(404, {'error': 'агента нет'})
        # P0-06: автоматизацию, которую предложил сам агент, включать без владельца нельзя.
        requested_by = (data.get('requested_by') or 'owner').strip()
        if requested_by not in ('owner', 'agent'):
            return self._json(400, {'error': 'requested_by: owner или agent'})
        agent_made = requested_by == 'agent'
        cur = con.execute(
            'INSERT INTO schedules(tenant_id, title, prompt, at_time, days, enabled, status, '
            'consent_at, requested_by) VALUES (?,?,?,?,?,?,?,?,?)',
            (tid, title, prompt, at_time, days, 0 if agent_made else 1,
             'proposed' if agent_made else 'idle', None if agent_made else now_msk(),
             requested_by))
        con.commit()
        return self._json(200, {'ok': True, 'id': cur.lastrowid,
                                'needs_approval': agent_made})

    def approve_schedule(self, tid: int, sid: int):
        """Владелец подтверждает предложенную агентом автоматизацию — только тогда она работает."""
        con = init_db()
        row = con.execute('SELECT enabled, status FROM schedules WHERE id=? AND tenant_id=?',
                          (sid, tid)).fetchone()
        if not row:
            return self._json(404, {'error': 'задачи нет'})
        con.execute("UPDATE schedules SET enabled=1, status='idle', consent_at=? WHERE id=?",
                    (now_msk(), sid))
        con.commit()
        return self._json(200, {'ok': True, 'id': sid, 'approved': True})

    def initiative_claim(self, tid: int):
        """Разовая метка инициативы на сутки: инициативное — одно в день (P0-06)."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        kind = (data.get('kind') or 'proactive').strip()
        if kind not in ('proactive', 'digest', 'reflection', 'feedback'):
            return self._json(400, {'error': 'kind: proactive, digest, reflection или feedback'})
        day = today_msk()
        con = init_db()
        con.execute('DELETE FROM initiatives WHERE date<?', (day,))
        used = {r[0] for r in con.execute(
            'SELECT kind FROM initiatives WHERE tenant_id=? AND date=?', (tid, day))}
        if kind == 'proactive' and 'proactive' in used:
            con.commit()
            return self._json(409, {'ok': False, 'reason': 'инициативное обращение сегодня уже было',
                                    'used': sorted(used)})
        if kind in used:
            con.commit()
            return self._json(409, {'ok': False, 'reason': f'{kind} сегодня уже был',
                                    'used': sorted(used)})
        con.execute('INSERT INTO initiatives(tenant_id, date, kind, created_at) VALUES (?,?,?,?)',
                    (tid, day, kind, now_msk()))
        con.commit()
        return self._json(200, {'ok': True, 'kind': kind, 'date': day})

    # ---------- P0-12: поддержка и обратная связь
    HELP_TOPICS = (
        ('поставить задачу', 'Напишите своими словами, что нужно сделать. Агент уточнит срок и '
                             'покажет, что понял, прежде чем делать.'),
        ('мои данные', 'Переписка не хранится: остаются только длина реплик и расход. '
                       'Всё остальное лежит в вашем собственном томе и соседям не видно.'),
        ('что агент делает сам', 'Сводку, напоминание о сроке и одну инициативу в день агент '
                                 'делает без спроса. Новые автоматизации — только с вашего согласия.'),
        ('как всё отключить', 'Скажите «не пиши сам» — инициативные сообщения выключаются. '
                              'Полностью остановить агента может администратор.'),
        ('оценка ответа', 'Под ответом можно поставить «полезно» или «мимо» и одним предложением '
                          'сказать, что не так. Текст переписки при этом не передаётся.'),
        ('передать вопрос человеку', 'Агент сначала пробует ответить сам. Передача администратору — '
                                     'только после вашего «да», одним коротким описанием.'),
    )

    def help_topics(self):
        return self._json(200, {'topics': [{'id': i, 'title': t, 'body': b}
                                           for i, (t, b) in enumerate(self.HELP_TOPICS, 1)]})

    def feedback_add(self, tid: int):
        """Оценка или предложение участника: текст только тот, что написал он сам."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        kind = (data.get('kind') or '').strip()
        if kind not in ('like', 'dislike', 'suggestion', 'complaint'):
            return self._json(400, {'error': 'kind: like, dislike, suggestion или complaint'})
        text = (data.get('text') or '').strip()[:500]
        con = init_db()
        cur = con.execute('INSERT INTO feedback(tenant_id, kind, turn_id, text, created_at) '
                          'VALUES (?,?,?,?,?)',
                          (tid, kind, (data.get('turn_id') or None), text or None, now_msk()))
        con.commit()
        return self._json(200, {'ok': True, 'id': cur.lastrowid})

    def feedback_list(self, tid: int):
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        con = init_db()
        rows = con.execute('SELECT id, kind, turn_id, text, created_at FROM feedback '
                           'WHERE tenant_id=? ORDER BY id DESC LIMIT 200', (tid,)).fetchall()
        counts = dict(con.execute('SELECT kind, count(*) FROM feedback WHERE tenant_id=? '
                                  'GROUP BY kind', (tid,)).fetchall())
        con.commit()
        return self._json(200, {'counts': counts,
                                'items': [{'id': r[0], 'kind': r[1], 'turn_id': r[2],
                                           'text': r[3], 'created_at': r[4]} for r in rows]})

    def escalation_open(self, tid: int):
        """Черновик передачи администратору: пока согласия нет, ничего никуда не уходит."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        summary = (data.get('summary') or '').strip()[:400]
        if not summary:
            return self._json(400, {'error': 'нужно короткое описание вопроса'})
        con = init_db()
        cur = con.execute("INSERT INTO escalations(tenant_id, summary, status, created_at) "
                          "VALUES (?,?,'awaiting_consent',?)", (tid, summary, now_msk()))
        con.commit()
        return self._json(200, {'ok': True, 'id': cur.lastrowid, 'status': 'awaiting_consent',
                                'note': 'администратору пока ничего не передано'})

    def escalation_decide(self, tid: int, eid: int):
        """Согласие или отказ владельца. При отказе описание удаляется, а не хранится."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        consent = data.get('consent')
        if not isinstance(consent, bool):
            return self._json(400, {'error': 'нужен явный ответ consent: true или false'})
        con = init_db()
        row = con.execute('SELECT summary, status FROM escalations WHERE id=? AND tenant_id=?',
                          (eid, tid)).fetchone()
        if not row:
            return self._json(404, {'error': 'черновика нет'})
        if row[1] != 'awaiting_consent':
            return self._json(409, {'error': f'уже решено: {row[1]}'})
        if consent:
            con.execute("UPDATE escalations SET status='approved', decided_at=? WHERE id=?",
                        (now_msk(), eid))
            con.commit()
            notify_admin('эскалация с согласия', f'агент {tid}: {row[0]}', 'warning')
            return self._json(200, {'ok': True, 'id': eid, 'status': 'approved'})
        con.execute("UPDATE escalations SET status='refused', summary=NULL, decided_at=? "
                    "WHERE id=?", (now_msk(), eid))
        con.commit()
        return self._json(200, {'ok': True, 'id': eid, 'status': 'refused',
                                'note': 'отказ соблюдён: описание удалено'})

    def escalation_list(self, tid: int):
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        con = init_db()
        rows = con.execute('SELECT id, status, created_at, decided_at FROM escalations '
                           'WHERE tenant_id=? ORDER BY id DESC LIMIT 100', (tid,)).fetchall()
        con.commit()
        return self._json(200, {'items': [{'id': r[0], 'status': r[1], 'created_at': r[2],
                                           'decided_at': r[3]} for r in rows]})

    def automations_review(self, tid: int):
        """Недельная ревизия: что предложить владельцу. Действующие не останавливаем сами."""
        con = init_db()
        rows = con.execute(
            'SELECT id, title, at_time, days, last_run, status, consent_at, requested_by '
            'FROM schedules WHERE tenant_id=? ORDER BY enabled DESC, id', (tid,)).fetchall()
        con.commit()
        now = schedule_now()
        out = []
        for sid, title, at_time, days, last_run, status, consent_at, requested_by in rows:
            since = None
            if last_run:
                try:
                    since = (now - datetime.strptime(last_run[:19], '%Y-%m-%d %H:%M:%S')
                             .replace(tzinfo=MSK)).days
                except ValueError:
                    since = None
            if consent_at is None:
                action = 'подтвердить или убрать'
            elif since is not None and since >= 14:
                action = 'предложить изменить или отключить (14 дней без запусков)'
            elif status == 'unknown':
                action = 'разобрать неопределённый результат'
            else:
                action = 'продолжить'
            out.append({'id': sid, 'title': title, 'at_time': at_time, 'days': days,
                        'last_run': last_run, 'status': status, 'days_since': since,
                        'requested_by': requested_by, 'suggestion': action})
        return self._json(200, {'automations': out,
                                'note': 'ревизия ничего не отключает сама — только предлагает'})

    def claim_schedule(self, tid: int, sid: int):
        """Взять задание в работу. Второй исполнитель получит отказ, а не копию."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        con = init_db()
        now = schedule_now()
        _clear_stale(con, now)
        row = con.execute(
            'SELECT id, title, prompt, at_time, days, last_run, status, claimed_at, run_date '
            'FROM schedules WHERE id=? AND tenant_id=? AND enabled=1', (sid, tid)).fetchone()
        if not row:
            con.commit()
            return self._json(404, {'error': 'задачи нет или она выключена'})
        info = schedule_state(row, now)
        if not info:
            con.commit()
            return self._json(409, {'ok': False, 'error': 'not_today', 'id': sid})
        if info.get('error'):
            con.commit()
            return self._json(400, {'ok': False, 'error': 'bad_at_time', 'id': sid})
        if info['done_today']:
            con.commit()
            return self._json(409, {'ok': False, 'error': 'already_done', 'id': sid,
                                    'last_run': row[5]})
        if info['running']:
            con.commit()
            return self._json(409, {'ok': False, 'error': 'already_running', 'id': sid})
        if info.get('blocked'):
            con.commit()
            return self._json(409, {'ok': False, 'error': 'unknown', 'id': sid,
                                    'detail': 'прошлый запуск не подтверждён, нужна сверка'})
        if not info['due']:
            con.commit()
            return self._json(409, {'ok': False, 'id': sid,
                                    'error': 'expired' if info['missed'] else 'too_early',
                                    'at_time': info['at_time']})
        day = now.strftime('%Y-%m-%d')
        cur = con.execute(
            'UPDATE schedules SET status=?, claimed_at=?, run_date=? WHERE id=? '
            'AND (last_run IS NULL OR last_run NOT LIKE ?) AND COALESCE(status, "idle") != "running"',
            ('running', now.isoformat(timespec='seconds'), day, sid, day + '%'))
        con.commit()
        if cur.rowcount != 1:
            return self._json(409, {'ok': False, 'error': 'already_running', 'id': sid})
        con.close()
        return self._json(200, {'ok': True, 'id': tid, 'schedule_id': sid, 'title': row[1],
                                'prompt': row[2], 'run_date': day})

    def finish_schedule(self, tid: int, sid: int):
        """Подтверждение результата: только оно обновляет last_run."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        status = data.get('status') or ('done' if data.get('ok') else 'failed')
        if status not in ('done', 'failed', 'unknown'):
            return self._json(400, {'error': 'status: done|failed|unknown'})
        note = str(data.get('note') or '')[:400]
        con = init_db()
        now = schedule_now()
        row = con.execute('SELECT status, run_date, title FROM schedules WHERE id=? AND tenant_id=?',
                          (sid, tid)).fetchone()
        if not row:
            con.close()
            return self._json(404, {'error': 'задачи нет'})
        if (row[0] or 'idle') != 'running':
            con.close()
            return self._json(409, {'error': 'not_claimed', 'status': row[0]})
        con.execute('UPDATE schedules SET status=?, last_run=?, last_note=?, claimed_at=NULL '
                    'WHERE id=? AND tenant_id=?',
                    (status, now.isoformat(timespec='seconds') if status != 'unknown' else None,
                     note, sid, tid))
        event(con, tid, 'расписание: ' + (row[2] or str(sid)),
              status + ((': ' + note) if note else ''),
              severity='info' if status == 'done' else ('warn' if status == 'unknown' else 'error'))
        con.commit()
        con.close()
        return self._json(200, {'ok': status == 'done', 'schedule_id': sid, 'status': status})

    def toggle_schedule(self, tid: int, sid: int):
        data = self._body()
        con = init_db()
        row = con.execute('SELECT enabled FROM schedules WHERE id=? AND tenant_id=?', (sid, tid)).fetchone()
        if not row:
            return self._json(404, {'error': 'задачи нет'})
        en = int(bool(data.get('enabled')))
        con.execute('UPDATE schedules SET enabled=? WHERE id=?', (en, sid))
        con.commit()
        return self._json(200, {'ok': True, 'enabled': bool(en)})

    def skills_list(self, tid: int):
        con = init_db()
        rows = con.execute('SELECT name, enabled FROM agent_skills WHERE tenant_id=? ORDER BY name',
                           (tid,)).fetchall()
        return self._json(200, {'skills': [{'name': r[0], 'enabled': bool(r[1])} for r in rows]})

    # ---------- P0-03: защищённая привязка бота и знакомство
    PROFILE_FIELDS = ('name', 'work', 'schedule', 'interests', 'tasks', 'tools',
                      'goals', 'problems', 'style', 'limits')
    BIND_TTL_HOURS = 48
    BIND_MAX_FAILS = 5

    def bind_secret(self, tid: int):
        """Одноразовый секрет для первой привязки: владелец получает его у администратора."""
        con = init_db()
        if not con.execute('SELECT 1 FROM tenants WHERE id=?', (tid,)).fetchone():
            return self._json(404, {'error': 'агента нет'})
        row = con.execute('SELECT used_at FROM bindings WHERE tenant_id=?', (tid,)).fetchone()
        if row and row[0]:
            return self._json(409, {'error': 'бот уже привязан; перепривязка — только вручную'})
        sec = secrets.token_urlsafe(12)
        con.execute('INSERT OR REPLACE INTO bindings(tenant_id, secret, created_at, used_at, tg_id, fails) '
                    'VALUES (?,?,?,NULL,NULL,0)', (tid, sec, now_msk()))
        con.commit()
        return self._json(200, {'secret': sec, 'ttl_hours': self.BIND_TTL_HOURS,
                                'note': 'отдать владельцу лично, в открытый чат не писать'})

    def bind_claim(self, tid: int):
        """Привязка бота: одноразовый секрет гасится сразу, чужие попытки считаются."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        tg_id = str(data.get('tg_id') or '').strip()
        sec = str(data.get('secret') or '').strip()
        if not tg_id.isdigit() or not sec:
            return self._json(400, {'error': 'нужны числовой tg_id и secret'})
        con = init_db()
        row = con.execute('SELECT secret, created_at, used_at, fails FROM bindings WHERE tenant_id=?',
                          (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'секрета нет — попросите администратора'})
        secret, created, used, fails = row
        if used:
            return self._json(409, {'error': 'бот уже привязан'})
        try:
            age = (datetime.strptime(now_msk(), '%Y-%m-%d %H:%M:%S')
                   - datetime.strptime(created[:19], '%Y-%m-%d %H:%M:%S')).total_seconds() / 3600
        except (TypeError, ValueError):
            age = 0
        if age > self.BIND_TTL_HOURS:
            return self._json(410, {'error': 'секрет истёк, выпустите новый'})
        if sec != secret:
            fails = (fails or 0) + 1
            if fails >= self.BIND_MAX_FAILS:
                con.execute('UPDATE bindings SET fails=?, secret=NULL WHERE tenant_id=?', (fails, tid))
                con.commit()
                return self._json(429, {'error': 'слишком много попыток, секрет снят'})
            con.execute('UPDATE bindings SET fails=? WHERE tenant_id=?', (fails, tid))
            con.commit()
            return self._json(403, {'error': 'секрет не подходит', 'fails': fails})
        con.execute("UPDATE bindings SET used_at=?, tg_id=?, secret=NULL WHERE tenant_id=?",
                    (now_msk(), tg_id, tid))
        con.execute("UPDATE tenants SET owner_tg=?, updated_at=? WHERE id=?", (tg_id, now_msk(), tid))
        con.commit()
        event(con, tid, 'бот привязан', f'telegram id {tg_id[:4]}…')
        return self._json(200, {'ok': True, 'bound': True})

    def onboarding_get(self, tid: int):
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        con = init_db()
        row = con.execute('SELECT step, profile, skipped, updated_at, confirmed_at FROM onboarding '
                          'WHERE tenant_id=?', (tid,)).fetchone()
        con.commit()
        prof = json.loads(row[1]) if row and row[1] else {}
        skipped = json.loads(row[2]) if row and row[2] else []
        return self._json(200, {
            'step': row[0] if row else 0,
            'profile': prof,
            'skipped': skipped,
            'confirmed': bool(row and row[4]) if row else False,
            'missing': [f for f in self.PROFILE_FIELDS if f not in prof and f not in skipped],
            'updated_at': row[3] if row else None,
        })

    def onboarding_update(self, tid: int):
        """Знакомство можно прервать и продолжить: старое не стирается, вопросы не повторяются."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        data = self._body()
        new = {k: str(v).strip()[:400] for k, v in (data.get('profile') or {}).items()
               if k in self.PROFILE_FIELDS and str(v).strip()}
        skip = [s_ for s_ in (data.get('skip') or []) if s_ in self.PROFILE_FIELDS]
        con = init_db()
        row = con.execute('SELECT step, profile, skipped, confirmed_at FROM onboarding WHERE tenant_id=?',
                          (tid,)).fetchone()
        prof = json.loads(row[1]) if row and row[1] else {}
        skipped = set(json.loads(row[2])) if row and row[2] else set()
        prof.update(new)
        skipped.update(skip)
        step = int(data.get('step', row[0] if row else 0) or 0)
        confirmed = row[3] if row else None
        if data.get('confirm'):
            if len(prof) + len(skipped) < 2:
                return self._json(400, {'error': 'профиль пуст — подтверждать нечего'})
            confirmed = now_msk()
            con.execute('UPDATE tenants SET profile_confirmed_at=? WHERE id=?', (confirmed, tid))
        con.execute('INSERT INTO onboarding(tenant_id, step, profile, skipped, updated_at, confirmed_at) '
                    'VALUES (?,?,?,?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET step=excluded.step, '
                    'profile=excluded.profile, skipped=excluded.skipped, updated_at=excluded.updated_at, '
                    'confirmed_at=COALESCE(excluded.confirmed_at, onboarding.confirmed_at)',
                    (tid, step, json.dumps(prof, ensure_ascii=False), json.dumps(sorted(skipped)),
                     now_msk(), confirmed))
        con.commit()
        return self._json(200, {'ok': True, 'step': step, 'filled': len(prof),
                                'skipped': sorted(skipped),
                                'confirmed': bool(confirmed),
                                'next': [f for f in self.PROFILE_FIELDS
                                         if f not in prof and f not in skipped][:3]})

    CHANNELS = (
        ('telegram', 'TELEGRAM_BOT_TOKEN', 'бот в Telegram: привязка по одноразовому секрету'),
        ('gmail', 'GMAIL_OAUTH_TOKEN', 'Gmail: только чтение и отправка, доступ отзывается'),
        ('yandex', 'YANDEX_APP_PASSWORD', 'Яндекс Почта: пароль приложения, IMAP по необходимости'),
    )

    def channels_status(self, tid: int):
        """Что подключено у агента и как подключить: в чат секреты не просят."""
        con = init_db()
        row = con.execute('SELECT profile_path, owner_tg FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        vals = {}
        if row[0] and Path(row[0]).exists():
            for line in Path(row[0]).read_text(encoding='utf-8', errors='replace').splitlines():
                if '=' in line:
                    k, v = line.split('=', 1)
                    vals[k.strip()] = v.strip()
        out = []
        for name, key, how in self.CHANNELS:
            out.append({'channel': name, 'connected': bool(vals.get(key)),
                        'owner_bound': bool(row[1]) if name == 'telegram' else None,
                        'how': how})
        con.commit()
        return self._json(200, {'channels': out,
                                'note': 'секреты в чат не просим: значения кладутся в файл агента'})

    def channel_disconnect(self, tid: int, name: str):
        """Отзыв доступа: значение убирается из файла агента, канал гаснет."""
        if name not in [c[0] for c in self.CHANNELS]:
            return self._json(404, {'error': 'такого канала нет'})
        key = dict((c[0], c[1]) for c in self.CHANNELS)[name]
        con = init_db()
        row = con.execute('SELECT profile_path FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        envp = Path(row[0]) if row[0] else None
        removed = False
        if envp and envp.exists():
            lines = envp.read_text(encoding='utf-8', errors='replace').splitlines()
            keep = [l for l in lines if not l.startswith(f'{key}=')]
            if len(keep) != len(lines):
                removed = True
                envp.write_text('\n'.join(keep) + '\n', encoding='utf-8')
        event(con, tid, f'канал {name} отключён', 'значение удалено' if removed else 'не было подключено')
        return self._json(200, {'ok': True, 'channel': name, 'removed': removed})

    def skills_catalog(self):
        """P0-05: каталог готовых навыков — что можно включить агенту без разработки.

        Читается с диска: имя, описание и категория берутся из frontmatter SKILL.md.
        Каталог один и тот же для всех агентов, включение — отдельно у каждого.
        """
        root = Path(os.environ.get('SIDECAR_SKILLS_DIR') or '/srv/agentnya/children/skills')
        items = []
        if root.is_dir():
            for f in sorted(root.rglob('SKILL.md')):
                name = desc = ''
                try:
                    for line in f.read_text(encoding='utf-8', errors='replace').splitlines()[:12]:
                        if line.startswith('name:'):
                            name = line.split(':', 1)[1].strip().strip('"\'')
                        elif line.startswith('description:'):
                            desc = line.split(':', 1)[1].strip().strip('"\'')
                except OSError:
                    continue
                name = name or f.parent.name
                cat = f.parent.parent.name if f.parent.parent != root else 'без категории'
                items.append({'name': name, 'category': cat, 'description': desc[:160],
                              'free': True})
        return self._json(200, {'root': str(root), 'count': len(items),
                                'note': 'каталог читается с диска; включение — по агенту',
                                'skills': items})

    def skills_report(self, tid: int):
        """Агент сообщает, какие навыки у него есть; выключенные в панели остаются выключенными."""
        data = self._body()
        names = [str(n).strip()[:60] for n in (data.get('names') or []) if str(n).strip()]
        con = init_db()
        for nm in names:
            con.execute('INSERT OR IGNORE INTO agent_skills(tenant_id, name, enabled, updated_at) '
                        'VALUES (?,?,1,?)', (tid, nm, now_msk()))
        con.commit()
        return self._json(200, {'ok': True, 'added': len(names)})

    def skill_toggle(self, tid: int, name: str):
        data = self._body()
        con = init_db()
        row = con.execute('SELECT enabled FROM agent_skills WHERE tenant_id=? AND name=?', (tid, name)).fetchone()
        if not row:
            return self._json(404, {'error': 'навыка нет'})
        en = int(bool(data.get('enabled')))
        con.execute('UPDATE agent_skills SET enabled=?, updated_at=? WHERE tenant_id=? AND name=?',
                    (en, now_msk(), tid, name))
        event(con, tid, ('включить навык ' if en else 'выключить навык ') + name, '')
        return self._json(200, {'ok': True, 'enabled': bool(en)})

    def persona_get(self, tid: int):
        con = init_db()
        row = con.execute('SELECT persona FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        return self._json(200, {'persona': row[0] or ''})

    def persona_set(self, tid: int):
        data = self._body()
        text = (data.get('persona') or '').strip()[:4000]
        con = init_db()
        if not con.execute('SELECT 1 FROM tenants WHERE id=?', (tid,)).fetchone():
            return self._json(404, {'error': 'агента нет'})
        con.execute('UPDATE tenants SET persona=?, updated_at=? WHERE id=?', (text, now_msk(), tid))
        event(con, tid, 'изменить персону', f'{len(text)} знаков')
        return self._json(200, {'ok': True, 'persona': text})

    def stop_today(self, tid: int):
        con = init_db()
        row = con.execute('SELECT slug FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        slug = row[0]
        tomorrow = (datetime.now(MSK) + timedelta(days=1)).strftime('%Y-%m-%d 00:00:00')
        con.execute("UPDATE tenants SET paused=1, paused_reason='стоп на сегодня', stop_until=?, "
                    "updated_at=?, status='остановлен до утра' WHERE id=?",
                    (tomorrow, now_msk(), tid))
        ok, note = container_stop(slug)
        st = container_state(slug, fresh=True)
        event(con, tid, 'стоп на сегодня', 'до ' + tomorrow[:10] + ' 00:00 МСК · ' + note,
              severity='warn' if ok else 'error')
        return self._json(200 if ok else 502, {
            'ok': ok, 'paused': True, 'stop_until': tomorrow, 'container': st, 'note': note,
            'error': None if ok else 'флаг поставлен, но контейнер работает: ' + note})

    def agent_config(self, tid: int):
        """Что агент забирает при старте: персона, навыки, задачи, лимит и остаток на день."""
        if not self._tid_ok(tid):
            return self._json(403, {'error': 'токен агента открывает только свой профиль'})
        con = init_db()
        row = con.execute('SELECT display_name, model, quota_usd_day, paused, paused_reason, persona '
                          'FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        spent = con.execute('SELECT COALESCE(SUM(cost_usd),0) FROM usage_daily WHERE tenant_id=? AND date=?',
                            (tid, today_msk())).fetchone()[0]
        now = schedule_now()
        _clear_stale(con, now)   # зависший захват становится unknown ещё до выдачи списка
        due = []
        for srow in con.execute(
                'SELECT id, title, prompt, at_time, days, last_run, status, claimed_at, run_date '
                'FROM schedules WHERE tenant_id=? AND enabled=1', (tid,)):
            info = schedule_state(srow, now)
            if info:
                due.append(info)
        con.commit()
        skills = {r[0]: bool(r[1]) for r in con.execute(
            'SELECT name, enabled FROM agent_skills WHERE tenant_id=?', (tid,))}
        st = budget_state(con, tid)
        return self._json(200, {
            'name': row[0], 'model': row[1], 'limit_usd_day': st['limit_usd'],
            'paused': bool(row[3]), 'paused_reason': row[4], 'persona': row[5] or '',
            'spent_today_usd': st['spent_usd'], 'reserved_usd': st['reserved_usd'],
            'left_today_usd': st['left_usd'], 'budget_blocked': st['blocked'],
            'budget_date': st['date'],
            'skills': skills, 'schedules': due,
            'server_time': now.isoformat(timespec='seconds')})

    def probe_agent(self, tid: int):
        con = init_db()
        row = con.execute('SELECT slug, key_ref FROM tenants WHERE id=?', (tid,)).fetchone()
        if not row:
            return self._json(404, {'error': 'агента нет'})
        vals = {}
        env_file = Path(row[1] or '')
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                if '=' in line:
                    k, v = line.split('=', 1)
                    vals[k.strip()] = v.strip()
        ok_k, msg_k = probe_deepseek(vals.get('DEEPSEEK_API_KEY', ''))
        ok_b, msg_b, uname = probe_telegram(vals.get('TELEGRAM_BOT_TOKEN', ''))
        probe = f'DeepSeek: {msg_k} · Telegram: {msg_b}'
        con.execute('UPDATE tenants SET probe=?, updated_at=?, status=?, bot_username=? WHERE id=?',
                    (probe, now_msk(), 'готов к развёртыванию' if (ok_k and ok_b) else 'проверить доступы',
                     uname, tid))
        event(con, tid, 'проверить доступы', probe[:120])
        return self._json(200, {'probe': probe, 'ok': ok_k and ok_b})


def main() -> None:
    init_db()
    threading.Thread(target=exports_watch, daemon=True).start()
    if os.environ.get('SIDECAR_RELEASE_WORKER', '1') != '0':
        threading.Thread(target=release_loop, args=(threading.Event(),), daemon=True).start()
    # P0-13: адресов может быть несколько через запятую — локальный для приёмки и
    # адрес docker-шлюза для агентов; каждый слушает свой поток.
    hosts = [h.strip() for h in HOST.split(',') if h.strip()]
    servers = []
    for host in hosts:
        srv = ThreadingHTTPServer((host, PORT), Handler)
        servers.append(srv)
        print(f'olimp-panel sidecar на {host}:{PORT}', flush=True)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == '__main__':
    main()

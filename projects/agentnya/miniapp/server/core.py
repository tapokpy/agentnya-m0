"""Ядро Mini App M1: реестр тенантов, сессии Telegram, хранилище, бюджет, исполнитель.

Контракт: projects/agentnya/miniapp/contract/openapi.json (v0.1).
Никаких внешних зависимостей — только stdlib.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl

# --- коды ошибок контракта -------------------------------------------------

ERR_STATUS = {
    "AUTH_INVALID": 401,
    "AUTH_EXPIRED": 401,
    "AUTH_REPLAY": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "VERSION_CONFLICT": 409,
    "IDEMPOTENCY_CONFLICT": 409,
    "PLAN_EXPIRED": 410,
    "INVALID_INPUT": 422,
    "BUDGET_EXHAUSTED": 429,
    "BUDGET_UNAVAILABLE": 503,
    "RATE_LIMITED": 429,
    "SERVICE_UNAVAILABLE": 503,
    "ACTION_NOT_AVAILABLE": 403,
    "INTERNAL_ERROR": 500,
}
RETRYABLE = {
    "BUDGET_EXHAUSTED",
    "BUDGET_UNAVAILABLE",
    "RATE_LIMITED",
    "SERVICE_UNAVAILABLE",
    "INTERNAL_ERROR",
}


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status or ERR_STATUS.get(code, 400)


class AuthError(ApiError):
    pass


class BudgetExhausted(ApiError):
    def __init__(self):
        super().__init__("BUDGET_EXHAUSTED", "Бюджет демонстрации исчерпан")


class BudgetUnavailable(ApiError):
    def __init__(self):
        super().__init__("BUDGET_UNAVAILABLE", "Учёт бюджета недоступен")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- реестр ----------------------------------------------------------------

@dataclass
class Tenant:
    id: str
    agent_name: str
    budget_tokens: int
    actions: tuple[str, ...] = ("style_test",)


@dataclass
class User:
    telegram_id: str
    tenant: str
    chat_id: int
    agent_name: str


@dataclass
class Registry:
    """Реестр читается только с сервера: клиент не выбирает тенанта.

    Формат (server/registry.example.json):
      tenants: {id: {agent_name, budget_tokens, actions[]}}
      bots:    {bot_hint: {token_env, tenant}}
      users:   {telegram_id: {tenant, chat_id, agent_name?}}
    """

    tenants: dict[str, Tenant] = field(default_factory=dict)
    bots: dict[str, dict[str, str]] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | None = None) -> "Registry":
        path = path or os.environ.get("AGENTNYA_REGISTRY") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "registry.example.json"
        )
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        reg = cls()
        for tid, t in raw.get("tenants", {}).items():
            reg.tenants[tid] = Tenant(
                id=tid,
                agent_name=t["agent_name"],
                budget_tokens=int(t.get("budget_tokens", 0)),
                actions=tuple(t.get("actions", ["style_test"])),
            )
        reg.bots = {k: dict(v) for k, v in raw.get("bots", {}).items()}
        for uid, u in raw.get("users", {}).items():
            tenant = reg.tenants.get(u["tenant"])
            reg.users[str(uid)] = User(
                telegram_id=str(uid),
                tenant=u["tenant"],
                chat_id=int(u["chat_id"]),
                agent_name=u.get("agent_name") or (tenant.agent_name if tenant else "Агентня"),
            )
        return reg

    def bot_token(self, bot_hint: str) -> str | None:
        bot = self.bots.get(bot_hint)
        if not bot:
            return None
        env = bot.get("token_env")
        return os.environ.get(env, "") if env else bot.get("token")

    def user(self, telegram_id: str) -> User | None:
        return self.users.get(str(telegram_id))


# --- проверка initData -----------------------------------------------------

def verify_init_data(init_data: Any, bot_token: str, now: float | None = None,
                     max_age: int = 300) -> dict[str, Any]:
    """HMAC-SHA256 по data_check_string, как у Telegram WebApp. Старых данных не принимаем."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > 8192:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")

    given = dict(pairs).get("hash", "")
    if len(given) != 64:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs) if k != "hash")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, given.lower()):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")

    fields = dict(pairs)
    try:
        auth_date = int(fields.get("auth_date", "0"))
    except (TypeError, ValueError):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    now = now if now is not None else time.time()
    if auth_date <= 0:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    if abs(now - auth_date) > max_age:
        raise AuthError("AUTH_EXPIRED", "Данные Telegram устарели, откройте приложение заново")

    try:
        user = json.loads(fields.get("user") or "null")
    except ValueError:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    return {"telegram_id": str(user["id"]), "auth_date": auth_date, "init_data": init_data}


# --- хранилище -------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  telegram_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, chat_id INTEGER NOT NULL,
  agent_name TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, tenant TEXT NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS nonces(hash TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS preferences(
  telegram_id TEXT PRIMARY KEY, style TEXT NOT NULL, detail TEXT NOT NULL, custom_style TEXT NOT NULL,
  version INTEGER NOT NULL, applied_version INTEGER, application_status TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS plans(
  plan_id TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, tenant TEXT NOT NULL, preferences_version INTEGER NOT NULL,
  action_id TEXT NOT NULL, prompt TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  consumed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS operations(
  operation_id TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, tenant TEXT NOT NULL, plan_id TEXT NOT NULL UNIQUE,
  turn_id TEXT NOT NULL, idem_key TEXT NOT NULL, payload_hash TEXT NOT NULL,
  execution_status TEXT NOT NULL, delivery_status TEXT NOT NULL, budget_status TEXT NOT NULL,
  error_code TEXT, reply_text TEXT, tokens INTEGER, updated_at REAL NOT NULL,
  UNIQUE(telegram_id, idem_key));
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, operation_id TEXT NOT NULL,
  kind TEXT NOT NULL, amount INTEGER NOT NULL, created_at REAL NOT NULL);
"""

DEFAULT_PREFS = {"style": "friendly", "detail": "auto", "custom_style": ""}


class Store:
    """Один SQLite-файл, WAL, одна блокировка на запись.

    Блокировка держит инварианты «ровно один победитель» для версий преференций,
    идемпотентности и бюджета — без гонок между потоками внутри процесса.
    """

    def __init__(self, path: str):
        # Одно соединение на поток: sqlite3 не переносит конкурентные вызовы из разных потоков.
        self._local = threading.local()
        if path == ":memory:":
            path = os.path.join(tempfile.mkdtemp(prefix="agentnya-db-"), "app.sqlite3")
        self.path = path
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        with self.lock:
            conn = getattr(self._local, "conn", None)
            if conn is not None:
                conn.close()
                self._local.conn = None

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    # пользователи и сессии
    def upsert_user(self, user: User) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO users(telegram_id,tenant,chat_id,agent_name,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(telegram_id) DO UPDATE SET tenant=excluded.tenant, chat_id=excluded.chat_id, "
                "agent_name=excluded.agent_name, updated_at=excluded.updated_at",
                (user.telegram_id, user.tenant, user.chat_id, user.agent_name, time.time()),
            )

    def user(self, telegram_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM users WHERE telegram_id=?", (str(telegram_id),))

    def create_session(self, telegram_id: str, tenant: str, ttl: int = 1800) -> str:
        token = uuid.uuid4().hex + uuid.uuid4().hex
        now = time.time()
        with self.lock:
            self.conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
            self.conn.execute(
                "INSERT INTO sessions(token_hash,telegram_id,tenant,created_at,expires_at) VALUES(?,?,?,?,?)",
                (hashlib.sha256(token.encode()).hexdigest(), str(telegram_id), tenant, now, now + ttl),
            )
        return token

    def session(self, token: str) -> sqlite3.Row | None:
        if not token:
            return None
        row = self._one(
            "SELECT * FROM sessions WHERE token_hash=? AND expires_at>?",
            (hashlib.sha256(token.encode()).hexdigest(), time.time()),
        )
        return row

    def seen_nonce(self, init_data: str) -> bool:
        h = hashlib.sha256(init_data.encode()).hexdigest()
        with self.lock:
            try:
                self.conn.execute(
                    "INSERT INTO nonces(hash,telegram_id,created_at) VALUES(?,?,?)",
                    (h, "-", time.time()),
                )
            except sqlite3.IntegrityError:
                return True
        return False

    # преференции
    def prefs(self, telegram_id: str) -> sqlite3.Row:
        tid = str(telegram_id)
        row = self._one("SELECT * FROM preferences WHERE telegram_id=?", (tid,))
        if row:
            return row
        with self.lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO preferences(telegram_id,style,detail,custom_style,version,"
                "applied_version,application_status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (tid, DEFAULT_PREFS["style"], DEFAULT_PREFS["detail"], DEFAULT_PREFS["custom_style"],
                 1, 1, "applied", time.time()),
            )
        row = self._one("SELECT * FROM preferences WHERE telegram_id=?", (tid,))
        assert row is not None
        return row

    def patch_prefs(self, telegram_id: str, expected: int, changes: dict[str, Any]) -> sqlite3.Row:
        tid = str(telegram_id)
        with self.lock:
            row = self.prefs(tid)
            if int(row["version"]) != int(expected):
                raise ApiError("VERSION_CONFLICT", "Настройки уже изменены, обновите страницу")
            style = changes.get("style", row["style"])
            detail = changes.get("detail", row["detail"])
            custom = changes.get("custom_style", row["custom_style"])
            if changes.get("reset_style"):
                style, custom = DEFAULT_PREFS["style"], ""
            cur = self.conn.execute(
                "UPDATE preferences SET style=?, detail=?, custom_style=?, version=version+1, "
                "applied_version=version+1, application_status='applied', updated_at=? "
                "WHERE telegram_id=? AND version=?",
                (style, detail, custom, time.time(), tid, int(expected)),
            )
            if cur.rowcount != 1:
                raise ApiError("VERSION_CONFLICT", "Настройки уже изменены, обновите страницу")
        row = self._one("SELECT * FROM preferences WHERE telegram_id=?", (tid,))
        assert row is not None
        return row

    # планы
    def create_plan(self, telegram_id: str, tenant: str, version: int, action_id: str,
                    prompt: str, ttl: int = 300) -> dict[str, Any]:
        plan_id = "plan_" + uuid.uuid4().hex
        now = time.time()
        with self.lock:
            self.conn.execute(
                "INSERT INTO plans(plan_id,telegram_id,tenant,preferences_version,action_id,prompt,"
                "created_at,expires_at,consumed) VALUES(?,?,?,?,?,?,?,?,0)",
                (plan_id, str(telegram_id), tenant, int(version), action_id, prompt, now, now + ttl),
            )
        return {"plan_id": plan_id, "expires_at": now + ttl, "preferences_version": int(version)}

    def plan(self, plan_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM plans WHERE plan_id=?", (plan_id,))

    def consume_plan(self, plan_id: str) -> None:
        with self.lock:
            self.conn.execute("UPDATE plans SET consumed=1 WHERE plan_id=?", (plan_id,))

    # операции
    def operation_by_idem(self, telegram_id: str, idem_key: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM operations WHERE telegram_id=? AND idem_key=?", (str(telegram_id), idem_key)
        )

    def operation_by_plan(self, telegram_id: str, plan_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM operations WHERE telegram_id=? AND plan_id=?", (str(telegram_id), plan_id)
        )

    def operation(self, operation_id: str, telegram_id: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM operations WHERE operation_id=? AND telegram_id=?",
            (operation_id, str(telegram_id)),
        )

    def create_operation(self, telegram_id: str, tenant: str, plan_id: str, idem_key: str,
                         payload_hash: str) -> tuple[sqlite3.Row, bool]:
        """Возвращает (операция, создана_ли). Конфликт ключа — ApiError."""
        tid = str(telegram_id)
        op_id = "op_" + uuid.uuid4().hex
        with self.lock:
            existing = self.operation_by_idem(tid, idem_key)
            if existing:
                if existing["payload_hash"] != payload_hash:
                    raise ApiError("IDEMPOTENCY_CONFLICT",
                                   "Ключ идемпотентности уже использован для другого запроса")
                return existing, False
            by_plan = self.operation_by_plan(tid, plan_id)
            if by_plan:
                return by_plan, False
            try:
                self.conn.execute(
                    "INSERT INTO operations(operation_id,telegram_id,tenant,plan_id,turn_id,idem_key,"
                    "payload_hash,execution_status,delivery_status,budget_status,error_code,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (op_id, tid, tenant, plan_id, "turn_" + uuid.uuid4().hex, idem_key, payload_hash,
                     "accepted", "not_started", "not_reserved", None, time.time()),
                )
            except sqlite3.IntegrityError:
                existing = self.operation_by_idem(tid, idem_key) or self.operation_by_plan(tid, plan_id)
                if existing:
                    return existing, False
                raise ApiError("IDEMPOTENCY_CONFLICT", "Повтор запроса с другими данными")
        row = self._one("SELECT * FROM operations WHERE operation_id=?", (op_id,))
        assert row is not None
        return row, True

    def update_operation(self, operation_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.conn.execute(
                f"UPDATE operations SET {cols} WHERE operation_id=?",
                (*fields.values(), operation_id),
            )

    # бюджет
    def budget_used(self, tenant: str) -> int:
        row = self._one("SELECT COALESCE(SUM(amount),0) AS s FROM ledger WHERE tenant=?", (tenant,))
        assert row is not None
        return int(row["s"])

    def budget_reserve(self, tenant: str, limit: int, operation_id: str, amount: int) -> None:
        with self.lock:
            used = self.budget_used(tenant)
            if used + amount > limit:
                raise BudgetExhausted()
            self._ledger(tenant, operation_id, "reserve", amount)
            self.conn.execute(
                "UPDATE operations SET budget_status='reserved', updated_at=? WHERE operation_id=?",
                (time.time(), operation_id),
            )

    def budget_settle(self, tenant: str, operation_id: str, reserved: int, actual: int) -> None:
        with self.lock:
            self._ledger(tenant, operation_id, "settle", actual - reserved)
            self.conn.execute(
                "UPDATE operations SET budget_status='settled', updated_at=? WHERE operation_id=?",
                (time.time(), operation_id),
            )

    def budget_release(self, tenant: str, operation_id: str, reserved: int) -> None:
        with self.lock:
            self._ledger(tenant, operation_id, "release", -reserved)
            self.conn.execute(
                "UPDATE operations SET budget_status='released', updated_at=? WHERE operation_id=?",
                (time.time(), operation_id),
            )

    def _ledger(self, tenant: str, operation_id: str, kind: str, amount: int) -> None:
        self.conn.execute(
            "INSERT INTO ledger(tenant,operation_id,kind,amount,created_at) VALUES(?,?,?,?,?)",
            (tenant, operation_id, kind, amount, time.time()),
        )

    def ledger_count(self, tenant: str | None = None) -> int:
        if tenant:
            row = self._one("SELECT COUNT(*) AS c FROM ledger WHERE tenant=?", (tenant,))
        else:
            row = self._one("SELECT COUNT(*) AS c FROM ledger")
        assert row is not None
        return int(row["c"])

    def count(self, table: str) -> int:
        row = self._one(f"SELECT COUNT(*) AS c FROM {table}")
        assert row is not None
        return int(row["c"])


# --- исполнитель и доставка ------------------------------------------------

class ExecutorTimeout(Exception):
    pass


class ExecutorFailure(Exception):
    pass


class StubExecutor:
    """Детерминированный локальный исполнитель: сеть не нужна, годится для испытаний."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.lock = threading.Lock()

    def run(self, prompt: str, style: str) -> tuple[str, int]:
        with self.lock:
            self.calls.append(prompt)
        text = (
            f"Стиль: {style}. Это тестовый ответ демонстрации — агент не вызывался.\n"
            f"Ваш запрос: {prompt[:120]}"
        )
        return text, max(80, len(prompt.split()) * 3)


class StubDelivery:
    """Заглушка доставки. `mode` управляет поведением в испытаниях."""

    def __init__(self, mode: str = "sent") -> None:
        self.mode = mode
        self.calls: list[tuple[int, str]] = []
        self.lock = threading.Lock()

    def send(self, chat_id: int, text: str) -> str:
        with self.lock:
            self.calls.append((int(chat_id), text))
        if self.mode == "timeout":
            raise ExecutorTimeout("delivery timeout")
        if self.mode == "failed":
            return "failed"
        return "sent"


# --- сборка промпта из содержания сайта ------------------------------------

STYLE_LABEL_RU = {
    "friendly": "дружелюбном",
    "business": "деловом",
    "mentor": "наставническом",
    "expert": "экспертном",
    "listener": "внимательном (сначала уточняющие вопросы)",
}
DETAIL_LABEL_RU = {
    "auto": "подбери детализацию по длине запроса",
    "brief": "отвечай кратко, 3–5 строк",
    "detailed": "отвечай подробно, с шагами",
}
SAMPLE_REQUEST = "Помоги разобраться, какие навыки Агентни подойдут для разбора почты за сегодня."


def build_prompt(style: str, detail: str, custom_style: str = "") -> str:
    parts = [
        f"Ответь в {STYLE_LABEL_RU.get(style, style)} стиле; {DETAIL_LABEL_RU.get(detail, detail)}.",
        f"Запрос: {SAMPLE_REQUEST}",
        "Не выдумывай навыки, которых нет в каталоге Агентни.",
    ]
    if custom_style.strip():
        parts.append(f"Пожелания к стилю: {custom_style.strip()[:200]}")
    return "\n".join(parts)


@dataclass
class Settings:
    plan_ttl: int = 300
    session_ttl: int = 1800
    init_data_max_age: int = 300
    reserve_tokens: int = 1200
    rate_limit_per_min: int = 120


class App:
    """Состояние приложения: реестр + хранилище + исполнитель + доставка."""

    def __init__(self, registry: Registry, store: Store, executor=None, delivery=None,
                 settings: Settings | None = None, clock=time.time):
        self.registry = registry
        self.store = store
        self.executor = executor or StubExecutor()
        self.delivery = delivery or StubDelivery()
        self.settings = settings or Settings()
        self.clock = clock
        self.rate: dict[str, list[float]] = {}
        self.rate_lock = threading.Lock()
        self.workers: list[threading.Thread] = []

    def tenant(self, tenant_id: str) -> Tenant:
        t = self.registry.tenants.get(tenant_id)
        if not t:
            raise ApiError("SERVICE_UNAVAILABLE", "Тенант не настроен")
        return t

    def check_rate(self, key: str) -> None:
        now = time.time()
        with self.rate_lock:
            hits = [t for t in self.rate.get(key, []) if now - t < 60]
            if len(hits) >= self.settings.rate_limit_per_min:
                raise ApiError("RATE_LIMITED", "Слишком много запросов, попробуйте через минуту")
            hits.append(now)
            self.rate[key] = hits

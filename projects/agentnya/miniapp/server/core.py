"""Ядро Mini App M1: реестр, вход по Telegram, хранилище, бюджет, исполнитель, доставка.

Контракт: projects/agentnya/miniapp/contract/openapi.json (v0.1). Только stdlib.
Демонстрационный режим явно помечает заглушки и никогда не выдаёт их за вызов
агента или отправку в Telegram.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import unquote_plus

# --- ошибки контракта -------------------------------------------------------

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
        super().__init__("BUDGET_EXHAUSTED", "Бюджет агента исчерпан")


class BudgetUnavailable(ApiError):
    def __init__(self, detail: str = "Учёт бюджета недоступен"):
        super().__init__("BUDGET_UNAVAILABLE", detail)


class ServiceUnavailable(ApiError):
    def __init__(self, detail: str = "Сервис временно недоступен"):
        super().__init__("SERVICE_UNAVAILABLE", detail)


class ExecutorError(Exception):
    """Сбой исполнителя. ``unknown`` — исход неизвестен, повтор вслепую запрещён."""

    def __init__(self, detail: str, unknown: bool = False):
        super().__init__(detail)
        self.unknown = unknown


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


STYLES = ("friendly", "business", "mentor", "expert", "listener")
DETAILS = ("auto", "brief", "detailed")
DEFAULT_PREFS = {"style": "friendly", "detail": "auto", "custom_style": ""}

# Тексты — из общего каталога сайта (sites/agentnya, блок 11 «Стили общения»).
# Источник — блок 11 «стили общения» сайта Агентни (sites/agentnya/build_skills.py):
# названия, описания и правила взяты оттуда дословно, без переписывания.
STYLE_TEXT = {
    "friendly": (
        "Дружелюбный",
        "Тёплое, естественное общение. Поддержка и понятные ответы без лишней официальности.",
        "отвечай дружелюбно, естественно и уважительно. Объясняй понятно, используй немного "
        "уместных эмодзи. Избегай лишних вступлений и повторов.",
    ),
    "business": (
        "Деловой",
        "Профессионально и по делу: результат, решение, следующий шаг. "
        "Подходит для работы и переговоров.",
        "отвечай профессионально, по делу, без лишних вступлений. Сначала результат, затем "
        "необходимые факты, решение и следующий шаг.",
    ),
    "mentor": (
        "Наставник",
        "Объясняет сложное простыми словами, помогает разобраться и освоить новое.",
        "объясняй как наставник, простыми словами и по шагам. Приводи понятные примеры, если "
        "они полезны. Учитывай мой уровень знаний, не говори свысока.",
    ),
    "expert": (
        "Эксперт",
        "Глубокий анализ, точные формулировки, аргументы и технические детали.",
        "отвечай как компетентный эксперт. Обосновывай выводы, используй точные термины и "
        "проверяемые факты, раскрывай существенные риски и ограничения. Глубину выбирай по задаче.",
    ),
    "listener": (
        "Собеседник",
        "Внимательно слушает, задаёт уместные вопросы и помогает сформулировать мысли, "
        "не навязывая советы.",
        "внимательно слушай, учитывай контекст, задавай уместные уточняющие вопросы и не "
        "навязывай советы, когда я их не прошу. На прямой вопрос отвечай по существу.",
    ),
}
DETAIL_TEXT = {
    "auto": "подбери по длине и сложности запроса",
    "brief": "кратко, без повторов и необязательных вступлений",
    "detailed": "подробно, с шагами и примерами там, где это полезно",
}
# Для списка требований — короткие ярлыки, чтобы не повторять формулировку промпта.
DETAIL_LABEL = {
    "auto": "по длине и сложности запроса",
    "brief": "кратко, по делу",
    "detailed": "подробно, с шагами и примерами",
}
SAMPLE_REQUEST = "Помоги разобраться, какие навыки Агентни подойдут для разбора почты за сегодня."


def build_prompt(snapshot: dict[str, Any]) -> str:
    style = snapshot.get("style", "friendly")
    detail = snapshot.get("detail", "auto")
    _, _, style_rule = STYLE_TEXT.get(style, STYLE_TEXT["friendly"])
    parts = [
        f"Стиль ответа: {style_rule}",
        f"Детализация: {DETAIL_TEXT.get(detail, DETAIL_TEXT['auto'])}.",
        f"Запрос: {SAMPLE_REQUEST}",
        "Не выдумывай навыки, которых нет в каталоге Агентни.",
    ]
    custom = str(snapshot.get("custom_style") or "").strip()
    if custom:
        parts.append(f"Пожелания к стилю: {custom[:1000]}")
    return "\n".join(parts)


def build_requirements(snapshot: dict[str, Any]) -> list[str]:
    return [
        f"Стиль: {STYLE_TEXT.get(snapshot.get('style', 'friendly'), STYLE_TEXT['friendly'])[0]}",
        f"Детализация: {DETAIL_LABEL.get(snapshot.get('detail', 'auto'), DETAIL_LABEL['auto'])}",
        "Только навыки из каталога Агентни, без выдуманных",
    ]


def build_consequences(snapshot: dict[str, Any], estimate: int, demo: bool) -> list[str]:
    tail = (
        ["Демо: агент не вызывается, сообщение не отправляется, расход условный"]
        if demo else
        ["Будет вызван агент и отправлено одно сообщение в Telegram"]
    )
    return [
        "После подтверждения начнётся платное исполнение",
        f"Резерв бюджета: {estimate} токенов, расчёт — по факту",
        *tail,
    ]


# --- реестр -----------------------------------------------------------------

def _req_str(raw: dict, key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"registry: {where}.{key} должен быть непустой строкой")
    return value.strip()


@dataclass(frozen=True)
class Bot:
    name: str
    tenant: str
    token_env: str

    def token(self) -> str:
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ServiceUnavailable(f"Токен бота {self.name} не настроен")
        return token


@dataclass(frozen=True)
class Tenant:
    id: str
    agent_name: str
    budget_tokens: int
    actions: tuple[str, ...]
    estimate_tokens: int


@dataclass(frozen=True)
class Registration:
    """Серверная регистрация: кто, через какого бота, к какому агенту, в какой чат."""

    telegram_id: str
    bot: str
    tenant: str
    agent: str
    chat_id: int
    status: str = "active"

    @property
    def is_private(self) -> bool:
        # Личный чат в Telegram: id чата совпадает с id пользователя.
        try:
            return self.chat_id == int(self.telegram_id)
        except (TypeError, ValueError):
            return False

    @property
    def active(self) -> bool:
        return self.status == "active" and self.is_private


@dataclass(frozen=True)
class Ctx:
    """Единый серверный контекст владельца: тенант, агент, человек, бот, чат."""

    tenant: str
    agent: str
    telegram_id: str
    bot: str
    chat_id: int

    @property
    def owner_key(self) -> tuple[str, str, str]:
        return (self.tenant, self.agent, self.telegram_id)


class Registry:
    """Файл реестра читает только сервер; клиент не выбирает тенанта.

      tenants: {id: {agent_name, budget_tokens, actions[], estimate_tokens?}}
      bots:    {bot_hint: {token_env, tenant}}
      users:   {bot_hint: {telegram_id: {tenant, agent?, chat_id, status?}}}
    """

    def __init__(self, raw: dict):
        self._lock = threading.RLock()
        self.tenants: dict[str, Tenant] = {}
        self.bots: dict[str, Bot] = {}
        self.users: dict[tuple[str, str], Registration] = {}
        self._load(raw)

    @classmethod
    def load(cls, path: str | None) -> "Registry":
        if not path:
            raise SystemExit("registry: путь к реестру обязателен (--registry)")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"registry: не читается {path}: {exc}")
        return cls(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> "Registry":
        return cls(raw)

    def _load(self, raw: dict) -> None:
        if not isinstance(raw, dict):
            raise SystemExit("registry: ожидается объект")
        for tid, t in (raw.get("tenants") or {}).items():
            if not isinstance(t, dict):
                raise SystemExit(f"registry: tenants.{tid} должен быть объектом")
            self.tenants[tid] = Tenant(
                id=tid,
                agent_name=_req_str(t, "agent_name", f"tenants.{tid}"),
                budget_tokens=int(t.get("budget_tokens", 0)),
                actions=tuple(t.get("actions") or ["style_test"]),
                estimate_tokens=int(t.get("estimate_tokens", 1200)),
            )
        for name, b in (raw.get("bots") or {}).items():
            if not isinstance(b, dict):
                raise SystemExit(f"registry: bots.{name} должен быть объектом")
            tenant = _req_str(b, "tenant", f"bots.{name}")
            if tenant not in self.tenants:
                raise SystemExit(f"registry: бот {name} ссылается на неизвестного тенанта")
            self.bots[name] = Bot(name=name, tenant=tenant,
                                  token_env=_req_str(b, "token_env", f"bots.{name}"))
        for bot_name, users in (raw.get("users") or {}).items():
            if bot_name not in self.bots:
                raise SystemExit(f"registry: users.{bot_name} — неизвестный бот")
            if not isinstance(users, dict):
                raise SystemExit(f"registry: users.{bot_name} должен быть объектом")
            for tg_id, u in users.items():
                if not isinstance(u, dict):
                    raise SystemExit(f"registry: users.{bot_name}.{tg_id} должен быть объектом")
                tenant = _req_str(u, "tenant", f"users.{bot_name}.{tg_id}")
                if tenant not in self.tenants:
                    raise SystemExit(f"registry: пользователь {tg_id} — неизвестный тенант")
                self.users[(bot_name, str(tg_id))] = Registration(
                    telegram_id=str(tg_id),
                    bot=bot_name,
                    tenant=tenant,
                    agent=str(u.get("agent") or self.tenants[tenant].agent_name),
                    chat_id=int(u.get("chat_id", tg_id)),
                    status=str(u.get("status", "active")),
                )

    def bot(self, name: str) -> Bot | None:
        with self._lock:
            return self.bots.get(name)

    def tenant(self, tid: str) -> Tenant | None:
        with self._lock:
            return self.tenants.get(tid)

    def registration(self, bot: str, telegram_id: str) -> Registration | None:
        with self._lock:
            return self.users.get((bot, str(telegram_id)))


# --- проверка initData ------------------------------------------------------

FUTURE_SKEW = 60  # секунд допустимого опережения часов клиента


def verify_init_data(init_data: Any, bot_token: str, now: float | None = None,
                     max_age: int = 300, max_len: int = 16384) -> dict[str, Any]:
    """HMAC-SHA256 по data_check_string + канонический отпечаток для защиты от повтора."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > max_len:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    pairs: list[tuple[str, str]] = []
    try:
        for chunk in init_data.split("&"):
            if not chunk:
                raise ValueError("пустая пара")
            key, _, value = chunk.partition("=")
            if not key:
                raise ValueError("пустой ключ")
            pairs.append((unquote_plus(key), unquote_plus(value)))
    except ValueError:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")

    given = dict(pairs).get("hash", "")
    if not isinstance(given, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", given):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    dcs = "\n".join(f"{k}={v}" for k, v in sorted((k, v) for k, v in pairs if k != "hash"))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, given.lower()):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")

    fields = dict(pairs)
    try:
        auth_date = int(fields.get("auth_date", "0"))
    except (TypeError, ValueError):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    now = time.time() if now is None else now
    if auth_date <= 0:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    if auth_date - now > FUTURE_SKEW:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    if now - auth_date > max_age:
        raise AuthError("AUTH_EXPIRED", "Данные Telegram устарели, откройте приложение заново")

    try:
        user = json.loads(fields.get("user") or "null")
    except ValueError:
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
    if not isinstance(user, dict) or isinstance(user.get("id"), bool) or not isinstance(user.get("id"), int):
        raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")

    # Отпечаток — по канонической подписи, а не по сырой строке: другая сериализация
    # тех же подписанных данных даёт тот же отпечаток и второй раз не проходит.
    fingerprint = hashlib.sha256(
        ("v1\n" + dcs + "\nhash=" + given.lower()).encode()
    ).hexdigest()
    return {
        "telegram_id": str(user["id"]),
        "auth_date": auth_date,
        "fingerprint": fingerprint,
    }


# --- хранилище --------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, bot TEXT NOT NULL, telegram_id TEXT NOT NULL,
  tenant TEXT NOT NULL, agent TEXT NOT NULL, chat_id INTEGER NOT NULL,
  created_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_exp ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS auth_nonces(
  fingerprint TEXT PRIMARY KEY, bot TEXT NOT NULL, telegram_id TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS nonces_created ON auth_nonces(created_at);
CREATE TABLE IF NOT EXISTS preferences(
  tenant TEXT NOT NULL, agent TEXT NOT NULL, telegram_id TEXT NOT NULL,
  style TEXT NOT NULL, detail TEXT NOT NULL, custom_style TEXT NOT NULL,
  version INTEGER NOT NULL, applied_version INTEGER, application_status TEXT NOT NULL,
  updated_at REAL NOT NULL, PRIMARY KEY(tenant, agent, telegram_id));
CREATE TABLE IF NOT EXISTS plans(
  plan_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, agent TEXT NOT NULL, telegram_id TEXT NOT NULL,
  bot TEXT NOT NULL, chat_id INTEGER NOT NULL, action_id TEXT NOT NULL, snapshot TEXT NOT NULL,
  prompt TEXT NOT NULL, requirements TEXT NOT NULL, consequences TEXT NOT NULL,
  preferences_version INTEGER NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS plans_exp ON plans(expires_at);
CREATE TABLE IF NOT EXISTS idempotency(
  tenant TEXT NOT NULL, agent TEXT NOT NULL, telegram_id TEXT NOT NULL, key TEXT NOT NULL,
  payload_hash TEXT NOT NULL, operation_id TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(tenant, agent, telegram_id, key));
CREATE TABLE IF NOT EXISTS operations(
  operation_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, agent TEXT NOT NULL, telegram_id TEXT NOT NULL,
  bot TEXT NOT NULL, chat_id INTEGER NOT NULL, plan_id TEXT NOT NULL UNIQUE, turn_id TEXT NOT NULL UNIQUE,
  execution_status TEXT NOT NULL, delivery_status TEXT NOT NULL, budget_status TEXT NOT NULL,
  error_code TEXT, reply_text TEXT, tokens_used INTEGER, reserved_tokens INTEGER NOT NULL,
  demo INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, started_at REAL, finished_at REAL);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, id);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, operation_id TEXT NOT NULL,
  kind TEXT NOT NULL, amount INTEGER NOT NULL, created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ledger_once ON ledger(operation_id, kind);
"""


class Store:
    """SQLite: одно соединение на процесс, явное закрытие, транзакции под RLock.

    Одно соединение вместо соединения-на-поток исключает утечку дескрипторов,
    а RLock держит инвариант «ровно один победитель» для версий, ключей и приёма.
    """

    def __init__(self, path: str):
        if path == ":memory:":
            raise SystemExit("store: :memory: не поддерживается — нужен файл (WAL, перезапуск)")
        self.path = path
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA)
        except BaseException:
            self._conn.close()
            raise

    @contextmanager
    def tx(self):
        """BEGIN IMMEDIATE: проверки и записи видны целиком или никак."""
        with self._lock:
            if self._closed:
                raise ServiceUnavailable("Хранилище закрыто")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, args).fetchone()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --- предпочтения -----------------------------------------------------------

def default_prefs() -> dict[str, Any]:
    return {**DEFAULT_PREFS, "version": 0, "applied_version": None, "application_status": "pending"}


class PrefsService:
    """Настройки: версия растёт монотонно, применение подтверждается отдельно."""

    def __init__(self, store: Store, clock: Callable[[], float] = time.time):
        self.store = store
        self.clock = clock

    def get(self, ctx: Ctx) -> dict[str, Any]:
        row = self.store.one(
            "SELECT * FROM preferences WHERE tenant=? AND agent=? AND telegram_id=?", ctx.owner_key
        )
        return self._row_to_dict(row)

    def patch(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        expected = payload["expected_version"]
        reset = bool(payload.get("reset_style"))
        now = self.clock()
        with self.store.tx() as conn:
            row = conn.execute(
                "SELECT * FROM preferences WHERE tenant=? AND agent=? AND telegram_id=?", ctx.owner_key
            ).fetchone()
            current = self._row_to_dict(row)
            if current["version"] != expected:
                raise ApiError("VERSION_CONFLICT", "Настройки изменились, обновите экран")
            target = {**current}
            if reset:
                target.update({**DEFAULT_PREFS, "style": "friendly", "detail": "auto"})
            else:
                for key in ("style", "detail", "custom_style"):
                    if key in payload:
                        target[key] = payload[key]
            new_version = current["version"] + 1
            conn.execute(
                "INSERT INTO preferences(tenant,agent,telegram_id,style,detail,custom_style,version,"
                "applied_version,application_status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tenant,agent,telegram_id) DO UPDATE SET style=excluded.style,"
                "detail=excluded.detail, custom_style=excluded.custom_style, version=excluded.version,"
                "applied_version=NULL, application_status='pending', updated_at=excluded.updated_at",
                (*ctx.owner_key, target["style"], target["detail"], target["custom_style"],
                 new_version, None, "pending", now),
            )
        return {
            "style": target["style"],
            "detail": target["detail"],
            "custom_style": target["custom_style"],
            "version": new_version,
            "applied_version": None,
            "application_status": "pending",
        }

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            return default_prefs()
        return {
            "style": row["style"],
            "detail": row["detail"],
            "custom_style": row["custom_style"],
            "version": row["version"],
            "applied_version": row["applied_version"],
            "application_status": row["application_status"],
        }


# --- бюджет -----------------------------------------------------------------

class BudgetGateway:
    """Учёт бюджета. Реальный шлюз обязан быть fail-closed."""

    name = "abstract"

    def reserve(self, ctx: Ctx, operation_id: str, turn_id: str, estimate: int) -> int:
        raise NotImplementedError

    def settle(self, ctx: Ctx, operation_id: str, turn_id: str, tokens: int) -> None:
        raise NotImplementedError

    def release(self, ctx: Ctx, operation_id: str, turn_id: str) -> None:
        raise NotImplementedError


class DemoBudget(BudgetGateway):
    """Локальный демонстрационный учёт. Не финансовый источник, помечен как демо."""

    name = "demo"

    def __init__(self, store: Store, registry: Registry, clock: Callable[[], float] = time.time):
        self.store = store
        self.registry = registry
        self.clock = clock

    @staticmethod
    def _usage(conn: sqlite3.Connection, tenant: str) -> tuple[int, int]:
        rows = conn.execute(
            "SELECT operation_id, kind, amount FROM ledger WHERE tenant=?", (tenant,)
        ).fetchall()
        closed = {r["operation_id"] for r in rows if r["kind"] in ("release", "settle")}
        reserved = sum(r["amount"] for r in rows
                       if r["kind"] == "reserve" and r["operation_id"] not in closed)
        spent = sum(r["amount"] for r in rows if r["kind"] == "settle")
        return int(reserved), int(spent)

    def reserve(self, ctx: Ctx, operation_id: str, turn_id: str, estimate: int) -> int:
        tenant = self.registry.tenant(ctx.tenant)
        if tenant is None:
            raise BudgetUnavailable("Тенант не найден в реестре")
        with self.store.tx() as conn:
            reserved, spent = self._usage(conn, ctx.tenant)
            if reserved + spent + estimate > tenant.budget_tokens:
                raise BudgetExhausted()
            conn.execute(
                "INSERT INTO ledger(tenant,operation_id,kind,amount,created_at) VALUES(?,?,?,?,?)",
                (ctx.tenant, operation_id, "reserve", estimate, self.clock()),
            )
        return estimate

    def settle(self, ctx: Ctx, operation_id: str, turn_id: str, tokens: int) -> None:
        with self.store.tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO ledger(tenant,operation_id,kind,amount,created_at) "
                "VALUES(?,?,?,?,?)", (ctx.tenant, operation_id, "settle", int(tokens), self.clock()),
            )

    def release(self, ctx: Ctx, operation_id: str, turn_id: str) -> None:
        with self.store.tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO ledger(tenant,operation_id,kind,amount,created_at) "
                "VALUES(?,?,?,?,?)", (ctx.tenant, operation_id, "release", 0, self.clock()),
            )

    def usage(self, tenant: str) -> tuple[int, int]:
        with self.store.tx() as conn:
            return self._usage(conn, tenant)


class HttpBudget(BudgetGateway):
    """Шлюз учёта Олимпа: адреса и токен задаются конфигурацией, без догадок.

    Ожидаемые маршруты (сверяются с контрактом панели перед включением):
      POST {base}/reserve {turn_id, tenant, agent, estimate, operation_id} -> {reserved}
      POST {base}/settle  {turn_id, tokens, operation_id}                 -> {}
      POST {base}/release {turn_id, operation_id}                         -> {}
    Любой не-2xx, таймаут или неверный JSON — fail-closed.
    """

    name = "gateway"

    def __init__(self, base_url: str, token_env: str, timeout: float = 10.0):
        if not base_url or not token_env:
            raise SystemExit("budget: для шлюза нужны base_url и token_env")
        self.base_url = base_url.rstrip("/")
        self.token_env = token_env
        self.timeout = timeout

    def _call(self, action: str, payload: dict) -> dict:
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise BudgetUnavailable("Токен шлюза бюджета не настроен")
        req = urllib.request.Request(
            f"{self.base_url}/{action}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise BudgetExhausted()
            raise BudgetUnavailable("Шлюз бюджета вернул ошибку")
        except (urllib.error.URLError, TimeoutError, ValueError):
            raise BudgetUnavailable("Шлюз бюджета недоступен")

    def reserve(self, ctx: Ctx, operation_id: str, turn_id: str, estimate: int) -> int:
        data = self._call("reserve", {"turn_id": turn_id, "tenant": ctx.tenant,
                                      "agent": ctx.agent, "estimate": estimate,
                                      "operation_id": operation_id})
        reserved = data.get("reserved", estimate)
        if isinstance(reserved, bool) or not isinstance(reserved, int) or reserved < 0:
            raise BudgetUnavailable("Шлюз бюджета вернул некорректный резерв")
        return reserved

    def settle(self, ctx: Ctx, operation_id: str, turn_id: str, tokens: int) -> None:
        self._call("settle", {"turn_id": turn_id, "tokens": int(tokens),
                              "operation_id": operation_id})

    def release(self, ctx: Ctx, operation_id: str, turn_id: str) -> None:
        self._call("release", {"turn_id": turn_id, "operation_id": operation_id})


# --- исполнитель и доставка -------------------------------------------------

@dataclass(frozen=True)
class ExecRequest:
    ctx: Ctx
    operation_id: str
    turn_id: str
    action_id: str
    prompt: str
    snapshot: dict[str, Any]


@dataclass(frozen=True)
class ExecResult:
    text: str
    tokens: int


@dataclass(frozen=True)
class DeliveryResult:
    state: str            # sent | failed | unknown | not_sent
    detail: str = ""
    message_id: int | None = None


class Executor:
    demo = False

    def run(self, request: ExecRequest) -> ExecResult:
        raise NotImplementedError


class DemoExecutor(Executor):
    """Заглушка: ответ не от агента и всегда помечается как демонстрация."""

    demo = True

    def run(self, request: ExecRequest) -> ExecResult:
        style = STYLE_TEXT.get(request.snapshot.get("style", "friendly"), STYLE_TEXT["friendly"])[0]
        text = (
            "ДЕМО: агент не вызывался. Заранее заготовленный ответ Mini App, "
            f"стиль «{style}», детализация «{request.snapshot.get('detail', 'auto')}». "
            "Расход токенов условный."
        )
        return ExecResult(text=text, tokens=len(text.split()))


class HttpExecutor(Executor):
    """Реальный вызов агента: POST {url} {turn_id, tenant, agent, prompt, preferences}."""

    def __init__(self, url: str, token_env: str, timeout: float = 120.0):
        if not url:
            raise SystemExit("executor: для реального режима нужен url")
        self.url = url
        self.token_env = token_env
        self.timeout = timeout

    def run(self, request: ExecRequest) -> ExecResult:
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ServiceUnavailable("Токен исполнителя не настроен")
        body = {
            "turn_id": request.turn_id,
            "operation_id": request.operation_id,
            "tenant": request.ctx.tenant,
            "agent": request.ctx.agent,
            "action_id": request.action_id,
            "prompt": request.prompt,
            "preferences": request.snapshot,
        }
        req = urllib.request.Request(
            self.url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            raise ExecutorError(f"Исполнитель вернул {exc.code}", unknown=exc.code >= 500)
        except (TimeoutError, urllib.error.URLError, ValueError):
            # Обрыв/таймаут: расход мог возникнуть — исход неизвестен.
            raise ExecutorError("Исполнитель не ответил", unknown=True)
        text = data.get("text")
        tokens = data.get("tokens", 0)
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise ExecutorError("Исполнитель вернул некорректный расход", unknown=True)
        if not isinstance(text, str) or not text.strip():
            raise ExecutorError("Исполнитель вернул пустой ответ", unknown=True)
        return ExecResult(text=text, tokens=tokens)


class Delivery:
    demo = False

    def send(self, ctx: Ctx, text: str, operation_id: str) -> DeliveryResult:
        raise NotImplementedError


class DemoDelivery(Delivery):
    """Ничего не отправляет и не притворяется, что отправила."""

    demo = True

    def send(self, ctx: Ctx, text: str, operation_id: str) -> DeliveryResult:
        # not_started — единственное честное состояние из контракта: отправки не было.
        return DeliveryResult(state="not_started", detail="демо: сообщение не отправлялось")


class TelegramDelivery(Delivery):
    def __init__(self, registry: Registry, api_base: str = "https://api.telegram.org",
                 timeout: float = 10.0):
        self.registry = registry
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    def send(self, ctx: Ctx, text: str, operation_id: str) -> DeliveryResult:
        bot = self.registry.bot(ctx.bot)
        if bot is None:
            return DeliveryResult(state="failed", detail="бот не найден в реестре")
        try:
            token = bot.token()
        except ServiceUnavailable:
            return DeliveryResult(state="failed", detail="токен бота не настроен")
        payload = json.dumps({"chat_id": ctx.chat_id, "text": text,
                              "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(
            f"{self.api_base}/bot{token}/sendMessage", data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            return DeliveryResult(state="unknown" if exc.code >= 500 else "failed",
                                  detail=f"Telegram HTTP {exc.code}")
        except (TimeoutError, urllib.error.URLError, ValueError):
            return DeliveryResult(state="unknown", detail="Telegram не ответил")
        if not data.get("ok"):
            return DeliveryResult(state="failed", detail="Telegram отклонил сообщение")
        message_id = data.get("result", {}).get("message_id")
        return DeliveryResult(state="sent", detail="отправлено",
                              message_id=message_id if isinstance(message_id, int) else None)


# --- сервис -----------------------------------------------------------------

PLAN_TTL = 300
SESSION_TTL = 1800


class Service:
    """Сквозной сценарий: вход, настройки, предпросмотр, приём операции, работник, доставка."""

    def __init__(self, registry: Registry, store: Store, *, budget: BudgetGateway,
                 executor: Executor, delivery: Delivery, demo: bool,
                 clock: Callable[[], float] = time.time,
                 workers: int = 2, rate_limit: int = 120,
                 hooks: dict[str, Callable[[str], None]] | None = None):
        self.registry = registry
        self.store = store
        self.budget = budget
        self.executor = executor
        self.delivery = delivery
        self.demo = bool(demo)
        self.clock = clock
        self.prefs = PrefsService(store, clock)
        self.rate_limit = rate_limit
        self.hooks = hooks or {}
        self._stop = threading.Event()
        self._wake = threading.Condition()
        self._threads: list[threading.Thread] = []
        self._worker_count = workers
        self._janitor: threading.Thread | None = None
        self._fds_baseline: int | None = None

    # --- запуск и остановка ------------------------------------------------

    def start(self) -> None:
        self.recover()
        for i in range(self._worker_count):
            t = threading.Thread(target=self._worker_loop, name=f"job-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        self._janitor = threading.Thread(target=self._janitor_loop, name="janitor", daemon=True)
        self._janitor.start()

    def stop(self) -> None:
        self._stop.set()
        with self._wake:
            self._wake.notify_all()
        for t in self._threads:
            t.join(timeout=5)
        self._threads.clear()
        if self._janitor is not None:
            self._janitor.join(timeout=5)
            self._janitor = None
        self.store.close()

    def hook(self, name: str) -> None:
        fn = self.hooks.get(name)
        if fn is not None:
            fn(name)

    # --- восстановление ----------------------------------------------------

    def recover(self) -> None:
        """Долговечная очередь: незапущенные задания продолжаются, начатые — не повторяются."""
        now = self.clock()
        rows = self.store.all("SELECT * FROM jobs WHERE state='running'")
        with self.store.tx() as conn:
            for row in rows:
                conn.execute(
                    "UPDATE operations SET execution_status='failed', delivery_status='unknown',"
                    " budget_status='unknown', error_code='EXECUTION_UNKNOWN', updated_at=? "
                    "WHERE operation_id=? AND execution_status IN ('accepted','running')",
                    (now, row["operation_id"]),
                )
                conn.execute(
                    "UPDATE jobs SET state='orphaned', finished_at=? WHERE id=? AND state='running'",
                    (now, row["id"]),
                )
            # Операция принята, а задания нет (сбой между вставками) — ставим в очередь.
            conn.execute(
                "INSERT OR IGNORE INTO jobs(operation_id,state,attempts,created_at) "
                "SELECT o.operation_id,'queued',0,? FROM operations o "
                "LEFT JOIN jobs j ON j.operation_id=o.operation_id "
                "WHERE j.id IS NULL AND o.execution_status='accepted'", (now,),
            )

    # --- вход --------------------------------------------------------------

    def open_session(self, init_data: str, bot_hint: str) -> dict[str, Any]:
        bot = self.registry.bot(bot_hint)
        if bot is None:
            raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
        verified = verify_init_data(init_data, bot.token(), now=self.clock())
        registration = self.registry.registration(bot_hint, verified["telegram_id"])
        if registration is None or not registration.active:
            # Подлинная подпись не даёт права доступа: нужна серверная регистрация.
            raise AuthError("FORBIDDEN", "Доступ не настроен — обратитесь к администратору")
        if registration.tenant != bot.tenant:
            raise AuthError("FORBIDDEN", "Доступ не настроен — обратитесь к администратору")
        token = uuid.uuid4().hex + uuid.uuid4().hex
        now = self.clock()
        with self.store.tx() as conn:
            try:
                conn.execute(
                    "INSERT INTO auth_nonces(fingerprint,bot,telegram_id,created_at) VALUES(?,?,?,?)",
                    (verified["fingerprint"], bot_hint, verified["telegram_id"], now),
                )
            except sqlite3.IntegrityError:
                raise AuthError("AUTH_REPLAY", "Этот вход уже использован — откройте приложение заново")
            conn.execute(
                "INSERT INTO sessions(token_hash,bot,telegram_id,tenant,agent,chat_id,"
                "created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (hashlib.sha256(token.encode()).hexdigest(), bot_hint, verified["telegram_id"],
                 registration.tenant, registration.agent, registration.chat_id,
                 now, now + SESSION_TTL),
            )
        return {"access_token": token, "token_type": "Bearer", "expires_in": SESSION_TTL}

    def context(self, token: str | None) -> Ctx:
        if not isinstance(token, str) or len(token) < 32 or len(token) > 512:
            raise AuthError("AUTH_INVALID", "Нужен вход через Telegram")
        row = self.store.one(
            "SELECT * FROM sessions WHERE token_hash=? AND expires_at>?",
            (hashlib.sha256(token.encode()).hexdigest(), self.clock()),
        )
        if row is None:
            raise AuthError("AUTH_EXPIRED", "Сессия истекла, откройте приложение заново")
        ctx = Ctx(tenant=row["tenant"], agent=row["agent"], telegram_id=row["telegram_id"],
                  bot=row["bot"], chat_id=row["chat_id"])
        # Живая проверка регистрации: отзыв и перепривязка закрывают открытую сессию.
        registration = self.registry.registration(ctx.bot, ctx.telegram_id)
        if registration is None or not registration.active:
            raise AuthError("AUTH_INVALID", "Доступ отозван")
        if (registration.tenant != ctx.tenant or registration.agent != ctx.agent
                or registration.chat_id != ctx.chat_id):
            raise AuthError("AUTH_INVALID", "Доступ изменён, откройте приложение заново")
        return ctx

    def close_session(self, token: str) -> None:
        with self.store.tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?",
                         (hashlib.sha256(token.encode()).hexdigest(),))

    # --- чтение ------------------------------------------------------------

    def me(self, ctx: Ctx) -> dict[str, Any]:
        tenant = self.registry.tenant(ctx.tenant)
        if tenant is None:
            raise ApiError("SERVICE_UNAVAILABLE", "Агент не настроен")
        status = "available" if not self._stop.is_set() else "degraded"
        if isinstance(self.executor, DemoExecutor) or type(self.executor).__name__ == "UnavailableExecutor":
            status = "degraded"
        return {
            "agent_name": tenant.agent_name,
            "capabilities": {
                "preferences": True,
                "style_test": "style_test" in tenant.actions,
            },
            "service_status": status,
        }

    def preferences(self, ctx: Ctx) -> dict[str, Any]:
        return self.prefs.get(ctx)

    def update_preferences(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        return self.prefs.patch(ctx, payload)

    def preview(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        action_id = payload["action_id"]
        tenant = self.registry.tenant(ctx.tenant)
        if tenant is None:
            raise ApiError("SERVICE_UNAVAILABLE", "Агент не настроен")
        if action_id not in tenant.actions:
            raise ApiError("ACTION_NOT_AVAILABLE", "Этот тестовый запрос недоступен")
        current = self.prefs.get(ctx)
        if current["version"] != payload["expected_preferences_version"]:
            raise ApiError("VERSION_CONFLICT", "Настройки изменились, обновите экран")
        snapshot = {"style": current["style"], "detail": current["detail"],
                    "custom_style": current["custom_style"], "version": current["version"]}
        now = self.clock()
        plan_id = uuid.uuid4().hex
        prompt = build_prompt(snapshot)
        expires_at = now + PLAN_TTL
        with self.store.tx() as conn:
            conn.execute(
                "INSERT INTO plans(plan_id,tenant,agent,telegram_id,bot,chat_id,action_id,snapshot,"
                "prompt,requirements,consequences,preferences_version,created_at,expires_at,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open')",
                (plan_id, *ctx.owner_key, ctx.bot, ctx.chat_id, action_id,
                 json.dumps(snapshot, sort_keys=True), prompt,
                 json.dumps(build_requirements(snapshot), ensure_ascii=False),
                 json.dumps(build_consequences(snapshot, tenant.estimate_tokens, self.demo),
                            ensure_ascii=False),
                 snapshot["version"], now, expires_at),
            )
        return {
            "plan_id": plan_id,
            "action_id": action_id,
            "expires_at": iso(expires_at),
            "preferences_version": snapshot["version"],
            "prompt": prompt,
            "requirements": build_requirements(snapshot),
            "consequences": build_consequences(snapshot, tenant.estimate_tokens, self.demo),
            "may_consume_budget": True,
            "requires_confirmation": True,
        }

    # --- исполнение --------------------------------------------------------

    @staticmethod
    def payload_hash(ctx: Ctx, plan_id: str) -> str:
        return hashlib.sha256(
            f"{ctx.tenant}|{ctx.agent}|{ctx.telegram_id}|{plan_id}|confirmed".encode()
        ).hexdigest()

    def execute(self, ctx: Ctx, payload: dict[str, Any], idem_key: str) -> dict[str, Any]:
        plan_id = payload["plan_id"]
        tenant = self.registry.tenant(ctx.tenant)
        if tenant is None:
            raise ApiError("SERVICE_UNAVAILABLE", "Агент не настроен")
        digest = self.payload_hash(ctx, plan_id)

        existing = self._by_idem(ctx, idem_key)
        if existing is not None:
            if existing["payload_hash"] != digest:
                raise ApiError("IDEMPOTENCY_CONFLICT",
                               "Ключ идемпотентности уже использован для другого запроса")
            return self.operation_view(self._operation_row(existing["operation_id"]))

        try:
            plan = self._plan_for(ctx, plan_id)
        except _ExistingOperation as exc:
            return self.operation_view(self._operation_row(exc.operation_id))
        current = self.prefs.get(ctx)
        if plan["preferences_version"] != current["version"]:
            raise ApiError("VERSION_CONFLICT", "Настройки изменились, сделайте предпросмотр заново")

        operation_id = uuid.uuid4().hex
        turn_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentnya:{ctx.tenant}:{operation_id}"))
        estimate = tenant.estimate_tokens

        # Резерв — до записи операции и вне транзакции базы: сетевой вызов не держит блокировку.
        reserved = self.budget.reserve(ctx, operation_id, turn_id, estimate)
        try:
            with self.store.tx() as conn:
                now = self.clock()
                try:
                    conn.execute(
                        "INSERT INTO idempotency(tenant,agent,telegram_id,key,payload_hash,"
                        "operation_id,created_at) VALUES(?,?,?,?,?,?,?)",
                        (*ctx.owner_key, idem_key, digest, operation_id, now),
                    )
                except sqlite3.IntegrityError:
                    row = conn.execute(
                        "SELECT * FROM idempotency WHERE tenant=? AND agent=? AND telegram_id=? AND key=?",
                        (*ctx.owner_key, idem_key),
                    ).fetchone()
                    if row is None or row["payload_hash"] != digest:
                        raise ApiError("IDEMPOTENCY_CONFLICT",
                                       "Ключ идемпотентности уже использован для другого запроса")
                    raise _ExistingOperation(row["operation_id"])

                consumed = conn.execute(
                    "UPDATE plans SET status='consumed' WHERE plan_id=? AND status='open'", (plan_id,)
                ).rowcount
                if consumed != 1:
                    raise ApiError("NOT_FOUND", "Предпросмотр не найден — сделайте новый")
                plan_version = conn.execute(
                    "SELECT version FROM preferences WHERE tenant=? AND agent=? AND telegram_id=?",
                    ctx.owner_key,
                ).fetchone()
                live_version = int(plan_version["version"]) if plan_version else 0
                if live_version != plan["preferences_version"]:
                    raise ApiError("VERSION_CONFLICT", "Настройки изменились, сделайте предпросмотр заново")
                conn.execute(
                    "INSERT INTO operations(operation_id,tenant,agent,telegram_id,bot,chat_id,plan_id,"
                    "turn_id,execution_status,delivery_status,budget_status,error_code,reply_text,"
                    "tokens_used,reserved_tokens,demo,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,'accepted','not_started','reserved',NULL,NULL,NULL,?,?,?,?)",
                    (operation_id, *ctx.owner_key, ctx.bot, ctx.chat_id, plan_id, turn_id,
                     reserved, 1 if self.demo else 0, now, now),
                )
                conn.execute(
                    "INSERT INTO jobs(operation_id,state,attempts,created_at) VALUES(?,'queued',0,?)",
                    (operation_id, now),
                )
        except _ExistingOperation as exc:
            self._safe_release(ctx, operation_id, turn_id)
            return self.operation_view(self._operation_row(exc.operation_id))
        except BaseException:
            # Резерв снят только пока исполнение не начиналось — это безопасно.
            self._safe_release(ctx, operation_id, turn_id)
            raise

        self.hook("after_accept")
        with self._wake:
            self._wake.notify_all()
        return self.operation_view(self._operation_row(operation_id))

    def _by_idem(self, ctx: Ctx, idem_key: str) -> sqlite3.Row | None:
        return self.store.one(
            "SELECT * FROM idempotency WHERE tenant=? AND agent=? AND telegram_id=? AND key=?",
            (*ctx.owner_key, idem_key),
        )

    def _plan_for(self, ctx: Ctx, plan_id: str) -> sqlite3.Row:
        plan = self.store.one(
            "SELECT * FROM plans WHERE plan_id=? AND tenant=? AND agent=? AND telegram_id=?",
            (plan_id, *ctx.owner_key),
        )
        if plan is None:
            raise ApiError("NOT_FOUND", "Предпросмотр не найден — сделайте новый")
        if plan["status"] != "open":
            # Повтор по тому же плану отдаёт уже принятую операцию, но только по ключу.
            row = self.store.one("SELECT operation_id FROM operations WHERE plan_id=?", (plan_id,))
            if row is not None:
                raise _ExistingOperation(row["operation_id"])
            raise ApiError("NOT_FOUND", "Предпросмотр уже использован — сделайте новый")
        if plan["expires_at"] <= self.clock():
            raise ApiError("PLAN_EXPIRED", "Предпросмотр истёк — сделайте новый")
        return plan

    def _operation_row(self, operation_id: str) -> sqlite3.Row:
        row = self.store.one("SELECT * FROM operations WHERE operation_id=?", (operation_id,))
        if row is None:
            raise ApiError("NOT_FOUND", "Операция не найдена")
        return row

    def operation(self, ctx: Ctx, operation_id: str) -> dict[str, Any]:
        row = self.store.one(
            "SELECT * FROM operations WHERE operation_id=? AND tenant=? AND agent=? AND telegram_id=?",
            (operation_id, *ctx.owner_key),
        )
        if row is None:
            raise ApiError("NOT_FOUND", "Операция не найдена")
        return self.operation_view(row)

    @staticmethod
    def operation_view(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "operation_id": row["operation_id"],
            "execution_status": row["execution_status"],
            "delivery_status": row["delivery_status"],
            "budget_status": row["budget_status"],
            "error_code": row["error_code"],
            "updated_at": iso(row["updated_at"]),
        }

    def _safe_release(self, ctx: Ctx, operation_id: str, turn_id: str) -> None:
        try:
            self.budget.release(ctx, operation_id, turn_id)
        except ApiError:
            # Не удалось вернуть резерв — это увидит сверка, операция не создана.
            pass

    # --- работник ----------------------------------------------------------

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            job = self._claim_job()
            if job is None:
                with self._wake:
                    self._wake.wait(timeout=0.2)
                continue
            try:
                self._process(job)
            except BaseException as exc:  # noqa: BLE001 — worker не должен умирать молча
                self._fail_job(job["operation_id"], f"worker: {type(exc).__name__}")

    def _claim_job(self) -> sqlite3.Row | None:
        with self.store.tx() as conn:
            row = conn.execute(
                "SELECT j.*, o.tenant, o.agent, o.telegram_id, o.bot, o.chat_id "
                "FROM jobs j JOIN operations o ON o.operation_id=j.operation_id "
                "WHERE j.state='queued' ORDER BY j.id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            claimed = conn.execute(
                "UPDATE jobs SET state='running', started_at=?, attempts=attempts+1 "
                "WHERE id=? AND state='queued'", (self.clock(), row["id"]),
            ).rowcount
            if claimed != 1:
                return None
            conn.execute(
                "UPDATE operations SET execution_status='running', updated_at=? "
                "WHERE operation_id=? AND execution_status='accepted'",
                (self.clock(), row["operation_id"]),
            )
        return row

    def _process(self, job: sqlite3.Row) -> None:
        operation_id = job["operation_id"]
        op = self._operation_row(operation_id)
        plan = self.store.one("SELECT * FROM plans WHERE plan_id=?", (op["plan_id"],))
        if plan is None:
            self._fail_job(operation_id, "PLAN_LOST")
            return
        snapshot = json.loads(plan["snapshot"])
        ctx = Ctx(tenant=op["tenant"], agent=op["agent"], telegram_id=op["telegram_id"],
                  bot=op["bot"], chat_id=op["chat_id"])
        request = ExecRequest(ctx=ctx, operation_id=operation_id, turn_id=op["turn_id"],
                              action_id=plan["action_id"], prompt=plan["prompt"], snapshot=snapshot)

        try:
            result = self.executor.run(request)
        except ExecutorError as exc:
            # Неизвестный исход — не повторяем вслепую и не освобождаем резерв целиком.
            if not exc.unknown:
                try:
                    self.budget.release(ctx, operation_id, op["turn_id"])
                except ApiError:
                    pass
            self._finish_failed(operation_id, "EXECUTION_UNKNOWN" if exc.unknown else "EXECUTION_FAILED",
                                budget_unknown=exc.unknown)
            return
        except ApiError:
            self._finish_failed(operation_id, "SERVICE_UNAVAILABLE", budget_unknown=False)
            return

        self.hook("after_execute")
        tokens = max(0, int(result.tokens))
        budget_ok = True
        try:
            self.budget.settle(ctx, operation_id, op["turn_id"], tokens)
        except ApiError:
            budget_ok = False

        delivery = self.delivery.send(ctx, result.text, operation_id)
        with self.store.tx() as conn:
            conn.execute(
                "UPDATE operations SET execution_status='succeeded', delivery_status=?,"
                " budget_status=?, error_code=NULL, reply_text=?, tokens_used=?, updated_at=? "
                "WHERE operation_id=?",
                (delivery.state, "settled" if budget_ok else "unknown", result.text, tokens,
                 self.clock(), operation_id),
            )
            conn.execute("UPDATE jobs SET state='done', finished_at=? WHERE operation_id=?",
                         (self.clock(), operation_id))
        self.hook("after_delivery")

    def _finish_failed(self, operation_id: str, code: str, *, budget_unknown: bool) -> None:
        with self.store.tx() as conn:
            conn.execute(
                "UPDATE operations SET execution_status='failed', delivery_status='not_started',"
                " budget_status=?, error_code=?, updated_at=? WHERE operation_id=?",
                ("unknown" if budget_unknown else "released", code, self.clock(), operation_id),
            )
            conn.execute("UPDATE jobs SET state='done', finished_at=? WHERE operation_id=?",
                         (self.clock(), operation_id))

    def _fail_job(self, operation_id: str, code: str) -> None:
        try:
            with self.store.tx() as conn:
                conn.execute(
                    "UPDATE operations SET execution_status='failed', delivery_status='not_started',"
                    " budget_status='unknown', error_code=?, updated_at=? WHERE operation_id=?",
                    (code[:80], self.clock(), operation_id),
                )
                conn.execute("UPDATE jobs SET state='done', finished_at=? WHERE operation_id=?",
                             (self.clock(), operation_id))
        except ApiError:
            pass

    # --- уборка ------------------------------------------------------------

    def _janitor_loop(self) -> None:
        while not self._stop.wait(60):
            try:
                self.cleanup()
            except BaseException:  # noqa: BLE001
                pass

    def cleanup(self) -> dict[str, int]:
        now = self.clock()
        removed = {}
        with self.store.tx() as conn:
            removed["sessions"] = conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now,)).rowcount
            removed["nonces"] = conn.execute(
                "DELETE FROM auth_nonces WHERE created_at<?", (now - 86400,)
            ).rowcount
            removed["plans"] = conn.execute(
                "DELETE FROM plans WHERE expires_at<? AND status='open'", (now - 3600,)
            ).rowcount
            removed["jobs"] = conn.execute(
                "DELETE FROM jobs WHERE state IN ('done','orphaned') AND finished_at<?",
                (now - 7 * 86400,),
            ).rowcount
        return removed


class _ExistingOperation(Exception):
    def __init__(self, operation_id: str):
        super().__init__(operation_id)
        self.operation_id = operation_id

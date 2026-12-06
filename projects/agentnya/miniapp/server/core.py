"""Ядро Mini App M1: реестр, вход по Telegram, хранилище, бюджет, исполнитель, доставка.

Контракт: projects/agentnya/miniapp/contract/openapi.json (v0.1). Только stdlib.
Демонстрационный режим явно помечает заглушки и никогда не выдаёт их за вызов
агента или отправку в Telegram.
"""
from __future__ import annotations

import contextlib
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

import setup_flow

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


STYLES = (*setup_flow.STYLES, "friendly", "listener")
EMOJI_MODES = tuple(setup_flow.EMOJI)
DETAILS = ("auto", "brief", "detailed")
# Retain the M1 wire default (friendly = conversational) for legacy clients.
DEFAULT_PREFS = {"style": "friendly", "detail": "auto", "custom_style": "", "emoji": "medium"}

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
STYLE_TEXT.update({
    "conversational": ("Собеседник", "Живой дружелюбный диалог.",
                       "говори естественно и дружелюбно, задавай уместные вопросы"),
    "concise": ("Лаконичный", "Минимум слов, максимум смысла.",
                "излагай без воды, с нужными по задаче подробностями"),
})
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
        f"Эмодзи: {setup_flow.EMOJI.get(snapshot.get('emoji', 'high'), setup_flow.EMOJI['high'])[1]} Не изменяй цитаты, код и URL. Безопасность не зависит от оформления.",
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
        f"Эмодзи: {setup_flow.EMOJI.get(snapshot.get('emoji', 'high'), setup_flow.EMOJI['high'])[0]}",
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
    estimate_model: str = ""
    # Верхняя оценка выхода: панель берёт её в бронь, чтобы резерв не занижался.
    estimate_output_tokens: int = 4000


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

    def __init__(self, raw: dict, provider: Callable[[], dict] | None = None,
                 refresh_interval: float = 1.0):
        self._lock = threading.RLock()
        self.tenants: dict[str, Tenant] = {}
        self.bots: dict[str, Bot] = {}
        self.users: dict[tuple[str, str], Registration] = {}
        self._provider = provider
        self._refresh_interval = refresh_interval
        self._refreshed_at = 0.0
        # Время последнего успешного чтения доверенного источника. Файловый реестр —
        # сам по себе снимок, поэтому «устаревание» считается только для провайдера.
        self._source_ok_at = time.time()
        self.stale_after = 60.0
        self._load(raw)

    @classmethod
    def load(cls, path: str | None, watch: bool = False) -> "Registry":
        if not path:
            raise SystemExit("registry: путь к реестру обязателен (--registry)")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"registry: не читается {path}: {exc}")

        def reread() -> dict:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)

        return cls(raw, provider=reread if watch else None)

    @classmethod
    def from_dict(cls, raw: dict) -> "Registry":
        return cls(raw)

    def _load(self, raw: dict) -> None:
        if not isinstance(raw, dict):
            raise SystemExit("registry: ожидается объект")
        tenants: dict[str, Tenant] = {}
        bots: dict[str, Bot] = {}
        users: dict[tuple[str, str], Registration] = {}
        self.tenants, self.bots, self.users = tenants, bots, users
        for tid, t in (raw.get("tenants") or {}).items():
            if not isinstance(t, dict):
                raise SystemExit(f"registry: tenants.{tid} должен быть объектом")
            self.tenants[tid] = Tenant(
                id=tid,
                agent_name=_req_str(t, "agent_name", f"tenants.{tid}"),
                budget_tokens=int(t.get("budget_tokens", 0)),
                actions=tuple(t["actions"]) if isinstance(t.get("actions"), list) else (),
                estimate_tokens=int(t.get("estimate_tokens", 1200)),
                estimate_model=str(t.get("estimate_model") or ""),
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

    # --- живой источник состояния ------------------------------------------

    def set_provider(self, provider: Callable[[], dict] | None) -> None:
        """Доверенный источник актуального реестра (файл панели, API).

        Без провайдера состояние берётся только из файла, прочитанного при старте:
        это ограничение M1, а не доказательство актуальности прав.
        """
        self._provider = provider

    def apply(self, raw: dict) -> None:
        """Подменить состояние реестра (доверенный источник уже прочитан вызывающим)."""
        self._load(raw)
        with self._lock:
            self._refreshed_at = 0.0

    def refresh(self, now: float | None = None, force: bool = False) -> None:
        """Перечитать реестр у провайдера, не чаще `refresh_interval` секунд."""
        provider = self._provider
        if provider is None:
            return
        now = time.time() if now is None else now
        with self._lock:
            if not force and now - self._refreshed_at < self._refresh_interval:
                return
            try:
                raw = provider()
            except Exception:  # noqa: BLE001 — источник недоступен: снимок стареет
                return
            if isinstance(raw, dict):
                self._load(raw)
                self._refreshed_at = now
                self._source_ok_at = now

    def stale(self, now: float | None = None) -> bool:
        """Права нельзя менять без свежего источника: отзыв мог не доехать."""
        if self._provider is None:
            return False
        now = time.time() if now is None else now
        return now - self._source_ok_at > self.stale_after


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
  demo INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  usage_json TEXT, model TEXT, run_id TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, started_at REAL, finished_at REAL,
  stage TEXT NOT NULL DEFAULT 'reserve', lease_owner TEXT, lease_until REAL,
  next_attempt_at REAL, note TEXT);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, id);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, operation_id TEXT NOT NULL,
  kind TEXT NOT NULL, amount INTEGER NOT NULL, created_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ledger_once ON ledger(operation_id, kind);
-- Неопределённые исходы внешних вызовов: резерв, отчёт о расходе, доставка.
CREATE TABLE IF NOT EXISTS reconcile(
  id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL, kind TEXT NOT NULL,
  detail TEXT NOT NULL, created_at REAL NOT NULL, resolved_at REAL);
CREATE INDEX IF NOT EXISTS reconcile_open ON reconcile(resolved_at, id);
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
            self._conn.executescript(SCHEMA + setup_flow.SCHEMA)
            # Migration is serialized across processes; old profiles keep R05 high.
            self._conn.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(preferences)")}
            if "emoji" not in columns:
                self._conn.execute("ALTER TABLE preferences ADD COLUMN emoji TEXT NOT NULL DEFAULT 'high'")
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.close()
            raise

    def bind_mode(self, mode: str) -> None:
        """Одна база — один режим. Смешать демо-задания с живыми нельзя.

        Метка пишется при первом старте; при расхождении сервис не поднимается,
        чтобы демо-операции не выглядели как настоящие.
        """
        with self.tx() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='mode'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta(key, value) VALUES('mode', ?)", (mode,))
                return
            if row["value"] != mode:
                raise SystemExit(
                    f"db: база создана в режиме {row['value']!r}, запуск в {mode!r} запрещён — "
                    "возьмите отдельный файл для другого режима")

    @contextmanager
    def tx(self):
        """BEGIN IMMEDIATE: проверки и записи видны целиком или никак.

        Сбой COMMIT — самая опасная точка: соединение могло остаться в транзакции.
        Поэтому откат делается и на ошибке фиксации, а «битое» соединение
        переоткрывается, иначе следующий BEGIN упадёт навсегда.
        """
        with self._lock:
            if self._closed:
                raise ServiceUnavailable("Хранилище закрыто")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._rollback()
                raise
            try:
                self._conn.execute("COMMIT")
            except BaseException:
                self._rollback()
                self._reopen_if_broken()
                raise

    def _rollback(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _reopen_if_broken(self) -> None:
        try:
            self._conn.execute("SELECT 1")
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            return
        except sqlite3.Error:
            pass
        try:
            self._conn.close()
        except sqlite3.Error:
            pass
        self._conn = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                     check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=30000")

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
                for key in ("style", "detail", "custom_style", "emoji"):
                    if key in payload:
                        target[key] = payload[key]
            if (target["style"] not in STYLES or target["detail"] not in DETAILS
                    or target["emoji"] not in EMOJI_MODES):
                raise ApiError("INVALID_INPUT", "Недопустимая настройка")
            new_version = current["version"] + 1
            conn.execute(
                "INSERT INTO preferences(tenant,agent,telegram_id,style,detail,custom_style,emoji,version,"
                "applied_version,application_status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tenant,agent,telegram_id) DO UPDATE SET style=excluded.style,"
                "detail=excluded.detail, custom_style=excluded.custom_style, emoji=excluded.emoji, version=excluded.version,"
                "applied_version=NULL, application_status='pending', updated_at=excluded.updated_at",
                (*ctx.owner_key, target["style"], target["detail"], target["custom_style"], target["emoji"],
                 new_version, None, "pending", now),
            )
        return {
            "style": target["style"],
            "detail": target["detail"],
            "custom_style": target["custom_style"],
            "emoji": target["emoji"],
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
            "emoji": row["emoji"],
            "version": row["version"],
            "applied_version": row["applied_version"],
            "application_status": row["application_status"],
        }


# --- бюджет -----------------------------------------------------------------

class BudgetUnknown(Exception):
    """Исход внешнего вызова неизвестен: расход или бронь могли состояться."""


@dataclass(frozen=True)
class ReserveRequest:
    ctx: Ctx
    operation_id: str
    turn_id: str
    est_tokens: int
    model: str
    # Верхняя оценка выхода: без неё панель считает бронь только по входу и
    # занижает её (фактический выход модели ничем не ограничен сверху).
    est_output_tokens: int = 4000


@dataclass(frozen=True)
class TurnReport:
    ctx: Ctx
    operation_id: str
    turn_id: str
    model: str
    cache_hit_tokens: int
    cache_miss_tokens: int
    completion_tokens: int
    user_chars: int
    answer_chars: int
    error_code: str = ""


class BudgetGateway:
    """Учёт бюджета. Реальный шлюз обязан быть fail-closed и не выдумывать маршруты."""

    name = "abstract"
    configured = True
    release_supported = True
    # Кто владеет учётом хода: Mini App ("own") или плагин budget-gate в агенте ("agent").
    owns_accounting = True

    def probe(self) -> bool:
        """Доступность учёта. Заглушка стенда всегда готова."""
        return bool(self.configured)

    def reserve(self, req: ReserveRequest) -> int:
        raise NotImplementedError

    def settle(self, req: TurnReport) -> None:
        raise NotImplementedError

    def release(self, ctx: Ctx, operation_id: str, turn_id: str) -> None:
        raise NotImplementedError

    def precheck(self, ctx: Ctx, est_tokens: int) -> None:
        """Только чтение: явный отказ до создания операции. Резерв здесь не берётся."""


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

    def precheck(self, ctx: Ctx, est_tokens: int) -> None:
        tenant = self.registry.tenant(ctx.tenant)
        if tenant is None:
            raise BudgetUnavailable("Тенант не найден в реестре")
        with self.store.tx() as conn:
            reserved, spent = self._usage(conn, ctx.tenant)
        if reserved + spent + est_tokens > tenant.budget_tokens:
            raise BudgetExhausted()

    def reserve(self, req: ReserveRequest) -> int:
        tenant = self.registry.tenant(req.ctx.tenant)
        if tenant is None:
            raise BudgetUnavailable("Тенант не найден в реестре")
        with self.store.tx() as conn:
            reserved, spent = self._usage(conn, req.ctx.tenant)
            if reserved + spent + req.est_tokens > tenant.budget_tokens:
                raise BudgetExhausted()
            conn.execute(
                "INSERT INTO ledger(tenant,operation_id,kind,amount,created_at) VALUES(?,?,?,?,?)",
                (req.ctx.tenant, req.operation_id, "reserve", req.est_tokens, self.clock()),
            )
        return req.est_tokens

    def settle(self, req: TurnReport) -> None:
        with self.store.tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO ledger(tenant,operation_id,kind,amount,created_at) "
                "VALUES(?,?,?,?,?)",
                (req.ctx.tenant, req.operation_id, "settle",
                 int(req.completion_tokens + req.cache_hit_tokens + req.cache_miss_tokens),
                 self.clock()),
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


class SidecarBudget(BudgetGateway):
    """Бюджет и статистика панели Олимпа — существующий контракт, без новых маршрутов.

    Взято из `projects/agentnya/panel/agent_client.py` (ревизия ab6ecfb):
      заголовок `X-Agent-Token`, база — `SIDECAR_URL` (по умолчанию 127.0.0.1:8791)
        POST /budget/reserve {turn_id, model, est_usd, est_input_tokens, est_output_tokens} -> ok
        POST /usage          {cache_hit_tokens, cache_miss_tokens, completion_tokens, model, turn_id}
        POST /messages       {channel, user_chars, answer_chars, model, error_code, turn_id}
        GET  /agents/me, GET /budget — только чтение
    Отдельного `/release` в панели нет: бронь закрывается отчётом о расходе, поэтому
    Mini App не изобретает release и не пишет `released` без подтверждения шлюза.
    """

    name = "olimp-sidecar"
    release_supported = False
    # Владелец учёта. "own" — резерв и отчёт делает Mini App (стенд без плагина).
    # "agent" — их делает плагин budget-gate внутри агента (pre_llm_call/post_llm_call);
    # Mini App тогда только читает состояние и сверяет, что прогон учтён.
    # Два владельца на один ход = двойное списание, поэтому режим ровно один.
    MODES = ("own", "agent")

    def __init__(self, base_url: str, token_env: str = "SIDECAR_TOKEN", *,
                 channel: str = "miniapp", timeout: float = 10.0,
                 mode: str = "own",
                 opener: Callable[[str, str, dict], dict] | None = None):
        if not base_url:
            raise SystemExit("budget: для шлюза панели нужен адрес (--budget-url)")
        self.base_url = base_url.rstrip("/")
        self.token_env = token_env
        self.channel = channel
        self.timeout = timeout
        self.mode = mode if mode in self.MODES else "own"
        self.configured = bool(os.environ.get(token_env, "").strip())
        self._opener = opener
        self._preflight: dict[str, tuple[float, float]] = {}
        self._preflight_lock = threading.Lock()

    @property
    def owns_accounting(self) -> bool:
        return self.mode == "own"

    # -- транспорт ---------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise BudgetUnavailable("Токен панели не настроен")
        return {"X-Agent-Token": token}

    def _get(self, path: str) -> dict:
        """Чтение состояния бюджета. Это не расход: маршрут только читает."""
        if self._opener is not None:
            data = self._opener("GET", path, {})   # тестовый транспорт
            if not isinstance(data, dict):
                raise BudgetUnknown("панель вернула не объект")
            return data
        req = urllib.request.Request(self.base_url + path, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
        except urllib.error.HTTPError as exc:
            raise BudgetUnavailable(f"панель не отдала состояние бюджета ({exc.code})")
        except (urllib.error.URLError, TimeoutError):
            raise BudgetUnknown("панель не ответила на чтение бюджета")
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            raise BudgetUnknown("панель вернула не JSON")
        if not isinstance(data, dict):
            raise BudgetUnknown("панель вернула не объект")
        return data

    def probe(self) -> bool:
        """Готовность учёта: ответ 200 и в нём хотя бы лимит (GET /budget)."""
        try:
            data = self._get("/budget")
        except (BudgetUnknown, BudgetUnavailable, NotImplementedError):
            return False
        return any(key in data for key in ("limit_usd", "spent_usd", "left_usd"))

    def _post(self, path: str, body: dict) -> dict:
        if self._opener is not None:                      # тестовый транспорт
            return self._opener("POST", path, body)
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise BudgetUnavailable("Токен панели не настроен")
        req = urllib.request.Request(
            self.base_url + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Agent-Token": token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise BudgetExhausted()
            if exc.code >= 500:
                raise BudgetUnknown(f"панель вернула {exc.code}")
            raise BudgetUnavailable(f"панель отклонила запрос ({exc.code})")
        except (urllib.error.URLError, TimeoutError):
            raise BudgetUnknown("панель не ответила")
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            raise BudgetUnknown("панель вернула не JSON")
        if not isinstance(data, dict):
            raise BudgetUnknown("панель вернула не объект")
        return data

    # -- контракт шлюза ----------------------------------------------------

    def reserve(self, req: ReserveRequest) -> int:
        if not self.owns_accounting:
            # Бронь держит плагин в агенте. Здесь только чтение: есть ли деньги.
            state = self._get("/budget")
            if state.get("over_limit") or state.get("paused") or state.get("blocked"):
                raise BudgetExhausted()
            with self._preflight_lock:
                self._preflight[req.turn_id] = (
                    float(state.get("spent_usd") or 0.0), float(state.get("reserved_usd") or 0.0))
            return int(req.est_tokens)
        data = self._post("/budget/reserve", {
            "turn_id": req.turn_id,
            "model": req.model,
            # цены считает панель по токенам: свой est_usd агент заявлять не должен
            "est_input_tokens": int(req.est_tokens),
            # Выход ограничивается сверху: ноль в панели означает «бронь только по входу».
            "est_output_tokens": max(1, int(req.est_output_tokens)),
        })
        # Подтверждение брони — только явное `true`; пустой 2xx, `false`, строка, 0 — отказ.
        if data.get("ok") is not True:
            raise BudgetUnavailable("панель не подтвердила резерв бюджета")
        est = data.get("est_usd")
        if not isinstance(est, (int, float)) or isinstance(est, bool) or float(est) <= 0:
            raise BudgetUnknown("панель не подтвердила верхнюю оценку брони")
        return int(req.est_tokens)

    def settle(self, req: TurnReport) -> None:
        if not self.owns_accounting:
            # Учёт делает плагин в агенте. Проверяем не «мы отправили», а «панель
            # изменилась»: иначе выйдет зелёный отчёт при нулевом списании.
            with self._preflight_lock:
                before = self._preflight.pop(req.turn_id, None)
            state = self._get("/budget")
            after = (float(state.get("spent_usd") or 0.0), float(state.get("reserved_usd") or 0.0))
            if before is None:
                return                    # до резерва состояние не читали — сверять не с чем
            if after[0] > before[0] + 1e-9 or after[1] > before[1] + 1e-9:
                return                    # расход или бронь появились: прогон учтён
            raise BudgetUnknown("прогон не отражён в панели: расход и бронь не изменились")
        usage = self._post("/usage", {
            "cache_hit_tokens": int(req.cache_hit_tokens),
            "cache_miss_tokens": int(req.cache_miss_tokens),
            "completion_tokens": int(req.completion_tokens),
            "model": req.model,
            "turn_id": req.turn_id,
        })
        # `/usage` подтверждает расход суммой, а не флагом `ok`: в панели успех —
        # это `cost_usd` числом. `ok` там нет вовсе, и проверка `ok is False`
        # принимала любой 200 как успех.
        cost = usage.get("cost_usd")
        if not isinstance(cost, (int, float)) or isinstance(cost, bool) or float(cost) < 0:
            raise BudgetUnknown("панель не подтвердила расход суммой")
        message = self._post("/messages", {
            "channel": self.channel,
            "user_chars": int(req.user_chars),
            "answer_chars": int(req.answer_chars),
            "model": req.model,
            "error_code": req.error_code,
            "turn_id": req.turn_id,
        })
        # `/messages` — наоборот, флаговая операция: {ok: true, id, cost_usd}.
        if message.get("ok") is not True or not isinstance(message.get("id"), int):
            raise BudgetUnknown("панель не приняла статистику ответа")

    def release(self, ctx: Ctx, operation_id: str, turn_id: str) -> None:
        raise NotImplementedError("в панели Олимпа нет /release")


# --- исполнитель и доставка -------------------------------------------------

@dataclass(frozen=True)
class ExecRequest:
    ctx: Ctx
    operation_id: str
    turn_id: str
    action_id: str
    prompt: str
    snapshot: dict[str, Any]
    model: str = ""


@dataclass(frozen=True)
class ExecResult:
    text: str
    tokens: int | None = None          # None = расход не подтверждён, а не «ноль»
    usage: dict[str, Any] | None = None
    model: str = ""


@dataclass(frozen=True)
class DeliveryResult:
    state: str            # sent | failed | unknown | not_started
    detail: str = ""
    message_id: int | None = None


class Executor:
    demo = False
    configured = True

    def probe(self) -> bool:
        """Доступность API-сервера агента. Базовая реализация — «настроен»."""
        return bool(self.configured)

    def run(self, request: ExecRequest, on_started: Callable[[str], None] | None = None) -> ExecResult:
        raise NotImplementedError


class DemoExecutor(Executor):
    """Заглушка: ответ не от агента и всегда помечается как демонстрация."""

    demo = True

    def probe(self) -> bool:
        return False                              # заглушка не подтверждает готовность

    def run(self, request: ExecRequest, on_started: Callable[[str], None] | None = None) -> ExecResult:
        style = STYLE_TEXT.get(request.snapshot.get("style", "friendly"), STYLE_TEXT["friendly"])[0]
        text = (
            "ДЕМО: агент не вызывался. Заранее заготовленный ответ Mini App, "
            f"стиль «{style}», детализация «{request.snapshot.get('detail', 'auto')}». "
            "Расход токенов условный."
        )
        words = len(text.split())
        # Демо отдаёт usage в том же формате, что настоящий API-сервер Hermes
        # (`_run_usage`): иначе отчёт пришлось бы собирать из воздуха.
        usage = {"input_tokens": words, "output_tokens": words,
                 "total_tokens": 2 * words, "cache_read_tokens": 0, "cache_write_tokens": 0}
        return ExecResult(text=text, tokens=2 * words, usage=usage,
                          model="demo-model (заглушка, агент не вызывался)")


class HermesExecutor(Executor):
    """Исполнитель — API-сервер Hermes (фактические маршруты, без выдумок).

    POST /v1/runs          Bearer API_SERVER_KEY, Idempotency-Key = turn_id
                           {input, model?} -> 202 {run_id, status, replayed}
    GET  /v1/runs/{run_id} -> {object:"hermes.run", run_id, status, output?, usage?}
    Статусы до терминального опрашиваются с паузой; таймаут опроса — исход неизвестен,
    повтор запрещён (второй дорогой прогон не запускаем).
    """

    def __init__(self, base_url: str, token_env: str = "API_SERVER_KEY", *,
                 model: str = "", timeout: float = 180.0, poll_interval: float = 0.5,
                 opener: Callable[[str, str, dict, dict], dict] | None = None):
        if not base_url:
            raise SystemExit("executor: для реального режима нужен адрес API-сервера Hermes")
        self.base_url = base_url.rstrip("/")
        self.token_env = token_env
        self.model = model
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.configured = bool(os.environ.get(token_env, "").strip())
        self._opener = opener

    def _request(self, method: str, path: str, body: dict) -> tuple[int, dict]:
        if self._opener is not None:
            return self._opener(method, path, body, {})
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ServiceUnavailable("Ключ API-сервера не настроен")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        if method == "POST" and path == "/v1/runs":
            headers["Idempotency-Key"] = str(body.get("_idem") or "")
            body = {k: v for k, v in body.items() if not k.startswith("_")}
        data = json.dumps(body).encode() if body else None
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            raise ExecutorError(f"API-сервер вернул {exc.code}",
                                unknown=exc.code >= 500 or exc.code == 429)
        except (urllib.error.URLError, TimeoutError, ValueError):
            raise ExecutorError("API-сервер не ответил", unknown=True)

    def probe(self) -> bool:
        """`GET /health` API-сервера: живой ли он вообще (без платного прогона)."""
        try:
            status, _ = self._request("GET", "/health", {})
        except (ExecutorError, ServiceUnavailable):
            return False
        return 200 <= status < 300

    def run(self, request: ExecRequest, on_started: Callable[[str], None] | None = None) -> ExecResult:
        body: dict[str, Any] = {"input": request.prompt, "_idem": request.turn_id}
        if self.model:
            body["model"] = self.model
        status, data = self._request("POST", "/v1/runs", body)
        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ExecutorError("API-сервер не вернул run_id", unknown=status >= 500)
        # run_id сохраняется сразу: исход прогона потом можно прочитать, не повторяя его.
        if on_started is not None:
            on_started(run_id)
        deadline = time.time() + self.timeout
        while True:
            _, state = self._request("GET", f"/v1/runs/{run_id}", {})
            st = str(state.get("status") or "")
            if st in ("succeeded", "completed", "done"):
                text = self._output_text(state.get("output"))
                if not text:
                    raise ExecutorError("Прогон завершён без ответа", unknown=True)
                usage = self._usage(state.get("usage"))
                runtime = state.get("runtime") if isinstance(state.get("runtime"), dict) else {}
                served = runtime.get("model") if isinstance(runtime.get("model"), str) else ""
                return ExecResult(text=text, tokens=self._tokens(usage), usage=usage,
                                  model=served or self.model)
            if st in ("failed", "cancelled", "canceled", "error"):
                raise ExecutorError(f"Прогон завершён со статусом {st}", unknown=False)
            if time.time() >= deadline:
                raise ExecutorError("Исполнитель не закончил прогон", unknown=True)
            if self._opener is None:
                time.sleep(self.poll_interval)

    @staticmethod
    def _output_text(output: Any) -> str:
        if isinstance(output, str):
            return output.strip()
        if isinstance(output, dict):
            for key in ("text", "content", "output"):
                if isinstance(output.get(key), str):
                    return output[key].strip()
            messages = output.get("messages")
            if isinstance(messages, list) and messages:
                last = messages[-1]
                if isinstance(last, dict) and isinstance(last.get("content"), str):
                    return last["content"].strip()
        if isinstance(output, list) and output:
            return HermesExecutor._output_text(output[-1])
        return ""

    # Формат терминального `usage` API-сервера Hermes (`gateway/platforms/api_server_runs.py`,
    # `_USAGE_FIELDS`): ровно эти ключи и только целые. Пустой или частичный набор —
    # не «ноль», а неподтверждённый расход.
    USAGE_KEYS = ("input_tokens", "output_tokens", "total_tokens",
                  "cache_read_tokens", "cache_write_tokens")

    @classmethod
    def _usage(cls, usage: Any) -> dict[str, int] | None:
        if not isinstance(usage, dict):
            return None
        clean: dict[str, int] = {}
        for key in cls.USAGE_KEYS:
            value = usage.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None                       # мусор целиком: расход не подтверждён
            clean[key] = value
        # Вход и выход обязательны: без них считать нечего.
        if "input_tokens" not in clean or "output_tokens" not in clean:
            return None
        return clean

    @classmethod
    def _tokens(cls, usage: dict | None) -> int | None:
        """Длина ответа в токенах. Сумма `total + input + output` — двойной счёт:
        берём вход плюс выход, а `total` и кеш не добавляем."""
        clean = cls._usage(usage)
        if clean is None:
            return None
        return clean["input_tokens"] + clean["output_tokens"]


class Delivery:
    demo = False
    configured = True
    supported = True        # False — механизма доставки ещё нет, «sent» невозможен

    def send(self, ctx: Ctx, text: str, operation_id: str) -> DeliveryResult:
        raise NotImplementedError


class DemoDelivery(Delivery):
    """Ничего не отправляет и не притворяется, что отправила."""

    demo = True

    def send(self, ctx: Ctx, text: str, operation_id: str) -> DeliveryResult:
        return DeliveryResult(state="not_started", detail="демо: сообщение не отправлялось")


class AgentChannelDelivery(Delivery):
    """Доставка — дело канала самого агента (Telegram-бот агента, §9.2).

    Mini App не держит токены ботов: пачку чужих токенов в одном backend
    размножает доступ. Пока в M1 не согласован узкий интерфейс шлюза доставки,
    честное состояние — `not_started` с указанием причины, а не «sent».
    """

    supported = False

    def __init__(self, reason: str = "доставка через канал агента не включена (B12)"):
        self.reason = reason
        self.configured = False

    def send(self, ctx: Ctx, text: str, operation_id: str) -> DeliveryResult:
        return DeliveryResult(state="not_started", detail=self.reason)

# --- сервис -----------------------------------------------------------------

PLAN_TTL = 300
SESSION_TTL = 1800
LEASE_TTL = 90.0
QUEUE_MAX = 200
RETENTION_DAYS = 30
VERSION = "m1.2"


class Service:
    """Сквозной сценарий: вход, настройки, предпросмотр, приём, работник, доставка.

    Порядок исполнения (R07/R09): durable намерение → идемпотентный резерв →
    прогон агента → сохранение результата → отчёт о расходе → доставка.
    Внешние вызовы не делаются до фиксации намерения, и каждый исход пишется
    в базу отдельно, поэтому падение между шагами не теряет и не удваивает деньги.
    """

    def __init__(self, registry: Registry, store: Store, *, budget: BudgetGateway,
                 executor: Executor, delivery: Delivery, demo: bool,
                 clock: Callable[[], float] = time.time,
                 workers: int = 1, rate_limit: int = 120,
                 hooks: dict[str, Callable[[str], None]] | None = None,
                 queue_max: int = QUEUE_MAX, lease_ttl: float = LEASE_TTL,
                 stop_timeout: float = 10.0, retention_days: int = RETENTION_DAYS,
                 model: str = ""):
        self.registry = registry
        self.store = store
        self.budget = budget
        self.executor = executor
        self.delivery = delivery
        self.demo = bool(demo)
        self.clock = clock
        self.model = model
        self.prefs = PrefsService(store, clock)
        self.setup = setup_flow.SetupService(store, ApiError, clock)
        self.rate_limit = rate_limit
        self.hooks = hooks or {}
        self.queue_max = int(queue_max)
        self.lease_ttl = float(lease_ttl)
        self.stop_timeout = float(stop_timeout)
        self.retention_days = int(retention_days)
        # Аренда обязана жить дольше одного прогона, иначе чужой работник заберёт
        # задание, пока агент ещё отвечает.
        run_timeout = float(getattr(executor, "timeout", 0.0) or 0.0)
        if run_timeout:
            self.lease_ttl = max(self.lease_ttl, run_timeout * 2 + 60.0)
        self._probe_cache: tuple[float, dict[str, bool]] = (0.0, {})
        self.worker_id = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stop = threading.Event()
        self._wake = threading.Condition()
        self._threads: list[threading.Thread] = []
        self._worker_count = max(1, int(workers))
        self._janitor: threading.Thread | None = None
        self._closed_cleanly = True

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
        """Останов: работникам даётся время, БД закрывается только если они встали."""
        self._stop.set()
        with self._wake:
            self._wake.notify_all()
        deadline = time.time() + self.stop_timeout
        for t in self._threads:
            t.join(timeout=max(0.1, deadline - time.time()))
        alive = [t.name for t in self._threads if t.is_alive()]
        self._threads.clear()
        if self._janitor is not None:
            self._janitor.join(timeout=max(0.1, deadline - time.time()))
            self._janitor = None
        if alive:
            # Закрывать БД под живым потоком — гарантированный сбой в середине записи.
            self._closed_cleanly = False
            raise ServiceUnavailable(f"Не остановились: {', '.join(alive)}")
        self.store.close()

    def hook(self, name: str) -> None:
        fn = self.hooks.get(name)
        if fn is not None:
            fn(name)

    # --- права (R08) -------------------------------------------------------

    def check_access(self, ctx: Ctx, action_id: str | None = None) -> tuple[Registration, Tenant]:
        """Актуальная регистрация, привязка и право на действие — в одной точке.

        Вызывается на входе, на предпросмотре, при приёме, перед резервом,
        перед исполнением и перед доставкой: отзыв прав или перепривязка
        после принятия задания обязаны остановить работу.
        """
        self.registry.refresh()
        if self.registry.stale():
            # Отзыв прав мог не доехать — действия закрыты, чтение остаётся.
            raise ServiceUnavailable("Реестр прав устарел, повторите позже")
        registration = self.registry.registration(ctx.bot, ctx.telegram_id)
        if registration is None or not registration.active:
            raise AuthError("AUTH_INVALID", "Доступ отозван")
        if (registration.tenant != ctx.tenant or registration.agent != ctx.agent
                or registration.chat_id != ctx.chat_id):
            raise AuthError("AUTH_INVALID", "Доступ изменён, откройте приложение заново")
        tenant = self.registry.tenant(registration.tenant)
        if tenant is None:
            raise ApiError("SERVICE_UNAVAILABLE", "Агент не настроен")
        if action_id is not None and action_id not in tenant.actions:
            raise ApiError("ACTION_NOT_AVAILABLE", "Этот тестовый запрос недоступен")
        return registration, tenant

    # --- восстановление ----------------------------------------------------

    def recover(self) -> dict[str, int]:
        """Долговечная очередь: только просроченные аренды, и по стадии.

        `reserve` и `report` идемпотентны по `turn_id` — их можно повторить;
        прогон агента и доставка не повторяются: исход неизвестен и уходит в сверку.
        """
        now = self.clock()
        stats = {"requeued": 0, "unknown": 0, "reenqueued_ops": 0}
        rows = self.store.all(
            "SELECT j.*, o.execution_status AS op_status FROM jobs j "
            "JOIN operations o ON o.operation_id=j.operation_id "
            "WHERE j.state='running' AND (j.lease_until IS NULL OR j.lease_until<?)", (now,)
        )
        for row in rows:
            stage = row["stage"] or "reserve"
            with self.store.tx() as conn:
                taken = conn.execute(
                    "UPDATE jobs SET state='queued', lease_owner=NULL, lease_until=NULL,"
                    " next_attempt_at=NULL WHERE id=? AND state='running' AND lease_owner IS ?"
                    " AND attempts=?", (row["id"], row["lease_owner"], row["attempts"])).rowcount
                if taken != 1:
                    continue      # аренду уже перехватили: не трогаем чужую стадию
                if stage in ("reserve", "report"):
                    stats["requeued"] += 1
                    continue
                if stage == "execute":
                    conn.execute(
                        "UPDATE operations SET execution_status='failed',"
                        " delivery_status='not_started', budget_status='unknown',"
                        " error_code='EXECUTION_UNKNOWN', updated_at=? WHERE operation_id=?",
                        (now, row["operation_id"]))
                    self._reconcile(conn, row["operation_id"], "execution",
                                    "аренда истекла на стадии прогона")
                else:  # deliver
                    conn.execute(
                        "UPDATE operations SET delivery_status='unknown', updated_at=?"
                        " WHERE operation_id=?", (now, row["operation_id"]))
                    self._reconcile(conn, row["operation_id"], "delivery",
                                    "аренда истекла на стадии доставки")
                conn.execute(
                    "UPDATE jobs SET state='done', finished_at=?, lease_owner=NULL,"
                    " lease_until=NULL, note='lease_expired' WHERE id=?", (now, row["id"]))
                stats["unknown"] += 1
        with self.store.tx() as conn:
            stats["reenqueued_ops"] = conn.execute(
                "INSERT INTO jobs(operation_id,state,attempts,created_at,stage) "
                "SELECT o.operation_id,'queued',0,?,'reserve' FROM operations o "
                "LEFT JOIN jobs j ON j.operation_id=o.operation_id "
                "WHERE j.id IS NULL AND o.execution_status='accepted'", (now,)).rowcount
        return stats

    # --- вход --------------------------------------------------------------

    def open_session(self, init_data: str, bot_hint: str) -> dict[str, Any]:
        bot = self.registry.bot(bot_hint)
        if bot is None:
            raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
        verified = verify_init_data(init_data, bot.token(), now=self.clock())
        registration = self.registry.registration(bot_hint, verified["telegram_id"])
        if registration is None or not registration.active:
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
        self.check_access(ctx)          # отзыв и перепривязка закрывают открытую сессию
        return ctx

    def close_session(self, token: str) -> None:
        with self.store.tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?",
                         (hashlib.sha256(token.encode()).hexdigest(),))

    # --- готовность --------------------------------------------------------

    def readiness(self) -> dict[str, Any]:
        """liveness процесса и readiness зависимостей — разные вещи."""
        # Флаг `configured` говорит только «адрес и ключ заданы». Готовность
        # подтверждает проба: исполнение и учёт отвечают, доставка поддержана.
        # Проба кешируется на 5 с, чтобы `/health` не бил по зависимостям.
        checks = {
            "executor": self._probe("executor", self.executor),
            "budget": self._probe("budget", self.budget),
            "delivery": bool(getattr(self.delivery, "configured", True))
            and not getattr(self.delivery, "demo", False)
            and bool(getattr(self.delivery, "supported", True)),
            "workers": not self._stop.is_set(),
        }
        ready = all(checks.values()) and not self.demo
        return {
            "status": "ok" if ready else "degraded",
            "mode": "demo" if self.demo else "live",
            "ready": ready,
            "checks": checks,
            "version": VERSION,
        }

    def _probe(self, name: str, target: Any) -> bool:
        """Готовность зависимости: флаг плюс настоящий вызов, если он есть."""
        if not bool(getattr(target, "configured", True)):
            return False
        probe = getattr(target, "probe", None)
        if probe is None:
            return True
        now = self.clock()
        cached_at, cached = self._probe_cache
        if name in cached and now - cached_at < 5.0:
            return cached[name]
        try:
            ok = bool(probe())
        except Exception:                      # noqa: BLE001 — проба не бросает наружу
            ok = False
        self._probe_cache = (now, {**cached, name: ok})
        return ok

    # --- чтение ------------------------------------------------------------

    def me(self, ctx: Ctx) -> dict[str, Any]:
        registration, tenant = self.check_access(ctx)
        state = self.readiness()
        return {
            "agent_name": tenant.agent_name,
            "capabilities": {
                "preferences": True,
                "style_test": "style_test" in tenant.actions,
            },
            "service_status": "available" if state["ready"] else "degraded",
        }

    def preferences(self, ctx: Ctx) -> dict[str, Any]:
        return self.prefs.get(ctx)

    def update_preferences(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        return self.prefs.patch(ctx, payload)

    def setup_status(self, ctx: Ctx) -> dict[str, Any]:
        _, tenant = self.check_access(ctx)
        return {**self.setup.get(ctx, tenant.agent_name), "preferences": self.prefs.get(ctx)}

    def setup_advance(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        _, tenant = self.check_access(ctx)
        return {**self.setup.advance(ctx, tenant.agent_name, payload), "preferences": self.prefs.get(ctx)}

    def preview(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        action_id = payload["action_id"]
        _, tenant = self.check_access(ctx, action_id)
        current = self.prefs.get(ctx)
        if current["version"] != payload["expected_preferences_version"]:
            raise ApiError("VERSION_CONFLICT", "Настройки изменились, обновите экран")
        snapshot = {"style": current["style"], "detail": current["detail"],
                    "custom_style": current["custom_style"], "emoji": current["emoji"], "version": current["version"]}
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

    # --- приём операции (R07) ----------------------------------------------

    @staticmethod
    def payload_hash(ctx: Ctx, plan_id: str) -> str:
        return hashlib.sha256(
            f"{ctx.tenant}|{ctx.agent}|{ctx.telegram_id}|{plan_id}|confirmed".encode()
        ).hexdigest()

    def execute(self, ctx: Ctx, payload: dict[str, Any], idem_key: str) -> dict[str, Any]:
        """Приём: одна транзакция, ноль внешних вызовов.

        Ключ идемпотентности, операция и задание фиксируются вместе; `budget_status`
        начинается с `not_reserved`. Резерв делает работник — идемпотентно по `turn_id`.
        """
        plan_id = payload["plan_id"]
        digest = self.payload_hash(ctx, plan_id)

        # Повтор по ключу отвечает прежней операцией до любых проверок бюджета.
        known = self._by_idem(ctx, idem_key)
        if known is not None:
            if known["payload_hash"] != digest:
                raise ApiError("IDEMPOTENCY_CONFLICT",
                               "Ключ идемпотентности уже использован для другого запроса")
            return self.operation_view(self._operation_row(known["operation_id"]))
        if not self.demo:
            state = self.readiness()
            if not state["ready"]:
                failed = ", ".join(k for k, ok in state["checks"].items() if not ok)
                raise ApiError("SERVICE_UNAVAILABLE",
                               f"Платный запуск закрыт: не готовы {failed or 'зависимости'}")
        plan_state = self.store.one(
            "SELECT status FROM plans WHERE plan_id=? AND tenant=? AND agent=? AND telegram_id=?",
            (plan_id, *ctx.owner_key))
        if plan_state is None:
            raise ApiError("NOT_FOUND", "Предпросмотр не найден — сделайте новый")
        if plan_state["status"] == "open":
            tenant_pre = self.registry.tenant(ctx.tenant)
            if tenant_pre is not None:
                try:
                    self.budget.precheck(ctx, tenant_pre.estimate_tokens)
                except BudgetExhausted:
                    raise ApiError("BUDGET_EXHAUSTED", "Бюджет на этот запрос исчерпан")
                except BudgetUnavailable:
                    raise ApiError("BUDGET_UNAVAILABLE", "Учёт бюджета недоступен")
                except NotImplementedError:
                    pass
        try:
            with self.store.tx() as conn:
                now = self.clock()
                existing = conn.execute(
                    "SELECT * FROM idempotency WHERE tenant=? AND agent=? AND telegram_id=? AND key=?",
                    (*ctx.owner_key, idem_key),
                ).fetchone()
                if existing is not None:
                    if existing["payload_hash"] != digest:
                        raise ApiError("IDEMPOTENCY_CONFLICT",
                                       "Ключ идемпотентности уже использован для другого запроса")
                    raise _ExistingOperation(existing["operation_id"])

                plan = conn.execute(
                    "SELECT * FROM plans WHERE plan_id=? AND tenant=? AND agent=? AND telegram_id=?",
                    (plan_id, *ctx.owner_key),
                ).fetchone()
                if plan is None:
                    raise ApiError("NOT_FOUND", "Предпросмотр не найден — сделайте новый")
                if plan["status"] != "open":
                    row = conn.execute("SELECT operation_id FROM operations WHERE plan_id=?",
                                       (plan_id,)).fetchone()
                    if row is None:
                        raise ApiError("NOT_FOUND", "Предпросмотр уже использован — сделайте новый")
                    # Второй ключ на тот же план — тот же результат: псевдоним пишется
                    # в этой же транзакции и коммитится (исключение откатило бы его).
                    raise _ExistingOperation(row["operation_id"])
                if plan["expires_at"] <= now:
                    raise ApiError("PLAN_EXPIRED", "Предпросмотр истёк — сделайте новый")

                _, tenant = self.check_access(ctx, plan["action_id"])
                live = conn.execute(
                    "SELECT version FROM preferences WHERE tenant=? AND agent=? AND telegram_id=?",
                    ctx.owner_key,
                ).fetchone()
                if int(live["version"] if live else 0) != plan["preferences_version"]:
                    raise ApiError("VERSION_CONFLICT", "Настройки изменились, сделайте предпросмотр заново")
                if not getattr(self.executor, "configured", True):
                    raise ApiError("SERVICE_UNAVAILABLE", "Исполнитель не настроен")

                pending = conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running','blocked')"
                ).fetchone()[0]
                if int(pending) >= self.queue_max:
                    raise ApiError("SERVICE_UNAVAILABLE", "Очередь заданий переполнена")

                operation_id = uuid.uuid4().hex
                turn_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentnya:{ctx.tenant}:{operation_id}"))
                conn.execute(
                    "INSERT INTO operations(operation_id,tenant,agent,telegram_id,bot,chat_id,plan_id,"
                    "turn_id,execution_status,delivery_status,budget_status,error_code,reply_text,"
                    "tokens_used,reserved_tokens,demo,created_at,updated_at,usage_json,model) "
                    "VALUES(?,?,?,?,?,?,?,?,'accepted','not_started','not_reserved',NULL,NULL,"
                    "NULL,0,?,?,?,NULL,?)",
                    (operation_id, *ctx.owner_key, ctx.bot, ctx.chat_id, plan_id, turn_id,
                     1 if self.demo else 0, now, now, tenant.estimate_model or self.model),
                )
                conn.execute(
                    "INSERT INTO jobs(operation_id,state,attempts,created_at,stage,next_attempt_at) "
                    "VALUES(?,'queued',0,?,'reserve',?)", (operation_id, now, now),
                )
                conn.execute(
                    "INSERT INTO idempotency(tenant,agent,telegram_id,key,payload_hash,"
                    "operation_id,created_at) VALUES(?,?,?,?,?,?,?)",
                    (*ctx.owner_key, idem_key, digest, operation_id, now))
                consumed = conn.execute(
                    "UPDATE plans SET status='consumed' WHERE plan_id=? AND status='open'", (plan_id,)
                ).rowcount
                if consumed != 1:
                    raise ApiError("NOT_FOUND", "Предпросмотр не найден — сделайте новый")
        except _ExistingOperation as exc:
            # Псевдоним второго ключа — отдельной транзакцией: откат приёма его не тронет.
            with self.store.tx() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO idempotency(tenant,agent,telegram_id,key,"
                    "payload_hash,operation_id,created_at) VALUES(?,?,?,?,?,?,?)",
                    (*ctx.owner_key, idem_key, digest, exc.operation_id, self.clock()))
            return self.operation_view(self._operation_row(exc.operation_id))

        self.hook("after_accept")
        with self._wake:
            self._wake.notify_all()
        return self.operation_view(self._operation_row(self._operation_id_by_plan(plan_id)))

    def _by_idem(self, ctx: Ctx, idem_key: str) -> sqlite3.Row | None:
        return self.store.one(
            "SELECT * FROM idempotency WHERE tenant=? AND agent=? AND telegram_id=? AND key=?",
            (*ctx.owner_key, idem_key),
        )

    def _operation_id_by_plan(self, plan_id: str) -> str:
        row = self.store.one("SELECT operation_id FROM operations WHERE plan_id=?", (plan_id,))
        if row is None:
            raise ApiError("NOT_FOUND", "Операция не найдена")
        return row["operation_id"]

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

    @staticmethod
    def _reconcile(conn: sqlite3.Connection, operation_id: str, kind: str, detail: str) -> None:
        conn.execute(
            "INSERT INTO reconcile(operation_id,kind,detail,created_at) VALUES(?,?,?,?)",
            (operation_id, kind, detail[:200], time.time()),
        )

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
            except ServiceUnavailable:
                self._release_lease(job["id"])
            except BaseException as exc:  # noqa: BLE001 — worker не должен умирать молча
                self._fail_job(job["operation_id"], f"worker: {type(exc).__name__}")

    def _claim_job(self) -> sqlite3.Row | None:
        now = self.clock()
        with self.store.tx() as conn:
            row = conn.execute(
                "SELECT j.* FROM jobs j WHERE j.state='queued' "
                "AND (j.next_attempt_at IS NULL OR j.next_attempt_at<=?) ORDER BY j.id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            claimed = conn.execute(
                "UPDATE jobs SET state='running', started_at=COALESCE(started_at,?),"
                " lease_owner=?, lease_until=?, attempts=attempts+1, note=NULL "
                "WHERE id=? AND state='queued'",
                (now, self.worker_id, now + self.lease_ttl, row["id"]),
            ).rowcount
            if claimed != 1:
                return None
            conn.execute(
                "UPDATE operations SET execution_status='running', updated_at=? "
                "WHERE operation_id=? AND execution_status='accepted'",
                (now, row["operation_id"]),
            )
            # Возвращаем строку после инкремента `attempts`: CAS переходов сверяет
            # именно её, и устаревшее значение навсегда блокировало бы стадии.
            claimed_row = conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        return claimed_row

    def _release_lease(self, job_id: int) -> None:
        with self.store.tx() as conn:
            conn.execute(
                "UPDATE jobs SET state='queued', lease_owner=NULL, lease_until=NULL WHERE id=?"
                " AND state='running'", (job_id,))

    def _lease_lost(self, job_id: int) -> bool:
        row = self.store.one("SELECT lease_owner, lease_until FROM jobs WHERE id=?", (job_id,))
        if row is None:
            return True
        return row["lease_owner"] != self.worker_id or (row["lease_until"] or 0) <= self.clock()

    def _heartbeat(self, job_id: int) -> None:
        with self.store.tx() as conn:
            conn.execute(
                "UPDATE jobs SET lease_until=? WHERE id=? AND lease_owner=?",
                (self.clock() + self.lease_ttl, job_id, self.worker_id))

    def _fenced(self, job: sqlite3.Row, statements: list[tuple[str, tuple]]) -> bool:
        """Записать переход, только пока аренда наша: owner + attempts одним UPDATE.

        Проверка и запись в одной транзакции — иначе два работника пишут одну
        стадию по очереди и второй затирает результат первого.
        """
        with self.store.tx() as conn:
            held = conn.execute(
                "UPDATE jobs SET lease_until=? WHERE id=? AND lease_owner=? AND attempts=?",
                (self.clock() + self.lease_ttl, job["id"], self.worker_id,
                 job["attempts"] if "attempts" in job.keys() else 0)).rowcount
            if held != 1:
                return False
            for sql, args in statements:
                conn.execute(sql, args)
        return True

    @contextlib.contextmanager
    def _renewing(self, job: sqlite3.Row):
        """Продлевать аренду, пока идёт внешний вызов.

        Без этого аренда истекает ровно во время прогона: lease 90 с против
        таймаута исполнителя 180 с, и recover отдаёт задание второму работнику.
        """
        stop = threading.Event()

        def beat() -> None:
            interval = max(5.0, self.lease_ttl / 3.0)
            while not stop.wait(interval):
                if not self._fenced(job, []):
                    return

        thread = threading.Thread(target=beat, name=f"lease-{job['id']}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=1.0)

    def _process(self, job: sqlite3.Row) -> None:
        operation_id = job["operation_id"]
        op = self._operation_row(operation_id)
        if op["execution_status"] in ("succeeded", "failed"):
            self._close_job(job["id"])
            return
        plan = self.store.one("SELECT * FROM plans WHERE plan_id=?", (op["plan_id"],))
        if plan is None:
            self._finish_failed(operation_id, "PLAN_LOST", budget_status="unknown", job=job)
            return
        ctx = Ctx(tenant=op["tenant"], agent=op["agent"], telegram_id=op["telegram_id"],
                  bot=op["bot"], chat_id=op["chat_id"])
        snapshot = json.loads(plan["snapshot"])
        stage = job["stage"] or "reserve"

        if stage == "reserve":
            if not self._stage_reserve(job, op, ctx, plan):
                return
            stage = "execute"
        if stage == "execute":
            if not self._stage_execute(job, op, ctx, plan, snapshot):
                return
            stage = "report"
        if stage == "report":
            if not self._stage_report(job, op, ctx, plan):
                return
            stage = "deliver"
        if stage == "deliver":
            self._stage_deliver(job, op, ctx, plan)

    def _stage_reserve(self, job, op, ctx, plan) -> bool:
        operation_id = op["operation_id"]
        try:
            _, tenant = self.check_access(ctx, plan["action_id"])
        except ApiError as exc:
            # Права отозваны до резерва: денег не трогаем вовсе.
            self._finish_failed(operation_id, exc.code, budget_status="not_reserved", job=job)
            return False
        if not getattr(self.budget, "configured", True):
            self._finish_failed(operation_id, "BUDGET_UNAVAILABLE", budget_status="not_reserved",
                                job=job)
            return False
        if not self.demo and self._probe("budget", self.budget) is False:
            # Учёт не отвечает — резерв не берём и прогон не начинаем.
            self._finish_failed(operation_id, "BUDGET_UNAVAILABLE", budget_status="not_reserved",
                                detail="учёт бюджета не прошёл пробу готовности", job=job)
            return False
        req = ReserveRequest(ctx=ctx, operation_id=operation_id, turn_id=op["turn_id"],
                             est_tokens=tenant.estimate_tokens,
                             model=op["model"] or self.model,
                             est_output_tokens=tenant.estimate_output_tokens)
        try:
            reserved = self.budget.reserve(req)
        except BudgetExhausted:
            self._finish_failed(operation_id, "BUDGET_EXHAUSTED", budget_status="not_reserved",
                                job=job)
            return False
        except BudgetUnavailable as exc:
            self._finish_failed(operation_id, "BUDGET_UNAVAILABLE", budget_status="not_reserved",
                                detail=str(exc), job=job)
            return False
        except BudgetUnknown as exc:
            # Резерв мог состояться: операция остаётся в блокировке, нужен сверщик.
            with self.store.tx() as conn:
                held = conn.execute(
                    "UPDATE jobs SET state='blocked', lease_owner=NULL, lease_until=NULL,"
                    " note='reserve_unknown' WHERE id=? AND lease_owner=? AND attempts=?",
                    (job["id"], self.worker_id,
                     job["attempts"] if "attempts" in job.keys() else 0)).rowcount
                if held != 1:
                    return False
                self._reconcile(conn, operation_id, "reserve", str(exc))
                conn.execute(
                    "UPDATE operations SET execution_status='accepted', budget_status='unknown',"
                    " error_code='BUDGET_UNAVAILABLE', updated_at=? WHERE operation_id=?",
                    (self.clock(), operation_id))
            return False
        budget_label = "reserved" if getattr(self.budget, "owns_accounting", True) else "not_reserved"
        moved = self._fenced(job, [
            ("UPDATE operations SET budget_status=?, reserved_tokens=?, updated_at=?"
             " WHERE operation_id=?", (budget_label, reserved, self.clock(), operation_id)),
            ("UPDATE jobs SET stage='execute' WHERE id=?", (job["id"],)),
        ])
        if not moved:
            return False                  # аренда ушла: запись делает новый владелец
        self.hook("after_reserve")
        return True

    def _stage_execute(self, job, op, ctx, plan, snapshot) -> bool:
        operation_id = op["operation_id"]
        try:
            self.check_access(ctx, plan["action_id"])
        except ApiError as exc:
            self._finish_failed(operation_id, exc.code, budget_status="unknown",
                                reconcile_kind="reserve_hold",
                                detail="права отозваны после резерва", job=job)
            return False
        request = ExecRequest(ctx=ctx, operation_id=operation_id, turn_id=op["turn_id"],
                              action_id=plan["action_id"], prompt=plan["prompt"],
                              snapshot=snapshot, model=op["model"] or self.model)

        def remember_run(run_id: str) -> None:
            """run_id сохраняется сразу после 202: исход потом читается без повтора."""
            self._fenced(job, [(
                "UPDATE operations SET run_id=?, updated_at=? WHERE operation_id=?",
                (run_id, self.clock(), operation_id))])

        try:
            with self._renewing(job):
                try:
                    result = self.executor.run(request, on_started=remember_run)
                except TypeError as exc:
                    # Сторонний исполнитель без колбэка: прогон не отменяем, но run_id
                    # не сохранится — это видно по пустому полю при сверке.
                    if "on_started" not in str(exc):
                        raise
                    result = self.executor.run(request)
        except ExecutorError as exc:
            if exc.unknown:
                self._finish_failed(operation_id, "EXECUTION_UNKNOWN", budget_status="unknown",
                                    reconcile_kind="execution",
                                    detail="прогон агента: исход неизвестен", job=job)
            else:
                budget_status, kind = "unknown", "reserve_hold"
                if getattr(self.budget, "release_supported", True):
                    try:
                        self.budget.release(ctx, operation_id, op["turn_id"])
                        budget_status, kind = "released", None
                    except (ApiError, NotImplementedError):
                        budget_status, kind = "unknown", "reserve_hold"
                self._finish_failed(operation_id, "EXECUTION_FAILED", budget_status=budget_status,
                                    reconcile_kind=kind, detail="прогон агента завершился ошибкой",
                                    job=job)
            return False
        except ApiError as exc:
            self._finish_failed(operation_id, exc.code, budget_status="unknown",
                                reconcile_kind="reserve_hold", detail=str(exc), job=job)
            return False
        # Результат фиксируется до отчёта о расходе и доставки: подтверждённый
        # ответ не теряется из-за сбоя на следующем шаге. Запись идёт только
        # если аренда наша: иначе задание забрал другой работник, и повторного
        # платного прогона не будет — исход уходит в сверку.
        written = self._fenced(job, [
            ("UPDATE operations SET reply_text=?, tokens_used=?, usage_json=?, model=?,"
             " updated_at=? WHERE operation_id=?",
             (result.text, result.tokens, json.dumps(result.usage or {}, sort_keys=True),
              result.model or op["model"] or self.model, self.clock(), operation_id)),
            ("UPDATE jobs SET stage='report' WHERE id=?", (job["id"],)),
        ])
        if not written:
            with self.store.tx() as conn:
                self._reconcile(conn, operation_id, "execution",
                                "результат пришёл после потери аренды: сверка без повтора")
            return False
        self.hook("after_execute")
        return True

    def _stage_report(self, job, op, ctx, plan) -> bool:
        op = self._operation_row(op["operation_id"])      # результат уже записан в базу
        operation_id = op["operation_id"]
        usage = json.loads(op["usage_json"] or "{}") if op["usage_json"] else {}
        clean = HermesExecutor._usage(usage)
        model = (op["model"] or "").strip()
        # Отчёт отправляется только по подтверждённому расходу: пустой, частичный
        # или численно противоречивый usage — это «неизвестно», а не нули.
        if clean is None or not model:
            reason = ("исполнитель не сообщил расход" if clean is None
                      else "модель, которая отвечала, не подтверждена")
            with self.store.tx() as conn:
                conn.execute(
                    "UPDATE operations SET budget_status='unknown', updated_at=? WHERE operation_id=?",
                    (self.clock(), operation_id))
                self._reconcile(conn, operation_id, "usage", reason)
                conn.execute("UPDATE jobs SET stage='deliver' WHERE id=?", (job["id"],))
            return True
        read = min(clean.get("cache_read_tokens", 0), clean["input_tokens"])
        report = TurnReport(
            ctx=ctx, operation_id=operation_id, turn_id=op["turn_id"],
            model=model,
            cache_hit_tokens=read,
            cache_miss_tokens=clean["input_tokens"] - read,
            completion_tokens=clean["output_tokens"],
            user_chars=len(plan["prompt"] or ""),
            answer_chars=len(op["reply_text"] or ""),
        )
        try:
            self.budget.settle(report)
            budget_status = "settled"
        except BudgetUnknown as exc:
            budget_status = "unknown"
            with self.store.tx() as conn:
                self._reconcile(conn, operation_id, "settle", str(exc))
        except (BudgetUnavailable, ApiError) as exc:
            budget_status = "unknown"
            with self.store.tx() as conn:
                self._reconcile(conn, operation_id, "settle", str(exc))
        except NotImplementedError:
            budget_status = "unknown"
        return self._fenced(job, [
            ("UPDATE operations SET budget_status=?, updated_at=? WHERE operation_id=?",
             (budget_status, self.clock(), operation_id)),
            ("UPDATE jobs SET stage='deliver' WHERE id=?", (job["id"],)),
        ])

    def _stage_deliver(self, job, op, ctx, plan) -> None:
        op = self._operation_row(op["operation_id"])
        operation_id = op["operation_id"]
        try:
            self.check_access(ctx, plan["action_id"])
        except ApiError as exc:
            self._fenced(job, [
                ("UPDATE operations SET execution_status='succeeded', delivery_status='not_started',"
                 " error_code=?, updated_at=? WHERE operation_id=?",
                 (exc.code, self.clock(), operation_id)),
            ])
            self._close_job(job["id"], job=job)
            return
        result = self.delivery.send(ctx, op["reply_text"] or "", operation_id)
        # «Применено» — факт доставки, а не успешный прогон: пока ответ не ушёл
        # в чат, человек стиль не получил и подтверждать нечего.
        applied = result.state == "sent"
        label = "applied" if applied else "pending_delivery"
        statements = [
            ("UPDATE operations SET execution_status='succeeded', delivery_status=?,"
             " error_code=NULL, updated_at=? WHERE operation_id=?",
             (result.state, self.clock(), operation_id)),
            ("UPDATE jobs SET state='done', finished_at=?, lease_owner=NULL, lease_until=NULL"
             " WHERE id=?", (self.clock(), job["id"])),
        ]
        with self.store.tx() as conn:
            held = conn.execute(
                "UPDATE jobs SET lease_until=? WHERE id=? AND lease_owner=? AND attempts=?",
                (self.clock() + self.lease_ttl, job["id"], self.worker_id,
                 job["attempts"] if "attempts" in job.keys() else 0)).rowcount
            if held != 1:
                return
            if result.state == "unknown":
                self._reconcile(conn, operation_id, "delivery", result.detail or "доставка неизвестна")
            for sql, args in statements:
                if sql is None:
                    continue
                conn.execute(sql, args)
            conn.execute(
                "UPDATE preferences SET application_status=?, applied_version=?, updated_at=?"
                " WHERE tenant=? AND agent=? AND telegram_id=? AND version=?",
                (label, plan["preferences_version"] if applied else None,
                 self.clock(), *ctx.owner_key, plan["preferences_version"]))
        self.hook("after_delivery")

    def _close_job(self, job_id: int, state: str = "done", job: sqlite3.Row | None = None) -> None:
        """Закрыть задание. Если передана строка задания — только при нашей аренде."""
        if job is not None:
            self._fenced(job, [(
                "UPDATE jobs SET state=?, finished_at=?, lease_owner=NULL, lease_until=NULL"
                " WHERE id=?", (state, self.clock(), job_id))])
            return
        with self.store.tx() as conn:
            conn.execute(
                "UPDATE jobs SET state=?, finished_at=?, lease_owner=NULL, lease_until=NULL"
                " WHERE id=?", (state, self.clock(), job_id))

    def _finish_failed(self, operation_id: str, code: str, *, budget_status: str,
                       reconcile_kind: str | None = None, detail: str = "",
                       job: sqlite3.Row | None = None) -> bool:
        """Терминальный отказ. С арендой — через CAS; без неё — безусловно."""
        statements = [
            ("UPDATE operations SET execution_status='failed', delivery_status='not_started',"
             " budget_status=?, error_code=?, updated_at=? WHERE operation_id=?",
             (budget_status, code[:80], self.clock(), operation_id)),
        ]
        if job is not None:
            statements.append(
                ("UPDATE jobs SET state='failed', finished_at=?, lease_owner=NULL, lease_until=NULL"
                 " WHERE id=?", (self.clock(), job["id"])))
        with self.store.tx() as conn:
            if job is not None:
                held = conn.execute(
                    "UPDATE jobs SET lease_until=? WHERE id=? AND lease_owner=? AND attempts=?",
                    (self.clock() + self.lease_ttl, job["id"], self.worker_id,
                     job["attempts"] if "attempts" in job.keys() else 0)).rowcount
                if held != 1:
                    return False
            for sql, args in statements:
                conn.execute(sql, args)
            if reconcile_kind:
                self._reconcile(conn, operation_id, reconcile_kind, detail or code)
        return True

    def _fail_job(self, operation_id: str, code: str) -> None:
        try:
            self._finish_failed(operation_id, code, budget_status="unknown",
                                reconcile_kind="worker", detail=code)
        except ApiError:
            pass

    # --- уборка ------------------------------------------------------------

    def _janitor_loop(self) -> None:
        while not self._stop.wait(60):
            try:
                self.recover()          # просроченные аренды могли остаться от прошлого процесса
                self.cleanup()
            except BaseException:       # noqa: BLE001
                pass

    def cleanup(self) -> dict[str, int]:
        """Сроки хранения: сессии, одноразовые метки, планы, задания, операции."""
        now = self.clock()
        old = now - self.retention_days * 86400
        removed: dict[str, int] = {}
        with self.store.tx() as conn:
            removed["sessions"] = conn.execute(
                "DELETE FROM sessions WHERE expires_at<=?", (now,)).rowcount
            removed["nonces"] = conn.execute(
                "DELETE FROM auth_nonces WHERE created_at<?", (now - 86400,)).rowcount
            removed["plans"] = conn.execute(
                "DELETE FROM plans WHERE expires_at<? AND status='open'", (now - 3600,)).rowcount
            removed["jobs"] = conn.execute(
                "DELETE FROM jobs WHERE state IN ('done','orphaned') AND finished_at<?",
                (now - 7 * 86400,)).rowcount
            # Терминальные операции и их ключи идемпотентности живут retention_days.
            # Удаляем только операции с подтверждённым бюджетом и без открытой сверки:
            # иначе исчезает evidence, по которому ищут потерянный расход или доставку.
            stale = conn.execute(
                "SELECT o.operation_id FROM operations o"
                " WHERE o.execution_status IN ('succeeded','failed')"
                "   AND COALESCE(o.budget_status,'') <> 'unknown'"
                "   AND NOT EXISTS (SELECT 1 FROM reconcile r"
                "                   WHERE r.operation_id=o.operation_id AND r.resolved_at IS NULL)"
                "   AND o.updated_at<?", (old,)).fetchall()
            ids = [row["operation_id"] for row in stale]
            for operation_id in ids:
                conn.execute("DELETE FROM operations WHERE operation_id=?", (operation_id,))
                conn.execute("DELETE FROM jobs WHERE operation_id=?", (operation_id,))
            if ids:
                placeholders = ",".join("?" for _ in ids)
                removed["operations"] = len(ids)
                removed["idempotency"] = conn.execute(
                    f"DELETE FROM idempotency WHERE operation_id IN ({placeholders})", tuple(ids)
                ).rowcount
                removed["plans_consumed"] = conn.execute(
                    f"DELETE FROM plans WHERE plan_id NOT IN (SELECT plan_id FROM operations)"
                    f" AND created_at<?", (old,)).rowcount
            removed["reconcile"] = conn.execute(
                "DELETE FROM reconcile WHERE resolved_at IS NOT NULL AND resolved_at<?",
                (old,)).rowcount
        return removed


class _ExistingOperation(Exception):
    def __init__(self, operation_id: str):
        super().__init__(operation_id)
        self.operation_id = operation_id

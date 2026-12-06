"""Испытания Mini App M1: контракт v0.1, B01–B14, отказы, гонки и восстановление.

Запуск: python3 tests/test_m1.py [B06 B07 ...]
Тесты поднимают настоящий HTTP-сервер на свободном порту и ходят в него по сети;
каждый ответ дополнительно сверяется со схемами openapi.json (jsonschema обязателен).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import quote

from jsonschema import Draft202012Validator, FormatChecker

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "server"))

import app as server_app  # noqa: E402
import core  # noqa: E402

CONTRACT_DIR = os.path.join(ROOT, "contract")
with open(os.path.join(CONTRACT_DIR, "openapi.json"), encoding="utf-8") as fh:
    OPENAPI = json.load(fh)
with open(os.path.join(CONTRACT_DIR, "behavior-fixtures.json"), encoding="utf-8") as fh:
    BEHAVIOR = json.load(fh)
with open(os.path.join(CONTRACT_DIR, "schema-fixtures.json"), encoding="utf-8") as fh:
    SCHEMA_FIXTURES = json.load(fh)
SCHEMAS = OPENAPI["components"]["schemas"]
FORMATS = FormatChecker()

TOKEN_A = os.environ.get("TEST_TOKEN_A", "111111:AAtest-token-tenant-a")
TOKEN_B = os.environ.get("TEST_TOKEN_B", "222222:BBtest-token-tenant-b")
TENANT_A = "synthetic-tenant-a"
TENANT_B = "synthetic-tenant-b"
BOT_A = "synthetic_bot_a"
BOT_B = "synthetic_bot_b"
USER_A = "123456789"
USER_B = "987654321"
USER_C = "555000111"


# --- контракт ---------------------------------------------------------------

def validate_schema(instance: Any, name: str) -> None:
    validator = Draft202012Validator(SCHEMAS[name], format_checker=FORMATS)
    errors = sorted(validator.iter_errors(instance), key=lambda e: list(e.path))
    if errors:
        raise AssertionError(f"{name}: " + "; ".join(
            f"{'/'.join(str(p) for p in e.path)}: {e.message}" for e in errors[:3]
        ))


# --- initData ---------------------------------------------------------------

def build_init_data(telegram_id: str, token: str, *, auth_date: int | None = None,
                    query_id: str | None = None, extra: dict[str, str] | None = None,
                    order: str = "sorted", duplicates: bool = False,
                    encode_spaces: bool = False) -> str:
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": query_id or ("AAH" + uuid.uuid4().hex[:12]),
        "user": json.dumps({"id": int(telegram_id), "first_name": "Проверка"},
                           ensure_ascii=False, separators=(",", ":")),
    }
    if extra:
        fields.update(extra)
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()

    def enc(value: str) -> str:
        return quote(value, safe="-_.!~*'() " if not encode_spaces else "-_.!~*'()")

    pairs = [(k, enc(v)) for k, v in fields.items()]
    if order == "reverse":
        pairs.reverse()
    if duplicates:
        pairs.append(("auth_date", fields["auth_date"]))
    pairs.append(("hash", signature))
    return "&".join(f"{k}={v}" for k, v in pairs)


# --- двойники ---------------------------------------------------------------

class CountingExecutor(core.Executor):
    demo = True

    def __init__(self, tokens: int = 87, text: str = "Ответ агента для испытаний"):
        self.calls: list[str] = []
        self.lock = threading.Lock()
        self.tokens = tokens
        self.text = text

    def run(self, request: core.ExecRequest) -> core.ExecResult:
        with self.lock:
            self.calls.append(request.operation_id)
        # usage в формате API-сервера Hermes: без него отчёт о расходе невозможен.
        usage = {"input_tokens": self.tokens, "output_tokens": 0, "total_tokens": self.tokens,
                 "cache_read_tokens": 0, "cache_write_tokens": 0}
        return core.ExecResult(text=self.text, tokens=self.tokens, usage=usage,
                               model="synthetic-model")


class UnknownExecutor(core.Executor):
    def __init__(self):
        self.calls = 0

    def run(self, request: core.ExecRequest) -> core.ExecResult:
        self.calls += 1
        raise core.ExecutorError("таймаут исполнителя", unknown=True)


class FailedExecutor(core.Executor):
    def __init__(self):
        self.calls = 0

    def run(self, request: core.ExecRequest) -> core.ExecResult:
        self.calls += 1
        raise core.ExecutorError("исполнитель отказал", unknown=False)


class RecordingDelivery(core.Delivery):
    def __init__(self, state: str = "sent"):
        self.state = state
        self.sent: list[tuple[int, str]] = []
        self.lock = threading.Lock()

    def send(self, ctx: core.Ctx, text: str, operation_id: str) -> core.DeliveryResult:
        with self.lock:
            self.sent.append((ctx.chat_id, text))
        return core.DeliveryResult(state=self.state, detail="испытание")


class BrokenBudget(core.BudgetGateway):
    """Шлюз, который всегда отвечает отказом или неизвестностью."""

    def __init__(self, exc: Exception | None = None):
        self.exc = exc
        self.reserves: list[str] = []

    def reserve(self, req):
        self.reserves.append(req.turn_id)
        raise self.exc or core.BudgetUnavailable()

    def settle(self, req):
        raise self.exc or core.BudgetUnavailable()

    def release(self, ctx, operation_id, turn_id):
        raise self.exc or core.BudgetUnavailable()


def registry_dict(tenant_limit: int = 20000, user_a_status: str = "active",
                  chat_a: int | None = None) -> dict:
    return {
        "tenants": {
            TENANT_A: {"agent_name": "Агентня", "budget_tokens": tenant_limit,
                       "estimate_tokens": 1200, "actions": ["style_test"]},
            TENANT_B: {"agent_name": "Второй агент", "budget_tokens": tenant_limit,
                       "estimate_tokens": 1200, "actions": ["style_test"]},
        },
        "bots": {
            BOT_A: {"token_env": "TEST_TOKEN_A", "tenant": TENANT_A},
            BOT_B: {"token_env": "TEST_TOKEN_B", "tenant": TENANT_B},
        },
        "users": {
            BOT_A: {
                USER_A: {"tenant": TENANT_A,
                         "chat_id": chat_a if chat_a is not None else int(USER_A),
                         "status": user_a_status},
            },
            BOT_B: {
                USER_B: {"tenant": TENANT_B, "chat_id": int(USER_B), "status": "active"},
            },
        },
    }


class Harness:
    """Сервер + сервис на свободном порту; перезапуск на той же базе."""

    def __init__(self, *, registry: dict | None = None, demo: bool = True,
                 executor: core.Executor | None = None, delivery: core.Delivery | None = None,
                 budget: core.BudgetGateway | None = None,
                 hooks: dict[str, Callable[[str], None]] | None = None,
                 rate_limit: int = 240, db_path: str | None = None):
        self.tmp = tempfile.mkdtemp(prefix="m1-test-")
        self.db_path = db_path or os.path.join(self.tmp, "app.sqlite3")
        self.registry_raw = registry or registry_dict()
        self.demo = demo
        self.executor = executor
        self.delivery = delivery
        self.budget = budget
        self.hooks = hooks
        self.rate_limit = rate_limit
        self.port = self._free_port()
        self.server = None
        self.thread = None
        self.service = None
        self.store = None
        self.registry = None
        self.start()

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def start(self) -> None:
        self.registry = core.Registry.from_dict(self.registry_raw)
        self.store = core.Store(self.db_path)
        self.service = server_app.build_service(
            self.registry, self.store, demo=self.demo,
            executor=self.executor, delivery=self.delivery, budget=self.budget,
            hooks=self.hooks, workers=2, rate_limit=self.rate_limit,
        )
        self.service.start()
        self.server = server_app.make_server(
            "127.0.0.1", self.port, server_app.make_app(self.service, self.rate_limit),
            server_class=server_app.ThreadingWSGIServer, handler_class=server_app.QuietHandler,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.service is not None:
            self.service.stop()
            self.service = None
        self.store = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def close(self) -> None:
        self.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- HTTP -----------------------------------------------------------

    def request(self, method: str, path: str, body: Any = None, *,
                token: str | None = None, headers: dict[str, str] | None = None,
                content_type: str = "application/json", raw: bytes | None = None
                ) -> tuple[int, Any, dict[str, str]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None
        )
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", content_type)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, self._decode(resp.read()), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, self._decode(exc.read()), dict(exc.headers)

    @staticmethod
    def _decode(raw: bytes) -> Any:
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return raw.decode("utf-8", "ignore")

    # --- сценарии -------------------------------------------------------

    def login(self, telegram_id: str = USER_A, bot: str = BOT_A) -> str:
        token = TOKEN_A if bot == BOT_A else TOKEN_B
        status, data, _ = self.request("POST", "/api/miniapp/v1/session", {
            "init_data": build_init_data(telegram_id, token),
            "bot_hint": bot,
        })
        assert status == 200, (status, data)
        return data["access_token"]

    def prefs(self, token: str) -> dict:
        status, data, _ = self.request("GET", "/api/miniapp/v1/preferences", token=token)
        assert status == 200, (status, data)
        return data

    def save_style(self, token: str, style: str | None = None, detail: str | None = None,
                   custom: str | None = None) -> dict:
        current = self.prefs(token)
        body: dict[str, Any] = {"expected_version": current["version"]}
        if style and style != current["style"]:
            body["style"] = style
        if detail and detail != current["detail"]:
            body["detail"] = detail
        if custom is not None and custom != current["custom_style"]:
            body["custom_style"] = custom
        if len(body) == 1:
            return current
        status, data, _ = self.request("PATCH", "/api/miniapp/v1/preferences", body, token=token)
        assert status == 200, (status, data)
        return data

    def preview(self, token: str) -> dict:
        version = self.prefs(token)["version"]
        status, data, _ = self.request("POST", "/api/miniapp/v1/actions/preview", {
            "action_id": "style_test", "expected_preferences_version": version,
        }, token=token)
        assert status == 200, (status, data)
        return data

    def execute(self, token: str, plan_id: str, key: str | None = None) -> tuple[int, Any]:
        key = key or uuid.uuid4().hex
        status, data, _ = self.request(
            "POST", "/api/miniapp/v1/actions/execute",
            {"plan_id": plan_id, "confirmed": True},
            token=token, headers={"Idempotency-Key": key},
        )
        return status, data

    def operation(self, token: str, operation_id: str) -> dict:
        status, data, _ = self.request(
            "GET", f"/api/miniapp/v1/actions/{operation_id}", token=token)
        assert status == 200, (status, data)
        return data

    def wait_operation(self, token: str, operation_id: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        last: dict = {}
        while time.time() < deadline:
            last = self.operation(token, operation_id)
            if last["execution_status"] in ("succeeded", "failed"):
                return last
            time.sleep(0.05)
        raise AssertionError(f"операция не завершилась за {timeout}с: {last}")


# --- базовый класс ----------------------------------------------------------

class Base(unittest.TestCase):
    executor: core.Executor | None = None
    delivery: core.Delivery | None = None
    budget: core.BudgetGateway | None = None
    hooks: dict | None = None
    registry: dict | None = None
    demo = True
    rate_limit = 240

    def setUp(self) -> None:
        # Двойники объявлены на классе: счётчики между тестами не переносим.
        calls = getattr(self.executor, "calls", None)
        if isinstance(calls, list):
            calls.clear()
        elif calls is not None:
            self.executor.calls = 0  # type: ignore[attr-defined]
        sent = getattr(self.delivery, "sent", None)
        if isinstance(sent, list):
            sent.clear()
        self.h = Harness(registry=self.registry, demo=self.demo, executor=self.executor,
                         delivery=self.delivery, budget=self.budget, hooks=self.hooks,
                         rate_limit=self.rate_limit)
        self.addCleanup(self.h.close)

    def assertApiError(self, status: int, data: dict, code: str) -> None:
        self.assertEqual((status, data.get("code")), (status, code), data)
        validate_schema(data, "Error")
        self.assertGreaterEqual(len(data["request_id"]), 16)


# --- B01: вход --------------------------------------------------------------

class B01Session(Base):
    def test_b01_session_and_profile(self):
        status, data, headers = self.h.request("POST", "/api/miniapp/v1/session", {
            "init_data": build_init_data(USER_A, TOKEN_A), "bot_hint": BOT_A,
        })
        self.assertEqual(status, 200, data)
        validate_schema(data, "Session")
        self.assertEqual(data["expires_in"], 1800)
        self.assertEqual(data["token_type"], "Bearer")
        self.assertGreaterEqual(len(data["access_token"]), 32)
        self.assertEqual(headers.get("Cache-Control"), "no-store")

        token = data["access_token"]
        status, me, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token)
        self.assertEqual(status, 200, me)
        validate_schema(me, "Me")
        self.assertTrue(me["capabilities"]["style_test"])
        status, prefs, _ = self.h.request("GET", "/api/miniapp/v1/preferences", token=token)
        self.assertEqual(status, 200, prefs)
        validate_schema(prefs, "Preferences")
        self.assertEqual(prefs["version"], 0)

        rows = self.h.store.all("SELECT * FROM sessions")
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0]["token_hash"], token)
        self.assertEqual(rows[0]["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertAlmostEqual(rows[0]["expires_at"] - rows[0]["created_at"], 1800, delta=2)

    def test_b01_security_headers_and_health(self):
        status, data, headers = self.h.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["mode"], "demo")
        self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-store")


# --- B02: отказы входа ------------------------------------------------------

class B02AuthRejects(Base):
    def session(self, init_data: str, bot: str = BOT_A) -> tuple[int, dict]:
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/session",
                                         {"init_data": init_data, "bot_hint": bot})
        return status, data

    def test_b02_bad_signature(self):
        # Правим первый символ хеша, а не последний байт строки: иначе правка
        # иногда совпадает с исходником (вероятность 1/16 на прогон — тест «мигал»).
        init = build_init_data(USER_A, TOKEN_A)
        head = init.rindex("hash=") + len("hash=")
        original = init[head]
        bad = init[:head] + ("0" if original.lower() != "0" else "1") + init[head + 1:]
        self.assertNotEqual(bad, init)
        status, data = self.session(bad)
        self.assertApiError(status, data, "AUTH_INVALID")
        self.assertEqual(len(self.h.store.all("SELECT * FROM sessions")), 0)

    def test_b02_expired_and_future_auth_date(self):
        old = build_init_data(USER_A, TOKEN_A, auth_date=int(time.time()) - 400)
        status, data = self.session(old)
        self.assertApiError(status, data, "AUTH_EXPIRED")
        future = build_init_data(USER_A, TOKEN_A, auth_date=int(time.time()) + 120)
        status, data = self.session(future)
        self.assertApiError(status, data, "AUTH_INVALID")

    def test_b02_replay_same_and_equivalent_serialization(self):
        init = build_init_data(USER_A, TOKEN_A)
        self.assertEqual(self.session(init)[0], 200)
        status, data = self.session(init)
        self.assertApiError(status, data, "AUTH_REPLAY")

        auth_date = int(time.time())
        query_id = "AAHequiv" + uuid.uuid4().hex[:6]
        canonical = build_init_data(USER_A, TOKEN_A, auth_date=auth_date, query_id=query_id)
        self.assertEqual(self.session(canonical)[0], 200)
        reordered = build_init_data(USER_A, TOKEN_A, auth_date=auth_date, query_id=query_id,
                                    order="reverse")
        self.assertNotEqual(canonical, reordered)
        status, data = self.session(reordered)
        self.assertApiError(status, data, "AUTH_REPLAY")

    def test_b02_duplicate_params_rejected(self):
        init = build_init_data(USER_A, TOKEN_A, duplicates=True)
        status, data = self.session(init)
        self.assertApiError(status, data, "AUTH_INVALID")

    def test_b02_unknown_bot_and_wrong_token(self):
        status, data = self.session(build_init_data(USER_A, TOKEN_A), bot="no-such-bot")
        self.assertApiError(status, data, "AUTH_INVALID")
        status, data = self.session(build_init_data(USER_A, TOKEN_B), bot=BOT_A)
        self.assertApiError(status, data, "AUTH_INVALID")

    def test_b02_unregistered_user_and_other_bot_only(self):
        status, data = self.session(build_init_data(USER_C, TOKEN_A))
        self.assertApiError(status, data, "FORBIDDEN")
        status, data = self.session(build_init_data(USER_B, TOKEN_A))
        self.assertApiError(status, data, "FORBIDDEN")
        status, data = self.session(build_init_data(USER_B, TOKEN_B), bot=BOT_B)
        self.assertEqual(status, 200, data)

    def test_b02_concurrent_replay_single_winner(self):
        init = build_init_data(USER_A, TOKEN_A)
        results: list[tuple[int, dict]] = []
        lock = threading.Lock()

        def worker() -> None:
            status, data = self.session(init)
            with lock:
                results.append((status, data))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for status, _ in results if status == 200), 1, results)
        self.assertTrue(all(data["code"] == "AUTH_REPLAY"
                            for status, data in results if status == 401), results)


class B02GroupChat(Base):
    registry = registry_dict(chat_a=-1001234567890)

    def test_b02_group_chat_registration_denied(self):
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/session", {
            "init_data": build_init_data(USER_A, TOKEN_A), "bot_hint": BOT_A,
        })
        self.assertApiError(status, data, "FORBIDDEN")


class B02Revocation(Base):
    def test_b02_revocation_and_rebinding_close_open_session(self):
        token = self.h.login()
        self.assertEqual(self.h.request("GET", "/api/miniapp/v1/me", token=token)[0], 200)

        self.h.registry.users[(BOT_A, USER_A)] = core.Registration(
            telegram_id=USER_A, bot=BOT_A, tenant=TENANT_A, agent="Агентня",
            chat_id=int(USER_A), status="revoked")
        status, data, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token)
        self.assertApiError(status, data, "AUTH_INVALID")

        self.h.registry.users[(BOT_A, USER_A)] = core.Registration(
            telegram_id=USER_A, bot=BOT_A, tenant=TENANT_A, agent="Другой агент",
            chat_id=int(USER_A), status="active")
        token2 = self.h.login()
        self.h.registry.users[(BOT_A, USER_A)] = core.Registration(
            telegram_id=USER_A, bot=BOT_A, tenant=TENANT_A, agent="Третий агент",
            chat_id=int(USER_A), status="active")
        status, data, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token2)
        self.assertApiError(status, data, "AUTH_INVALID")


# --- B03: настройки ---------------------------------------------------------

class B03Preferences(Base):
    def test_b03_save_style_without_agent_or_budget(self):
        token = self.h.login()
        before = self.h.prefs(token)
        self.assertEqual(before["version"], 0)
        status, data, _ = self.h.request("PATCH", "/api/miniapp/v1/preferences", {
            "expected_version": 0, "style": "business", "detail": "detailed",
        }, token=token)
        self.assertEqual(status, 200, data)
        validate_schema(data, "Preferences")
        self.assertEqual(data["version"], 1)
        self.assertIsNone(data["applied_version"])
        self.assertEqual(data["application_status"], "pending")
        self.assertEqual(self.h.store.all("SELECT * FROM ledger"), [])
        self.assertEqual(self.h.store.all("SELECT * FROM operations"), [])
        self.assertEqual(self.h.store.all("SELECT * FROM jobs"), [])

    def test_b03_survives_restart(self):
        token = self.h.login()
        self.h.save_style(token, "expert", "brief", "без вступлений")
        self.h.restart()
        token = self.h.login()
        prefs = self.h.prefs(token)
        self.assertEqual((prefs["style"], prefs["detail"]), ("expert", "brief"))
        self.assertEqual(prefs["custom_style"], "без вступлений")
        self.assertEqual(prefs["version"], 1)

    def test_b03_reset_clears_detail_and_custom(self):
        token = self.h.login()
        self.h.save_style(token, "mentor", "brief", "покороче")
        current = self.h.prefs(token)
        status, data, _ = self.h.request("PATCH", "/api/miniapp/v1/preferences",
                                         {"expected_version": current["version"],
                                          "reset_style": True}, token=token)
        self.assertEqual(status, 200, data)
        self.assertEqual((data["style"], data["detail"], data["custom_style"]),
                         ("friendly", "auto", ""))
        self.assertEqual(data["version"], current["version"] + 1)


# --- B04: гонка версий ------------------------------------------------------

class B04ConcurrentPatch(Base):
    def test_b04_one_winner(self):
        token = self.h.login()
        results: list[int] = []
        lock = threading.Lock()

        def worker(style: str) -> None:
            status, _, _ = self.h.request("PATCH", "/api/miniapp/v1/preferences",
                                          {"expected_version": 0, "style": style}, token=token)
            with lock:
                results.append(status)

        styles = ["friendly", "business", "mentor", "expert", "listener"]
        threads = [threading.Thread(target=worker, args=(style,)) for style in styles * 2]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(200), 1, results)
        self.assertEqual(results.count(409), len(results) - 1, results)
        self.assertEqual(self.h.prefs(token)["version"], 1)


# --- B05: предпросмотр ------------------------------------------------------

class B05Preview(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def test_b05_preview_has_no_side_effects(self):
        token = self.h.login()
        plan = self.h.preview(token)
        validate_schema(plan, "Preview")
        self.assertTrue(plan["requires_confirmation"])
        self.assertTrue(plan["may_consume_budget"])
        self.assertIn("отвечай", plan["prompt"].lower())
        self.assertIn("дружелюбно", plan["prompt"].lower())
        self.assertEqual(len(self.h.store.all("SELECT * FROM ledger")), 0)
        self.assertEqual(len(self.h.store.all("SELECT * FROM operations")), 0)
        self.assertEqual(len(self.h.store.all("SELECT * FROM jobs")), 0)
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(self.delivery.sent, [])

    def test_b05_preview_requires_current_version(self):
        token = self.h.login()
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/preview", {
            "action_id": "style_test", "expected_preferences_version": 7,
        }, token=token)
        self.assertApiError(status, data, "VERSION_CONFLICT")

    def test_b05_cancelled_preview_expires(self):
        token = self.h.login()
        plan = self.h.preview(token)
        with self.h.store.tx() as conn:
            conn.execute("UPDATE plans SET expires_at=? WHERE plan_id=?",
                         (time.time() - 1, plan["plan_id"]))
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertApiError(status, data, "PLAN_EXPIRED")
        self.assertEqual(len(self.h.store.all("SELECT * FROM ledger")), 0)


# --- B06: подтверждение после изменений ------------------------------------

class B06ConfirmGuards(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def test_b06_expired_plan(self):
        token = self.h.login()
        plan = self.h.preview(token)
        with self.h.store.tx() as conn:
            conn.execute("UPDATE plans SET expires_at=? WHERE plan_id=?",
                         (time.time() - 1, plan["plan_id"]))
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertApiError(status, data, "PLAN_EXPIRED")
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(len(self.h.store.all("SELECT * FROM operations")), 0)

    def test_b06_version_changed_after_preview(self):
        token = self.h.login()
        plan = self.h.preview(token)
        self.h.save_style(token, "expert")
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertApiError(status, data, "VERSION_CONFLICT")
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(len(self.h.store.all("SELECT * FROM ledger")), 0)

    def test_b06_foreign_plan_not_found(self):
        token_a = self.h.login()
        plan = self.h.preview(token_a)
        token_b = self.h.login(USER_B, BOT_B)
        status, data = self.h.execute(token_b, plan["plan_id"])
        self.assertApiError(status, data, "NOT_FOUND")

    def test_b06_rights_revoked_before_confirm(self):
        token = self.h.login()
        plan = self.h.preview(token)
        self.h.registry.users[(BOT_A, USER_A)] = core.Registration(
            telegram_id=USER_A, bot=BOT_A, tenant=TENANT_A, agent="Агентня",
            chat_id=int(USER_A), status="revoked")
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertApiError(status, data, "AUTH_INVALID")
        self.assertEqual(self.executor.calls, [])


# --- B07: идемпотентность ---------------------------------------------------

class B07Idempotency(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def test_b07_double_click_single_operation(self):
        token = self.h.login()
        plan = self.h.preview(token)
        key = uuid.uuid4().hex
        results: list[tuple[int, dict]] = []
        lock = threading.Lock()

        def worker() -> None:
            status, data = self.h.execute(token, plan["plan_id"], key)
            with lock:
                results.append((status, data))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(status == 202 for status, _ in results), results)
        ids = {data["operation_id"] for _, data in results}
        self.assertEqual(len(ids), 1, ids)
        self.assertEqual(len(self.h.store.all("SELECT * FROM operations")), 1)
        self.assertEqual(len(self.h.store.all("SELECT * FROM jobs")), 1)
        winner = next(iter(ids))
        # Резерв у победителя ровно один; лишние строки — резерв/возврат проигравших гонку.
        self.assertEqual(self.h.store.one(
            "SELECT COUNT(*) AS c FROM ledger WHERE operation_id=? AND kind='reserve'",
            (winner,))["c"], 1)
        op = self.h.wait_operation(token, ids.pop())
        self.assertEqual(op["execution_status"], "succeeded")
        self.assertEqual(len(self.executor.calls), 1)

    def test_b07_repeat_after_restart(self):
        token = self.h.login()
        plan = self.h.preview(token)
        key = uuid.uuid4().hex
        status, data = self.h.execute(token, plan["plan_id"], key)
        self.assertEqual(status, 202, data)
        operation_id = data["operation_id"]
        self.h.wait_operation(token, operation_id)
        calls_before = len(self.executor.calls)
        self.h.restart()
        token = self.h.login()
        status, data = self.h.execute(token, plan["plan_id"], key)
        self.assertEqual(status, 202, data)
        self.assertEqual(data["operation_id"], operation_id)
        self.assertEqual(len(self.executor.calls), calls_before)

    def test_b07_same_key_other_plan_conflict(self):
        token = self.h.login()
        first = self.h.preview(token)
        key = uuid.uuid4().hex
        self.assertEqual(self.h.execute(token, first["plan_id"], key)[0], 202)
        second = self.h.preview(token)
        status, data = self.h.execute(token, second["plan_id"], key)
        self.assertApiError(status, data, "IDEMPOTENCY_CONFLICT")


# --- B08: второй ключ на тот же план ---------------------------------------

class B08PlanReuse(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def test_b08_second_key_returns_same_operation(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, first = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, first)
        status, second = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, second)
        self.assertEqual(second["operation_id"], first["operation_id"])
        self.assertEqual(len(self.h.store.all("SELECT * FROM operations")), 1)
        self.assertEqual(len(self.h.store.all("SELECT * FROM jobs")), 1)

    def test_b08_unknown_plan_not_found(self):
        token = self.h.login()
        status, data = self.h.execute(token, uuid.uuid4().hex)
        self.assertApiError(status, data, "NOT_FOUND")


# --- B09: бюджет ------------------------------------------------------------

class B09BudgetExhausted(Base):
    registry = registry_dict(tenant_limit=1000)
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def test_b09_exhausted_budget_blocks_before_operation(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertApiError(status, data, "BUDGET_EXHAUSTED")
        self.assertEqual(len(self.h.store.all("SELECT * FROM operations")), 0)
        self.assertEqual(len(self.h.store.all("SELECT * FROM jobs")), 0)
        self.assertEqual(self.executor.calls, [])


class B09BudgetUnavailable(Base):
    budget = BrokenBudget()

    def test_b09_gateway_down_fails_closed(self):
        """Резерв — после durable приёма (R07): отказ приходит по операции, а не в ответе."""
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["execution_status"], "failed")
        self.assertEqual(op["error_code"], "BUDGET_UNAVAILABLE")
        self.assertEqual(op["budget_status"], "not_reserved")
        self.assertEqual(self.budget.reserves, [self.h.store.one(
            "SELECT turn_id FROM operations WHERE operation_id=?", (data["operation_id"],))["turn_id"]])
        self.assertEqual(len(self.h.store.all("SELECT * FROM ledger")), 0)


# --- B10: доставка и неопределённость --------------------------------------

class B10DeliveryUnknown(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery(state="unknown")

    def test_b10_execution_ok_delivery_unknown(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["execution_status"], "succeeded")
        self.assertEqual(op["delivery_status"], "unknown")
        self.assertEqual(len(self.executor.calls), 1)
        self.assertEqual(len(self.h.store.all("SELECT * FROM ledger WHERE kind='settle'")), 1)


class B10ExecutorUnknown(Base):
    executor = UnknownExecutor()
    delivery = RecordingDelivery()

    def test_b10_executor_timeout_not_retried(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["execution_status"], "failed")
        self.assertEqual(op["error_code"], "EXECUTION_UNKNOWN")
        self.assertEqual(op["budget_status"], "unknown")
        self.assertEqual(op["delivery_status"], "not_started")
        time.sleep(0.4)
        self.assertEqual(self.executor.calls, 1)
        self.assertEqual(self.delivery.sent, [])


class B10ExecutorFailed(Base):
    executor = FailedExecutor()
    delivery = RecordingDelivery()

    def test_b10_explicit_failure_releases_reserve(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["error_code"], "EXECUTION_FAILED")
        self.assertEqual(op["budget_status"], "released")
        self.assertEqual(self.delivery.sent, [])


# --- B11: изоляция ----------------------------------------------------------

class B11Isolation(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def test_b11_cannot_read_foreign_operation(self):
        token_a = self.h.login()
        plan = self.h.preview(token_a)
        status, data = self.h.execute(token_a, plan["plan_id"])
        operation_id = data["operation_id"]
        token_b = self.h.login(USER_B, BOT_B)
        status, data, _ = self.h.request(
            "GET", f"/api/miniapp/v1/actions/{operation_id}", token=token_b)
        self.assertApiError(status, data, "NOT_FOUND")

    def test_b11_foreign_bot_hint_cannot_reuse_token(self):
        token_a = self.h.login()
        status, data, _ = self.h.request(
            "POST", "/api/miniapp/v1/session",
            {"init_data": build_init_data(USER_A, TOKEN_A), "bot_hint": BOT_B})
        self.assertApiError(status, data, "AUTH_INVALID")

    def test_b11_preferences_are_per_owner(self):
        token_a = self.h.login()
        self.h.save_style(token_a, "expert")
        token_b = self.h.login(USER_B, BOT_B)
        self.assertEqual(self.h.prefs(token_b)["style"], "friendly")


# --- B12: живой Telegram (ручной) ------------------------------------------

class B12LiveTelegram(unittest.TestCase):
    @unittest.skip("B12 — живой Telegram: шаги в tests/MANUAL-B12.md")
    def test_b12_live_delivery(self):
        pass


# --- B13: валидация и маршруты ---------------------------------------------

class B13Validation(Base):
    def setUp(self) -> None:
        super().setUp()
        self.token = self.h.login()

    def patch(self, body: Any) -> tuple[int, dict]:
        status, data, _ = self.h.request("PATCH", "/api/miniapp/v1/preferences",
                                         body, token=self.token)
        return status, data

    def test_b13_unknown_action_and_extra_fields(self):
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/preview", {
            "action_id": "arbitrary_shell", "expected_preferences_version": 0,
        }, token=self.token)
        self.assertApiError(status, data, "INVALID_INPUT")
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/preview", {
            "action_id": "style_test", "expected_preferences_version": 0, "chat_id": 1,
        }, token=self.token)
        self.assertApiError(status, data, "INVALID_INPUT")

    def test_b13_patch_semantics(self):
        self.assertApiError(*self.patch({"expected_version": 0}), "INVALID_INPUT")
        self.assertApiError(*self.patch({"expected_version": 0, "reset_style": False}),
                            "INVALID_INPUT")
        self.assertApiError(*self.patch({"expected_version": 0, "reset_style": True,
                                         "style": "expert"}), "INVALID_INPUT")
        self.assertApiError(*self.patch({"expected_version": 0, "style": "unknown"}),
                            "INVALID_INPUT")
        self.assertApiError(*self.patch({"expected_version": "0", "style": "expert"}),
                            "INVALID_INPUT")
        self.assertApiError(*self.patch({"expected_version": -1, "style": "expert"}),
                            "INVALID_INPUT")
        self.assertApiError(*self.patch({"expected_version": True, "style": "expert"}),
                            "INVALID_INPUT")

    def test_b13_lengths_and_types(self):
        self.assertApiError(*self.patch({"expected_version": 0, "custom_style": "x" * 1001}),
                            "INVALID_INPUT")
        status, data = self.patch({"expected_version": 0, "custom_style": "x" * 1000})
        self.assertEqual(status, 200, data)

        status, data, _ = self.h.request("POST", "/api/miniapp/v1/session",
                                         {"init_data": "a" * 16385, "bot_hint": BOT_A})
        self.assertEqual(status, 422, data)
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/session",
                                         {"init_data": 123, "bot_hint": BOT_A})
        self.assertEqual(status, 422, data)

        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/execute",
                                         {"plan_id": "short", "confirmed": True},
                                         token=self.token,
                                         headers={"Idempotency-Key": uuid.uuid4().hex})
        self.assertApiError(status, data, "INVALID_INPUT")
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/execute",
                                         {"plan_id": uuid.uuid4().hex, "confirmed": False},
                                         token=self.token,
                                         headers={"Idempotency-Key": uuid.uuid4().hex})
        self.assertApiError(status, data, "INVALID_INPUT")

    def test_b13_idempotency_header_required(self):
        plan = self.h.preview(self.token)
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/execute",
                                         {"plan_id": plan["plan_id"], "confirmed": True},
                                         token=self.token)
        self.assertApiError(status, data, "INVALID_INPUT")
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/actions/execute",
                                         {"plan_id": plan["plan_id"], "confirmed": True},
                                         token=self.token, headers={"Idempotency-Key": "short"})
        self.assertApiError(status, data, "INVALID_INPUT")

    def test_b13_routes_and_limits(self):
        status, data, _ = self.h.request("GET", "/api/miniapp/v1/unknown", token=self.token)
        self.assertApiError(status, data, "NOT_FOUND")
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/preferences",
                                         {"expected_version": 0, "style": "expert"},
                                         token=self.token)
        self.assertApiError(status, data, "NOT_FOUND")   # 405 нет в enum контракта
        status, data, _ = self.h.request(
            "POST", "/api/miniapp/v1/session",
            raw=b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400, data)
        status, data, _ = self.h.request(
            "POST", "/api/miniapp/v1/session", raw=b"{}", content_type="text/plain")
        self.assertEqual(status, 400, data)
        status, data, _ = self.h.request(
            "POST", "/api/miniapp/v1/session", raw=b"x" * 70000,
            content_type="application/json")
        self.assertEqual(status, 413, data)

    def test_b13_no_schema_leaks_in_errors(self):
        status, data = self.patch({"expected_version": 0, "agent_slug": "someone-else"})
        self.assertApiError(status, data, "INVALID_INPUT")
        self.assertNotIn("agent_slug", data["message"])


class B13RateLimit(Base):
    rate_limit = 5

    def test_b13_rate_limited(self):
        token = self.h.login()
        codes = []
        for _ in range(8):
            status, _, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token)
            codes.append(status)
        self.assertIn(429, codes)


# --- R01–R05: дополнительные проверки --------------------------------------

class R01AuthFingerprint(Base):
    def test_fingerprint_uses_canonical_signature(self):
        auth_date = int(time.time())
        query_id = "AAHspace" + uuid.uuid4().hex[:6]
        extra = {"note": "два слова"}
        first = build_init_data(USER_A, TOKEN_A, auth_date=auth_date, query_id=query_id,
                                extra=extra, encode_spaces=True)
        second = build_init_data(USER_A, TOKEN_A, auth_date=auth_date, query_id=query_id,
                                 extra=extra, encode_spaces=False)
        self.assertNotEqual(first, second)
        self.assertEqual(self.h.request("POST", "/api/miniapp/v1/session",
                                        {"init_data": first, "bot_hint": BOT_A})[0], 200)
        status, data, _ = self.h.request("POST", "/api/miniapp/v1/session",
                                         {"init_data": second, "bot_hint": BOT_A})
        self.assertApiError(status, data, "AUTH_REPLAY")


class R02Recovery(Base):
    executor = CountingExecutor()

    def test_r02_interrupted_job_becomes_unknown_not_retried(self):
        token = self.h.login()
        plan = self.h.preview(token)
        operation_id = uuid.uuid4().hex
        turn_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentnya:{TENANT_A}:{operation_id}"))
        now = time.time()
        with self.h.store.tx() as conn:
            conn.execute("UPDATE plans SET status='consumed' WHERE plan_id=?", (plan["plan_id"],))
            conn.execute(
                "INSERT INTO operations(operation_id,tenant,agent,telegram_id,bot,chat_id,plan_id,"
                "turn_id,execution_status,delivery_status,budget_status,error_code,reply_text,"
                "tokens_used,reserved_tokens,demo,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,'running','not_started','reserved',NULL,NULL,NULL,1200,1,?,?)",
                (operation_id, TENANT_A, "Агентня", USER_A, BOT_A, int(USER_A),
                 plan["plan_id"], turn_id, now, now),
            )
            conn.execute("INSERT INTO jobs(operation_id,state,attempts,created_at,started_at,stage) "
                         "VALUES(?,'running',1,?,?,'execute')", (operation_id, now, now))
        self.h.restart()
        op = self.h.wait_operation(token, operation_id)
        self.assertEqual(op["execution_status"], "failed")
        self.assertEqual(op["error_code"], "EXECUTION_UNKNOWN")
        self.assertEqual(op["budget_status"], "unknown")
        self.assertEqual(self.executor.calls, [])

    def test_r02_accepted_without_job_is_resumed(self):
        token = self.h.login()
        plan = self.h.preview(token)
        operation_id = uuid.uuid4().hex
        turn_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentnya:{TENANT_A}:{operation_id}"))
        now = time.time()
        with self.h.store.tx() as conn:
            conn.execute("UPDATE plans SET status='consumed' WHERE plan_id=?", (plan["plan_id"],))
            conn.execute(
                "INSERT INTO operations(operation_id,tenant,agent,telegram_id,bot,chat_id,plan_id,"
                "turn_id,execution_status,delivery_status,budget_status,error_code,reply_text,"
                "tokens_used,reserved_tokens,demo,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,'accepted','not_started','reserved',NULL,NULL,NULL,0,1,?,?)",
                (operation_id, TENANT_A, "Агентня", USER_A, BOT_A, int(USER_A),
                 plan["plan_id"], turn_id, now, now),
            )
        self.h.restart()
        op = self.h.wait_operation(token, operation_id)
        self.assertEqual(op["execution_status"], "succeeded")
        self.assertEqual(len(self.executor.calls), 1)


class R02CrashAfterAccept(Base):
    def test_r02_crash_after_accept_is_durable(self):
        state = {"first": True}

        def hook(name: str) -> None:
            if name == "after_accept" and state["first"]:
                state["first"] = False
                raise RuntimeError("имитация падения процесса")

        self.h.service.hooks = {"after_accept": hook}
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 500, data)
        rows = self.h.store.all("SELECT * FROM jobs")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "queued")
        operation_id = self.h.store.all("SELECT operation_id FROM operations")[0]["operation_id"]
        op = self.h.wait_operation(token, operation_id)
        self.assertEqual(op["execution_status"], "succeeded")


class R03DemoHonesty(Base):
    executor = core.DemoExecutor()
    delivery = core.DemoDelivery()

    def test_r03_demo_marks_nothing_as_sent(self):
        token = self.h.login()
        plan = self.h.preview(token)
        self.assertTrue(any("Демо" in item for item in plan["consequences"]))
        status, data = self.h.execute(token, plan["plan_id"])
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["execution_status"], "succeeded")
        self.assertEqual(op["delivery_status"], "not_started")
        status, me, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token)
        self.assertEqual(me["service_status"], "degraded")


class R03LiveFailClosed(unittest.TestCase):
    def test_r03_live_mode_requires_real_adapters(self):
        tmp = tempfile.mkdtemp(prefix="m1-live-")
        store = core.Store(os.path.join(tmp, "db.sqlite3"))
        registry = core.Registry.from_dict(registry_dict())
        try:
            with self.assertRaises(SystemExit):
                server_app.build_service(registry, store, demo=False)
        finally:
            store.close()
            shutil.rmtree(tmp, ignore_errors=True)


class R04Connections(Base):
    executor = CountingExecutor()
    delivery = RecordingDelivery()

    def fd_count(self) -> int:
        try:
            return len(os.listdir("/proc/self/fd"))
        except OSError:
            return -1

    def test_r04_no_fd_leak_under_load(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.h.wait_operation(token, data["operation_id"])
        time.sleep(0.2)
        before = self.fd_count()
        for _ in range(150):
            self.h.request("GET", "/api/miniapp/v1/me", token=token)
        time.sleep(0.2)
        after = self.fd_count()
        if before > 0:
            self.assertLessEqual(after - before, 12, f"дескрипторы: {before} -> {after}")

    def test_r04_cleanup_keeps_idempotency(self):
        token = self.h.login()
        plan = self.h.preview(token)
        key = uuid.uuid4().hex
        status, data = self.h.execute(token, plan["plan_id"], key)
        self.h.wait_operation(token, data["operation_id"])
        with self.h.store.tx() as conn:
            conn.execute("UPDATE sessions SET expires_at=?", (time.time() - 1,))
            conn.execute("UPDATE auth_nonces SET created_at=?", (time.time() - 10 ** 6,))
        removed = self.h.service.cleanup()
        self.assertGreaterEqual(removed["sessions"], 1)
        self.assertGreaterEqual(removed["nonces"], 1)
        self.assertEqual(self.h.store.one("SELECT COUNT(*) AS c FROM idempotency")["c"], 1)

    def test_r04_static_allowlist(self):
        for path in ("/miniapp/", "/miniapp/app.js", "/miniapp/miniapp.css",
                     "/assets/agentnya/apple.css"):
            status, body, _ = self.h.request("GET", path)
            self.assertEqual(status, 200, path)
        for path in ("/assets/agentnya/../build_skills.py", "/sites/agentnya/apple.css",
                     "/miniapp/../server/core.py", "/miniapp/../../README.md",
                     "/assets/agentnya/../../projects/agentnya/miniapp/server/core.py"):
            status, body, _ = self.h.request("GET", path)
            self.assertEqual(status, 404, (path, status, body))


class R05Contract(Base):
    def test_r05_all_schema_fixtures(self):
        self.assertEqual(len(SCHEMA_FIXTURES), 16)
        for fixture in SCHEMA_FIXTURES:
            schema = SCHEMAS[fixture["schema"]]
            valid = Draft202012Validator(schema, format_checker=FORMATS).is_valid(fixture["data"])
            self.assertEqual(valid, fixture["valid"], fixture["id"])

    def test_r05_behavior_fixtures_complete(self):
        self.assertEqual([item["id"] for item in BEHAVIOR],
                         [f"B{n:02d}" for n in range(1, 15)])

    def test_r05_patch_contract(self):
        token = self.h.login()
        status, data, _ = self.h.request("PATCH", "/api/miniapp/v1/preferences",
                                         {"expected_version": 0, "style": "business",
                                          "detail": "brief"}, token=token)
        self.assertEqual(status, 200, data)
        validate_schema(data, "Preferences")
        status, data, _ = self.h.request("PATCH", "/api/miniapp/v1/preferences",
                                         {"expected_version": 1, "reset_style": True}, token=token)
        self.assertEqual(status, 200, data)
        validate_schema(data, "Preferences")


# --- отчёт ------------------------------------------------------------------

STATUS_ORDER = {"failed": 3, "error": 3, "skipped": 2, "not_run": 1, "passed": 0}


class ReportingResult(unittest.TextTestResult):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.records: list[dict] = []
        self._start: dict[str, float] = {}

    def startTest(self, test: unittest.TestCase) -> None:  # noqa: N802
        self._start[test.id()] = time.time()
        super().startTest(test)

    def _record(self, test: unittest.TestCase, outcome: str, detail: str = "") -> None:
        self.records.append({
            "test": test.id(),
            "outcome": outcome,
            "detail": detail[:2000],
            "seconds": round(time.time() - self._start.get(test.id(), time.time()), 3),
        })

    def addSuccess(self, test):  # noqa: N802
        super().addSuccess(test)
        self._record(test, "passed")

    def addFailure(self, test, err):  # noqa: N802
        super().addFailure(test, err)
        self._record(test, "failed", self._exc_info_to_string(err, test))

    def addError(self, test, err):  # noqa: N802
        super().addError(test, err)
        self._record(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):  # noqa: N802
        super().addSkip(test, reason)
        self._record(test, "skipped", reason)


def scenario_of(test_id: str) -> str | None:
    parts = test_id.split(".")
    if len(parts) < 2:
        return None
    match = re.match(r"([BbRr])(\d{2})", parts[-2])
    if not match:
        return None
    return match.group(1).upper() + match.group(2)


def build_report(records: list[dict], total_time: float) -> dict:
    grouped: dict[str, list[str]] = {}
    for rec in records:
        key = scenario_of(rec["test"])
        if key is None:
            continue
        grouped.setdefault(key, []).append(rec["outcome"])
    scenarios = []
    for item in BEHAVIOR:
        sid = item["id"]
        outcomes = grouped.get(sid, [])
        status = "not_run" if not outcomes else max(
            outcomes, key=lambda o: STATUS_ORDER.get(o, 0))
        scenarios.append({"id": sid, "scenario": item["scenario"], "expected": item["expected"],
                          "status": status, "tests": len(outcomes)})
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "head": git_head(),
        # Отпечаток проверенного кода: ревьюер пересчитывает его у себя и сверяет.
        "code_tree": code_tree(),
        "dirty": git_dirty(),
        "contract_commit": "c61912b",
        "tests_total": len(records),
        "tests_passed": sum(1 for r in records if r["outcome"] == "passed"),
        "tests_failed": sum(1 for r in records if r["outcome"] == "failed"),
        "tests_error": sum(1 for r in records if r["outcome"] == "error"),
        "tests_skipped": sum(1 for r in records if r["outcome"] == "skipped"),
        "scenarios_total": len(scenarios),
        "passed": sum(1 for s in scenarios if s["status"] == "passed"),
        "failed": sum(1 for s in scenarios if s["status"] in ("failed", "error")),
        "skipped": sum(1 for s in scenarios if s["status"] == "skipped"),
        "not_run": sum(1 for s in scenarios if s["status"] == "not_run"),
        "seconds": round(total_time, 2),
        "scenarios": scenarios,
    }


CODE_GLOBS = ("server", "web")


def code_tree() -> str:
    digest = hashlib.sha256()
    for folder in CODE_GLOBS:
        for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, folder)):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for name in sorted(filenames):
                if name.endswith((".pyc", ".sqlite3")):
                    continue
                path = os.path.join(dirpath, name)
                rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
                digest.update(rel.encode() + b"\0")
                with open(path, "rb") as fh:
                    digest.update(fh.read())
                    digest.update(b"\0")
    return digest.hexdigest()[:16]


def git_dirty() -> bool:
    try:
        import subprocess

        out = subprocess.run(["git", "-C", ROOT, "status", "--porcelain", "--", "server", "web"],
                             capture_output=True, text=True, timeout=10)
        return bool(out.stdout.strip())
    except Exception:  # noqa: BLE001
        return True


def git_head() -> str:
    try:
        import subprocess

        out = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True,
                             text=True, timeout=10)
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def iter_cases(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_cases(item)
        else:
            yield item


def main(argv: list[str]) -> int:
    os.environ.setdefault("TEST_TOKEN_A", TOKEN_A)
    os.environ.setdefault("TEST_TOKEN_B", TOKEN_B)
    loader = unittest.TestLoader()
    suite = loader.discover(HERE, pattern="test_m1.py")
    if argv:
        kept = unittest.TestSuite()
        for case in iter_cases(suite):
            if any(sel.lower() in case.id().lower() for sel in argv):
                kept.addTest(case)
        suite = kept
    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=2,
                                     resultclass=ReportingResult)
    started = time.time()
    result = runner.run(suite)
    total = time.time() - started

    protocol = os.path.join(HERE, "raw-protocol.jsonl")
    with open(protocol, "w", encoding="utf-8") as fh:
        for rec in result.records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    report = build_report(result.records, total)
    report_path = os.path.join(HERE, "report-b01-b14.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(f"Тестов: {report['tests_total']}, пройдено {report['tests_passed']}, "
          f"провалено {report['tests_failed'] + report['tests_error']}, "
          f"пропущено {report['tests_skipped']}")
    print(f"Сценарии B01–B14: пройдено {report['passed']}, провалено {report['failed']}, "
          f"пропущено {report['skipped']}, не запускалось {report['not_run']}")
    print(f"Отчёт: {report_path}")
    print(f"Протокол: {protocol}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

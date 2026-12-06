"""Испытания M1 по поведенческим сценариям B01–B14 (contract/behavior-fixtures.json).

Запуск: python3 tests/test_m1.py [B01 B07 ...]
Отчёт: tests/report-b01-b14.json — обновляется автоматически.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import unittest
from unittest.runner import _WritelnDecorator
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_DIR = os.path.join(ROOT, "server")
CONTRACT_DIR = os.path.join(ROOT, "contract")
sys.path.insert(0, SERVER_DIR)

import core  # noqa: E402
import app as srv_app  # noqa: E402

TOKEN_A = "111111:AAtest-token-tenant-a"
TOKEN_B = "222222:BBtest-token-tenant-b"
os.environ["TEST_TOKEN_A"] = TOKEN_A
os.environ["TEST_TOKEN_B"] = TOKEN_B

with open(os.path.join(CONTRACT_DIR, "openapi.json"), encoding="utf-8") as _fh:
    SPEC = json.load(_fh)
with open(os.path.join(CONTRACT_DIR, "behavior-fixtures.json"), encoding="utf-8") as _fh:
    FIXTURES = {c["id"]: c for c in json.load(_fh)}

try:  # строгая сверка ответов со схемами контракта
    import jsonschema

    def validate(name: str, payload) -> None:
        wrapper = {"$ref": f"#/components/schemas/{name}", "components": SPEC["components"]}
        jsonschema.Draft202012Validator(wrapper).validate(payload)
except ImportError:  # pragma: no cover
    def validate(name: str, payload) -> None:
        return None


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_registry(path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({
            "tenants": {
                "agentnya": {"agent_name": "Агентня", "budget_tokens": 20000,
                             "actions": ["style_test"]},
                "agentnya_b": {"agent_name": "Агентня B", "budget_tokens": 5000,
                               "actions": ["style_test"]},
            },
            "bots": {
                "agentnya_main": {"token_env": "TEST_TOKEN_A", "tenant": "agentnya"},
                "agentnya_b": {"token_env": "TEST_TOKEN_B", "tenant": "agentnya_b"},
            },
            "users": {
                "100500": {"tenant": "agentnya", "chat_id": 100500},
                "200600": {"tenant": "agentnya_b", "chat_id": 200600},
            },
        }, fh, ensure_ascii=False, indent=2)


_QUERY = 0


def make_init_data(user_id: int, bot_token: str, auth_date: float | None = None,
                   query_id: str | None = None) -> str:
    global _QUERY
    _QUERY += 1
    fields = {
        "auth_date": str(int(auth_date if auth_date is not None else time.time())),
        "query_id": query_id or f"AAH{_QUERY:04d}{uuid.uuid4().hex[:8]}",
        "user": json.dumps({"id": user_id, "first_name": "Николай", "username": "krb3553"},
                           ensure_ascii=False),
    }
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields)


class Base(unittest.TestCase):
    def setUp(self):
        self.settings = core.Settings()  # своя копия на каждый тест: не течёт между сценариями
        self.tmp = tempfile.mkdtemp(prefix="agentnya-m1-")
        self.db = os.path.join(self.tmp, "app.sqlite3")
        self.regpath = os.path.join(self.tmp, "registry.json")
        build_registry(self.regpath)
        self.executor = core.StubExecutor()
        self.delivery = core.StubDelivery()
        self.servers = []
        self.srv = None
        self.start()

    def tears_down(self):
        pass

    def tearDown(self):
        for srv in self.servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass

    # --- стенд ---
    def start(self):
        self.srv = srv_app.make_server(
            port=0, db_path=self.db, registry=core.Registry.load(self.regpath),
            executor=self.executor, delivery=self.delivery, settings=self.settings,
        )
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.servers.append(self.srv)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        return self.srv

    def restart(self):
        old = self.srv
        old.shutdown()
        old.server_close()
        self.servers.remove(old)
        self.start()

    @property
    def app(self) -> core.App:
        return self.srv.agentnya  # type: ignore[attr-defined]

    def call(self, method, path, body=None, token=None, headers=None, raw=None):
        url = self.base + "/api/miniapp/v1" + path
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def login(self, user_id=100500, bot="agentnya_main", token=None):
        status, body = self.call("POST", "/session", {
            "init_data": make_init_data(user_id, token or TOKEN_A), "bot_hint": bot})
        self.assertEqual(status, 200, body)
        return body["access_token"]

    def preview(self, token, version=1):
        return self.call("POST", "/actions/preview",
                         {"action_id": "style_test", "expected_preferences_version": version},
                         token=token)

    def execute(self, token, plan_id, key=None, confirmed=True):
        return self.call("POST", "/actions/execute", {"plan_id": plan_id, "confirmed": confirmed},
                         token=token, headers={"Idempotency-Key": key or ("key_" + uuid.uuid4().hex)})

    def operation(self, token, op_id):
        return self.call("GET", f"/actions/{op_id}", token=token)

    def poll(self, token, op_id, timeout=15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            status, body = self.operation(token, op_id)
            self.assertEqual(status, 200, body)
            last = body
            if body["execution_status"] in ("succeeded", "failed") and \
                    body["delivery_status"] in ("sent", "failed", "unknown"):
                return body
            time.sleep(0.05)
        self.fail(f"операция не завершилась вовремя: {last}")

    def fetch_raw(self, path):
        url = self.base + path
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "ignore")

    def rows(self, sql, args=()):
        conn = sqlite3.connect(self.db, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def scalar(self, sql, args=()):
        return self.rows(sql, args)[0][0]

    # --- проверки ---
    def assertError(self, status, body, code, http=None):
        validate("Error", body)
        self.assertEqual(body["code"], code, body)
        if http is not None:
            self.assertEqual(status, http, body)
        self.assertIn("request_id", body)
        self.assertIsInstance(body["retryable"], bool)


class B01Auth(Base):
    def test_session_issues_server_scoped_token(self):
        init = make_init_data(100500, TOKEN_A)
        status, body = self.call("POST", "/session",
                                 {"init_data": init, "bot_hint": "agentnya_main"})
        self.assertEqual(status, 200, body)
        validate("Session", body)
        self.assertEqual(body["token_type"], "Bearer")
        self.assertEqual(body["expires_in"], 1800)
        self.assertGreaterEqual(len(body["access_token"]), 32)
        self.assertNotIn(TOKEN_A, body["access_token"])

        token = body["access_token"]
        status, me = self.call("GET", "/me", token=token)
        self.assertEqual(status, 200, me)
        validate("Me", me)
        self.assertEqual(me["agent_name"], "Агентня")
        self.assertEqual(me["service_status"], "available")

        status, prefs = self.call("GET", "/preferences", token=token)
        self.assertEqual(status, 200, prefs)
        validate("Preferences", prefs)
        self.assertEqual(prefs["style"], "friendly")
        # chat_id берётся из серверной регистрации, а не из клиента
        self.assertEqual(self.app.store.user("100500")["chat_id"], 100500)
        self.assertEqual(self.app.store.session(token)["tenant"], "agentnya")

    def test_token_is_opaque_and_rejected_when_wrong(self):
        self.login()
        status, body = self.call("GET", "/me", token="deadbeef" * 4)
        self.assertError(status, body, "AUTH_INVALID", 401)


class B02InitData(Base):
    def test_bad_signature(self):
        init = make_init_data(100500, TOKEN_A)
        tampered = init.replace("krb3553", "intruder")
        status, body = self.call("POST", "/session",
                                 {"init_data": tampered, "bot_hint": "agentnya_main"})
        self.assertError(status, body, "AUTH_INVALID", 401)

    def test_wrong_bot_signature(self):
        # initData подписан токеном A, но клиент заявляет бота B (B11: чужой bot_hint)
        init = make_init_data(100500, TOKEN_A)
        status, body = self.call("POST", "/session",
                                 {"init_data": init, "bot_hint": "agentnya_b"})
        self.assertError(status, body, "AUTH_INVALID", 401)

    def test_replay_same_init_data(self):
        init = make_init_data(100500, TOKEN_A)
        status, first = self.call("POST", "/session",
                                  {"init_data": init, "bot_hint": "agentnya_main"})
        self.assertEqual(status, 200, first)
        status, body = self.call("POST", "/session",
                                 {"init_data": init, "bot_hint": "agentnya_main"})
        self.assertError(status, body, "AUTH_REPLAY", 401)

    def test_stale_auth_date(self):
        init = make_init_data(100500, TOKEN_A, auth_date=time.time() - 400)
        status, body = self.call("POST", "/session",
                                 {"init_data": init, "bot_hint": "agentnya_main"})
        self.assertError(status, body, "AUTH_EXPIRED", 401)

    def test_unregistered_user_and_unknown_bot(self):
        init = make_init_data(999999, TOKEN_A)
        status, body = self.call("POST", "/session",
                                 {"init_data": init, "bot_hint": "agentnya_main"})
        self.assertError(status, body, "FORBIDDEN", 403)
        init = make_init_data(100500, TOKEN_A)
        status, body = self.call("POST", "/session",
                                 {"init_data": init, "bot_hint": "unknown_bot"})
        self.assertError(status, body, "AUTH_INVALID", 401)


class B03Storage(Base):
    def test_style_persists_without_agent_calls(self):
        token = self.login()
        status, body = self.call("PATCH", "/preferences",
                                 {"expected_version": 1, "style": "business",
                                  "detail": "detailed", "custom_style": "без воды"},
                                 token=token)
        self.assertEqual(status, 200, body)
        validate("Preferences", body)
        self.assertEqual((body["style"], body["detail"]), ("business", "detailed"))
        self.assertEqual(body["version"], 2)
        self.assertEqual(body["applied_version"], 2)
        self.assertEqual(body["application_status"], "applied")
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(self.app.store.ledger_count(), 0)
        self.assertEqual(self.app.store.count("operations"), 0)

        self.restart()  # та же база, новый процесс приложения
        status, prefs = self.call("GET", "/preferences", token=token)
        self.assertEqual(status, 200, prefs)
        self.assertEqual((prefs["style"], prefs["detail"], prefs["version"]),
                         ("business", "detailed", 2))
        self.assertEqual(prefs["custom_style"], "без воды")


class B04VersionConflict(Base):
    def test_parallel_patches_one_winner(self):
        token = self.login()
        results = []
        lock = threading.Lock()
        styles = ["business", "mentor", "expert", "listener", "friendly", "business", "mentor", "expert"]

        def worker(style):
            status, body = self.call("PATCH", "/preferences",
                                     {"expected_version": 1, "style": style}, token=token)
            with lock:
                results.append((status, body))

        threads = [threading.Thread(target=worker, args=(s,)) for s in styles]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ok = [b for s, b in results if s == 200]
        conflicts = [b for s, b in results if s == 409]
        self.assertEqual(len(ok), 1, results)
        self.assertEqual(len(conflicts), len(styles) - 1, results)
        for body in conflicts:
            self.assertError(409, body, "VERSION_CONFLICT", 409)
        row = self.rows("SELECT version, style FROM preferences WHERE telegram_id='100500'")[0]
        self.assertEqual(row["version"], 2)
        self.assertEqual(row["style"], ok[0]["style"])


class B05Preview(Base):
    def test_preview_spends_nothing(self):
        token = self.login()
        status, body = self.preview(token, 1)
        self.assertEqual(status, 200, body)
        validate("Preview", body)
        self.assertEqual(body["action_id"], "style_test")
        self.assertTrue(body["requires_confirmation"])
        self.assertTrue(body["may_consume_budget"])
        self.assertTrue(body["prompt"])
        self.assertTrue(body["requirements"] and body["consequences"])

        # предпросмотр — не исполнение: ни операции, ни бюджета, ни агента
        self.assertEqual(self.app.store.count("operations"), 0)
        self.assertEqual(self.app.store.ledger_count(), 0)
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(self.app.store.count("plans"), 1)
        time.sleep(0.2)
        self.assertEqual(self.delivery.calls, [])

    def test_preview_with_stale_version(self):
        token = self.login()
        self.call("PATCH", "/preferences", {"expected_version": 1, "style": "mentor"}, token=token)
        status, body = self.preview(token, 1)
        self.assertError(409, body, "VERSION_CONFLICT", 409)


class B06StalePlan(Base):
    def test_expired_plan(self):
        srv = self.srv
        srv.agentnya.settings.plan_ttl = 0
        token = self.login()
        status, body = self.preview(token, 1)
        self.assertEqual(status, 200, body)
        status, err = self.execute(token, body["plan_id"])
        self.assertError(410, err, "PLAN_EXPIRED", 410)
        self.assertEqual(self.app.store.count("operations"), 0)
        self.assertEqual(self.executor.calls, [])

    def test_version_changed_after_preview(self):
        token = self.login()
        status, plan = self.preview(token, 1)
        self.assertEqual(status, 200, plan)
        self.call("PATCH", "/preferences", {"expected_version": 1, "style": "expert"}, token=token)
        status, err = self.execute(token, plan["plan_id"])
        self.assertError(409, err, "VERSION_CONFLICT", 409)
        self.assertEqual(self.app.store.count("operations"), 0)
        self.assertEqual(self.executor.calls, [])

    def test_rights_revoked_after_preview(self):
        token = self.login()
        status, plan = self.preview(token, 1)
        self.assertEqual(status, 200, plan)
        self.app.registry.tenants["agentnya"].actions = ()
        status, err = self.execute(token, plan["plan_id"])
        self.assertError(403, err, "ACTION_NOT_AVAILABLE", 403)
        self.assertEqual(self.app.store.count("operations"), 0)
        self.assertEqual(self.executor.calls, [])


class B07Idempotency(Base):
    def test_same_key_single_operation(self):
        token = self.login()
        status, plan = self.preview(token, 1)
        self.assertEqual(status, 200, plan)
        key = "idem_" + uuid.uuid4().hex
        results = []
        lock = threading.Lock()

        def worker():
            status, body = self.execute(token, plan["plan_id"], key=key)
            with lock:
                results.append((status, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual({status for status, _ in results}, {202}, results)
        op_ids = {body["operation_id"] for _, body in results}
        self.assertEqual(len(op_ids), 1, results)
        validate("Operation", results[0][1])
        self.assertEqual(self.app.store.count("operations"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(DISTINCT turn_id) FROM operations"), 1)
        reserves = self.rows("SELECT * FROM ledger WHERE kind='reserve'")
        self.assertEqual(len(reserves), 1)
        self.poll(token, op_ids.pop())

    def test_same_key_after_restart_and_payload_change(self):
        token = self.login()
        _, plan1 = self.preview(token, 1)
        key = "idem_" + uuid.uuid4().hex
        status, op1 = self.execute(token, plan1["plan_id"], key=key)
        self.assertEqual(status, 202, op1)
        op_id = op1["operation_id"]
        self.poll(token, op_id)

        self.restart()
        status, again = self.execute(token, plan1["plan_id"], key=key)
        self.assertEqual(status, 202, again)
        self.assertEqual(again["operation_id"], op_id)
        self.assertEqual(self.app.store.count("operations"), 1)
        self.assertEqual(len(self.rows("SELECT * FROM ledger WHERE kind='reserve'")), 1)

        _, plan2 = self.preview(token, 1)
        status, err = self.execute(token, plan2["plan_id"], key=key)
        self.assertError(409, err, "IDEMPOTENCY_CONFLICT", 409)
        self.assertEqual(self.app.store.count("operations"), 1)


class B08DuplicatePlan(Base):
    def test_second_key_same_plan_returns_same_operation(self):
        token = self.login()
        _, plan = self.preview(token, 1)
        status, first = self.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, first)
        status, second = self.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, second)
        self.assertEqual(first["operation_id"], second["operation_id"])
        self.assertEqual(self.app.store.count("operations"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(DISTINCT turn_id) FROM operations"), 1)
        self.poll(token, first["operation_id"])
        self.assertEqual(self.app.store.count("operations"), 1)


class B09Budget(Base):
    def test_exhausted_budget_blocks_execution(self):
        token = self.login()
        self.app.registry.tenants["agentnya"].budget_tokens = 1000  # меньше резерва 1200
        status, plan = self.preview(token, 1)
        self.assertEqual(status, 200, plan)  # предпросмотр не тратит
        status, err = self.execute(token, plan["plan_id"])
        self.assertError(429, err, "BUDGET_EXHAUSTED", 429)
        self.assertEqual(self.app.store.count("operations"), 0)
        self.assertEqual(self.app.store.ledger_count(), 0)
        self.assertEqual(self.executor.calls, [])

    def test_unavailable_ledger_fails_closed(self):
        token = self.login()
        _, plan = self.preview(token, 1)

        def boom(*args, **kwargs):
            raise core.BudgetUnavailable()

        self.app.store.budget_reserve = boom  # type: ignore[assignment]
        status, err = self.execute(token, plan["plan_id"])
        self.assertError(503, err, "BUDGET_UNAVAILABLE", 503)
        self.assertEqual(self.app.store.count("operations"), 0)
        self.assertEqual(self.executor.calls, [])


class B10Delivery(Base):
    def test_delivery_timeout_single_execution_no_retry(self):
        self.delivery.mode = "timeout"
        token = self.login()
        _, plan = self.preview(token, 1)
        status, op = self.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, op)
        final = self.poll(token, op["operation_id"])
        self.assertEqual(final["execution_status"], "succeeded")
        self.assertEqual(final["delivery_status"], "unknown")
        self.assertEqual(len(self.executor.calls), 1)
        self.assertEqual(len(self.delivery.calls), 1)
        time.sleep(0.5)
        status, still = self.operation(token, op["operation_id"])
        self.assertEqual(status, 200, still)
        self.assertEqual(still["delivery_status"], "unknown")
        self.assertEqual(len(self.delivery.calls), 1)
        self.assertEqual(self.app.store.count("operations"), 1)
        row = self.rows("SELECT budget_status FROM operations")[0]
        self.assertEqual(row["budget_status"], "settled")

    def test_delivery_failure_marks_failed(self):
        self.delivery.mode = "failed"
        token = self.login()
        _, plan = self.preview(token, 1)
        _, op = self.execute(token, plan["plan_id"])
        final = self.poll(token, op["operation_id"])
        self.assertEqual((final["execution_status"], final["delivery_status"]), ("succeeded", "failed"))
        self.assertEqual(len(self.delivery.calls), 1)


class B11Isolation(Base):
    def test_other_tenant_cannot_touch_data(self):
        token_a = self.login(100500, "agentnya_main", TOKEN_A)
        token_b = self.login(200600, "agentnya_b", TOKEN_B)
        _, plan_a = self.preview(token_a, 1)
        status, op_a = self.execute(token_a, plan_a["plan_id"])
        self.assertEqual(status, 202, op_a)
        self.poll(token_a, op_a["operation_id"])

        # чужой план и операция — как отсутствующие
        status, err = self.execute(token_b, plan_a["plan_id"])
        self.assertError(404, err, "NOT_FOUND", 404)
        status, err = self.operation(token_b, op_a["operation_id"])
        self.assertError(404, err, "NOT_FOUND", 404)

        # настройки независимы
        status, own = self.call("GET", "/preferences", token=token_b)
        self.assertEqual(status, 200, own)
        self.assertEqual(own["version"], 1)
        self.call("PATCH", "/preferences", {"expected_version": 1, "style": "listener"}, token=token_b)
        status, prefs_a = self.call("GET", "/preferences", token=token_a)
        self.assertEqual(prefs_a["style"], "friendly")

        # подделка bot_hint не переносит пользователя в чужого тенанта
        init = make_init_data(100500, TOKEN_A)
        status, err = self.call("POST", "/session", {"init_data": init, "bot_hint": "agentnya_b"})
        self.assertError(401, err, "AUTH_INVALID", 401)

        # бюджеты раздельные
        ledgers = {r["tenant"]: r["s"] for r in self.rows(
            "SELECT tenant, SUM(amount) AS s FROM ledger GROUP BY tenant")}
        self.assertNotIn("agentnya_b", ledgers)
        self.assertIn("agentnya", ledgers)


class B13Validation(Base):
    def test_unknown_action_and_extra_fields(self):
        token = self.login()
        status, body = self.call("POST", "/actions/preview",
                                 {"action_id": "catalog_search",
                                  "expected_preferences_version": 1}, token=token)
        self.assertError(422, body, "INVALID_INPUT", 422)
        status, body = self.call("POST", "/actions/preview",
                                 {"action_id": "style_test",
                                  "expected_preferences_version": 1, "prompt": "свой текст"},
                                 token=token)
        self.assertError(422, body, "INVALID_INPUT", 422)
        status, body = self.call("PATCH", "/preferences",
                                 {"expected_version": 1, "tenant": "agentnya_b"}, token=token)
        self.assertError(422, body, "INVALID_INPUT", 422)
        status, body = self.call("PATCH", "/preferences",
                                 {"expected_version": 1, "style": "rude"}, token=token)
        self.assertError(422, body, "INVALID_INPUT", 422)

    def test_execute_requires_key_and_confirmation(self):
        token = self.login()
        _, plan = self.preview(token, 1)
        status, body = self.call("POST", "/actions/execute",
                                 {"plan_id": plan["plan_id"], "confirmed": True}, token=token)
        self.assertError(422, body, "INVALID_INPUT", 422)
        status, body = self.call("POST", "/actions/execute",
                                 {"plan_id": plan["plan_id"], "confirmed": False}, token=token,
                                 headers={"Idempotency-Key": "key_" + uuid.uuid4().hex})
        self.assertError(422, body, "INVALID_INPUT", 422)
        status, body = self.call("GET", "/nope", token=token)
        self.assertError(404, body, "NOT_FOUND", 404)


class B12RealTelegram(Base):
    def test_requires_production_credentials(self):
        self.skipTest("нужен реальный бот и открытие Mini App в Telegram; "
                      "сценарий описан в tests/MANUAL-B12.md, автоматизация — после доступа")


class B14Catalog(Base):
    def test_full_catalog_deferred(self):
        self.skipTest("полный каталог подключается после первого сквозного сценария "
                      "(решение в README M1)")

class StaticFiles(Base):
    def test_served_assets_and_traversal_blocked(self):
        for path, marker in (("/miniapp/", "Агентня"), ("/miniapp/app.js", "initData"),
                             ("/miniapp/miniapp.css", "mp-card"),
                             ("/assets/agentnya/apple.css", "--acc")):
            status, body = self.fetch_raw(path)
            self.assertEqual(status, 200, path)
            self.assertIn(marker, body, path)
        for path in ("/assets/agentnya/../panel/sidecar.py", "/miniapp/../server/app.py",
                     "/assets/core.py", "/assets/panel/sidecar.py"):
            status, body = self.fetch_raw(path)
            self.assertIn(status, (400, 404), path)


# --- отчёт ----------------------------------------------------------------

SCENARIO_TESTS = {
    "B01": ["B01Auth"],
    "B02": ["B02InitData"],
    "B03": ["B03Storage"],
    "B04": ["B04VersionConflict"],
    "B05": ["B05Preview"],
    "B06": ["B06StalePlan"],
    "B07": ["B07Idempotency"],
    "B08": ["B08DuplicatePlan"],
    "B09": ["B09Budget"],
    "B10": ["B10Delivery"],
    "B11": ["B11Isolation"],
    "B12": ["B12RealTelegram"],
    "B13": ["B13Validation"],
    "B14": ["B14Catalog"],
}


class ReportResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = {}
        self.details = {}

    def _record(self, test, status, detail=""):
        members = [t.strip() for t in test.id().split(".")]
        cls = members[-2]
        for scenario, classes in SCENARIO_TESTS.items():
            if cls in classes:
                self.records[scenario] = status
                self.details.setdefault(scenario, []).append(detail or test.id())
                break

    def addSuccess(self, test):
        super().addSuccess(test)
        self._record(test, "passed", f"{test._testMethodName}: OK")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._record(test, "failed", f"{test._testMethodName}: {err[1]}")

    def addError(self, test, err):
        super().addError(test, err)
        self._record(test, "failed", f"{test._testMethodName}: {err[1]}")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._record(test, "skipped", f"{test._testMethodName}: {reason}")


def write_report(records, details, ran: int, failures: int, path: str) -> None:
    scenarios = []
    for sid in sorted(FIXTURES):
        status = records.get(sid, "not_run")
        scenarios.append({
            "id": sid,
            "scenario": FIXTURES[sid]["scenario"],
            "status": status,
            "checks": details.get(sid, []),
        })
    report = {
        "generated_at": iso_now(),
        "contract": "miniapp API v0.1",
        "contract_commit": os.environ.get("AGENTNYA_CONTRACT_COMMIT", "c61912b"),
        "runner": "tests/test_m1.py",
        "tests_run": ran,
        "tests_failed": failures,
        "passed": sum(1 for s in scenarios if s["status"] == "passed"),
        "skipped": sum(1 for s in scenarios if s["status"] == "skipped"),
        "not_run": sum(1 for s in scenarios if s["status"] == "not_run"),
        "scenarios": scenarios,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"\nОтчёт: {path} — пройдено {report['passed']}, пропущено {report['skipped']}, "
          f"не запускалось {report['not_run']} из 14")


def load_selected(argv):
    ids = {a.upper() for a in argv if a.upper() in SCENARIO_TESTS}
    if not ids:
        return None
    names = [n for sid in ids for n in SCENARIO_TESTS[sid]]
    suite = unittest.TestSuite()
    loader = unittest.defaultTestLoader
    for name in names:
        suite.addTests(loader.loadTestsFromName(f"{__name__}.{name}"))
    return suite


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    suite = load_selected(argv)
    if suite is None:
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = ReportResult(stream=_WritelnDecorator(sys.stdout), descriptions=True, verbosity=2)
    suite.run(result)
    report_path = os.path.join(ROOT, "tests", "report-b01-b14.json")
    write_report(result.records, result.details, result.testsRun, len(result.failures) + len(result.errors),
                 report_path)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())

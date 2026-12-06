"""Тесты R07–R10: порядок «сначала намерение, потом деньги», права в момент
исполнения, фактические адаптеры Олимпа и строгость контракта.

Запуск: python3 tests/test_r07_r10.py
Двойники не обращаются к сети: транспорты `SidecarBudget` и `HermesExecutor`
подменяются функцией-opener, которая проверяет маршрут, тело и заголовки.
"""

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import core  # noqa: E402
import test_m1  # noqa: E402
from test_m1 import BOT_A, TOKEN_A, TOKEN_B, Base, Harness  # noqa: E402

os.environ.setdefault("TEST_TOKEN_A", TOKEN_A)
os.environ.setdefault("TEST_TOKEN_B", TOKEN_B)


# --- двойники, которые пишут историю вызовов --------------------------------

class OrderedBudget(core.BudgetGateway):
    """Запоминает порядок вызовов и состояние базы в момент резерва."""

    def __init__(self):
        self.log: list[tuple[str, str]] = []
        self.store = None
        self.reserves = 0

    def precheck(self, ctx, est_tokens):
        self.log.append(("precheck", ctx.operation_id if hasattr(ctx, "operation_id") else ""))

    def reserve(self, req):
        self.reserves += 1
        durable = self.store.one("SELECT * FROM operations WHERE operation_id=?",
                                 (req.operation_id,)) if self.store else None
        self.log.append(("reserve", "durable" if durable else "missing"))
        return req.est_tokens

    def settle(self, req):
        self.log.append(("settle", req.turn_id))

    def release(self, ctx, operation_id, turn_id):
        self.log.append(("release", operation_id))


class RevokingBudget(OrderedBudget):
    """После резерва отзывает право на действие — до прогона агента."""

    def __init__(self, registry, raw):
        super().__init__()
        self.registry = registry
        self.raw = raw
        self.revoked = False

    def reserve(self, req):
        result = super().reserve(req)
        if not self.revoked:
            self.revoked = True
            self.registry.apply(self.raw)
        return result


class SleepyExecutor(core.Executor):
    """Медленный прогон: нужен, чтобы аренда истекла посреди работы."""

    def __init__(self, delay=0.0):
        self.calls = 0
        self.delay = delay

    def run(self, request):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return core.ExecResult(text="ответ", tokens=11, model="test-model")


# --- R07: durable-намерение раньше денег ------------------------------------

class R07Order(Base):
    def fresh(self, **kwargs):
        h = Harness(registry=self.h.registry_raw, **kwargs)
        self.addCleanup(h.close)
        return h

    def wait_settled(self, h, token, operation_id, field="budget_status", want="settled"):
        deadline = time.time() + 10
        while time.time() < deadline:
            op = h.operation(token, operation_id)
            if op[field] == want:
                return op
            time.sleep(0.02)
        return h.operation(token, operation_id)

    def test_r07_reserve_sees_existing_operation(self):
        budget = OrderedBudget()
        self.h = self.fresh(budget=budget)
        budget.store = self.h.store
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        self.h.wait_operation(token, data["operation_id"])
        kinds = [name for name, _ in budget.log if name != "precheck"]
        self.assertEqual(kinds[0], "reserve", budget.log)
        first_reserve = next(entry for entry in budget.log if entry[0] == "reserve")
        self.assertEqual(first_reserve[1], "durable", "резерв раньше записи намерения")
        self.assertIn("settle", kinds)

    def test_r07_budget_status_starts_not_reserved(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        row = self.h.store.one("SELECT budget_status FROM operations WHERE operation_id=?",
                               (data["operation_id"],))
        self.assertIn(row["budget_status"], ("not_reserved", "reserved"))

    def test_r07_second_key_writes_alias(self):
        """Второй ключ на тот же план: та же операция, а не 404."""
        token = self.h.login()
        plan = self.h.preview(token)
        status, first = self.h.execute(token, plan["plan_id"], key="key-one-abcdefgh")
        self.assertEqual(status, 202, first)
        status, second = self.h.execute(token, plan["plan_id"], key="key-two-abcdefgh")
        self.assertEqual(status, 202, second)
        self.assertEqual(first["operation_id"], second["operation_id"])
        rows = self.h.store.all("SELECT key FROM idempotency WHERE operation_id=?",
                                (first["operation_id"],))
        self.assertEqual({r["key"] for r in rows}, {"key-one-abcdefgh", "key-two-abcdefgh"})

    def test_r07_unknown_reserve_blocks_and_records_reconcile(self):
        class UnknownBudget(core.BudgetGateway):
            def reserve(self, req):
                raise core.BudgetUnknown("сеть оборвалась")

        self.h = self.fresh(budget=UnknownBudget())
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.wait_settled(self.h, token, data["operation_id"], "budget_status", "unknown")
        self.assertEqual(op["execution_status"], "accepted")
        self.assertEqual(op["budget_status"], "unknown")
        job = self.h.store.one("SELECT state, note FROM jobs WHERE operation_id=?",
                               (data["operation_id"],))
        self.assertEqual((job["state"], job["note"]), ("blocked", "reserve_unknown"))
        kinds = [r["kind"] for r in self.h.store.all(
            "SELECT kind FROM reconcile WHERE operation_id=?", (data["operation_id"],))]
        self.assertIn("reserve", kinds)

    def test_r07_queue_bound_refuses_new_work(self):
        self.h.service.queue_max = 0
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 503, data)
        self.assertEqual(data["code"], "SERVICE_UNAVAILABLE")

    def test_r07_settle_and_messages_keep_turn_id(self):
        budget = OrderedBudget()
        self.h = self.fresh(budget=budget)
        budget.store = self.h.store
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        self.h.wait_operation(token, data["operation_id"])
        turn_id = self.h.store.one("SELECT turn_id FROM operations WHERE operation_id=?",
                                   (data["operation_id"],))["turn_id"]
        settles = [arg for name, arg in budget.log if name == "settle"]
        self.assertEqual(settles, [turn_id])


# --- R08: права перепроверяются до каждого шага -----------------------------

class R08Access(Base):
    def test_r08_revoked_action_blocks_accept(self):
        token = self.h.login()
        plan = self.h.preview(token)
        raw = json.loads(json.dumps(self.h.registry_raw))
        raw["tenants"][test_m1.TENANT_A]["actions"] = []
        self.h.registry.apply(raw)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 403, data)
        self.assertEqual(data["code"], "ACTION_NOT_AVAILABLE")
        self.assertEqual(len(self.h.store.all("SELECT * FROM operations")), 0)

    def test_r08_revoked_action_after_reserve_stops_execution(self):
        raw = json.loads(json.dumps(self.h.registry_raw))
        budget = RevokingBudget(registry=None, raw=raw)
        executor = SleepyExecutor()
        self.h = Harness(registry=self.h.registry_raw, budget=budget, executor=executor)
        self.addCleanup(self.h.close)
        budget.registry = self.h.registry
        token = self.h.login()
        plan = self.h.preview(token)
        raw["tenants"][test_m1.TENANT_A]["actions"] = []
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["execution_status"], "failed")
        self.assertEqual(op["error_code"], "ACTION_NOT_AVAILABLE")
        self.assertEqual(op["budget_status"], "unknown", "резерв был — нельзя писать not_reserved")
        self.assertEqual(executor.calls, 0, "агент не должен вызываться без права")
        kinds = [r["kind"] for r in self.h.store.all(
            "SELECT kind FROM reconcile WHERE operation_id=?", (data["operation_id"],))]
        self.assertIn("reserve_hold", kinds)

    def test_r08_binding_change_kills_session(self):
        token = self.h.login()
        raw = json.loads(json.dumps(self.h.registry_raw))
        raw["users"][test_m1.BOT_A][test_m1.USER_A]["chat_id"] = 777001
        self.h.registry.apply(raw)
        status, data, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token)
        self.assertEqual(status, 401, data)
        self.assertEqual(data["code"], "AUTH_INVALID")

    def test_r08_registry_refresh_uses_trusted_provider(self):
        raw = json.loads(json.dumps(self.h.registry_raw))
        raw["users"][test_m1.BOT_A][test_m1.USER_A]["status"] = "revoked"
        self.h.registry.set_provider(lambda: raw)
        token = self.h.login()
        status, data, _ = self.h.request("GET", "/api/miniapp/v1/me", token=token)
        self.assertEqual(status, 401, data)

    def test_r08_empty_actions_is_not_defaulted(self):
        raw = json.loads(json.dumps(self.h.registry_raw))
        raw["tenants"][test_m1.TENANT_A]["actions"] = []
        registry = core.Registry.from_dict(raw)
        self.assertEqual(registry.tenant(test_m1.TENANT_A).actions, ())


# --- R09: адаптеры по фактическому контракту --------------------------------

class FakeSidecar:
    """Запоминает запросы так же, как их отправляет SidecarBudget."""

    def __init__(self, responses=None):
        self.requests: list[tuple[str, str, dict]] = []
        self.responses = responses or {}

    def __call__(self, method, path, body):
        self.requests.append((method, path, dict(body)))
        if path in self.responses:
            value = self.responses[path]
            if isinstance(value, Exception):
                raise value
            return value
        # Ответы по фактическому контракту панели: у /budget/reserve и /messages
        # есть `ok`, у /usage его нет вовсе — успех там подтверждается суммой.
        return {"/budget/reserve": {"ok": True, "est_usd": 0.0042},
                "/usage": {"cost_usd": 0.0021},
                "/messages": {"ok": True, "id": 7}}.get(path, {"ok": True})


class R09SidecarBudget(unittest.TestCase):
    def make(self, responses=None):
        fake = FakeSidecar(responses)
        budget = core.SidecarBudget("http://127.0.0.1:8791", opener=fake)
        budget.configured = True
        return budget, fake

    def test_r09_reserve_uses_panel_contract(self):
        budget, fake = self.make()
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        budget.reserve(core.ReserveRequest(ctx, "op-1", "turn-1", 1200, "gpt-4o-mini"))
        method, path, body = fake.requests[0]
        self.assertEqual((method, path), ("POST", "/budget/reserve"))
        self.assertEqual(set(body), {"turn_id", "model",
                                     "est_input_tokens", "est_output_tokens"})
        self.assertEqual(body["turn_id"], "turn-1")
        self.assertEqual(body["est_input_tokens"], 1200)
        # Верхняя оценка выхода передаётся явно: с нулём панель бронирует только вход.
        self.assertGreater(body["est_output_tokens"], 0)

    def test_r09_reserve_requires_positive_ok(self):
        for response, expected in (
            ({"ok": False}, core.BudgetUnavailable),
            ({}, core.BudgetUnavailable),
            ({"ok": "yes"}, core.BudgetUnavailable),
            ({"ok": 1}, core.BudgetUnavailable),
            # Бронь подтверждена, но верхняя оценка не пришла: цена неизвестна.
            ({"ok": True}, core.BudgetUnknown),
            ({"ok": True, "est_usd": 0}, core.BudgetUnknown),
        ):
            budget, _ = self.make({"/budget/reserve": response})
            ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
            with self.assertRaises(expected):
                budget.reserve(core.ReserveRequest(ctx, "op-1", "turn-1", 10, "m"))

    def test_r09_unknown_answers_are_not_success(self):
        budget, _ = self.make({"/budget/reserve": {"detail": "timeout"}})
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        with self.assertRaises(core.BudgetUnavailable):
            budget.reserve(core.ReserveRequest(ctx, "op-1", "turn-1", 10, "m"))

    def test_r09_usage_requires_cost_not_flag(self):
        # `/usage` в панели отвечает суммой и без `ok`: пустой ответ — не успех.
        for response in ({}, {"ok": True}, {"cost_usd": "0.01"}, {"cost_usd": -1}):
            budget, _ = self.make({"/usage": response})
            ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
            with self.assertRaises(core.BudgetUnknown):
                budget.settle(core.TurnReport(
                    ctx=ctx, operation_id="op-1", turn_id="turn-9", model="m",
                    cache_hit_tokens=1, cache_miss_tokens=2, completion_tokens=3,
                    user_chars=1, answer_chars=1))

    def test_r09_messages_requires_ok_and_id(self):
        for response in ({}, {"ok": True}, {"id": 7}, {"ok": True, "id": "7"}):
            budget, _ = self.make({"/messages": response})
            ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
            with self.assertRaises(core.BudgetUnknown):
                budget.settle(core.TurnReport(
                    ctx=ctx, operation_id="op-1", turn_id="turn-9", model="m",
                    cache_hit_tokens=1, cache_miss_tokens=2, completion_tokens=3,
                    user_chars=1, answer_chars=1))

    def test_r09_settle_reports_usage_and_message_with_same_turn(self):
        budget, fake = self.make()
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        budget.settle(core.TurnReport(
            ctx=ctx, operation_id="op-1", turn_id="turn-9", model="gpt-4o-mini",
            cache_hit_tokens=5, cache_miss_tokens=7, completion_tokens=13,
            user_chars=100, answer_chars=200))
        paths = [path for _, path, _ in fake.requests]
        self.assertEqual(paths, ["/usage", "/messages"])
        usage = fake.requests[0][2]
        self.assertEqual(usage["turn_id"], "turn-9")
        self.assertEqual((usage["cache_hit_tokens"], usage["cache_miss_tokens"],
                          usage["completion_tokens"]), (5, 7, 13))
        message = fake.requests[1][2]
        self.assertEqual(message["channel"], "miniapp")
        self.assertEqual((message["user_chars"], message["answer_chars"]), (100, 200))

    def test_r09_no_release_endpoint_invented(self):
        budget, _ = self.make()
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        with self.assertRaises(NotImplementedError):
            budget.release(ctx, "op-1", "turn-1")
        self.assertFalse(budget.release_supported)

    def test_r09_missing_token_means_not_configured(self):
        budget = core.SidecarBudget("http://127.0.0.1:8791", "SIDECAR_TOKEN_UNSET_IN_TEST")
        self.assertFalse(budget.configured)


class FakeHermes:
    def __init__(self, run_states, create=None):
        self.requests: list[tuple[str, str, dict]] = []
        self.states = list(run_states)
        self.create = create or {"status": 202, "body": {"run_id": "run-1",
                                                         "status": "queued"}}

    def __call__(self, method, path, body, headers):
        self.requests.append((method, path, dict(body)))
        if method == "POST":
            return self.create["status"], self.create["body"]
        return 200, (self.states.pop(0) if self.states else {"status": "running"})


class R09HermesExecutor(unittest.TestCase):
    def test_r09_executor_uses_runs_api(self):
        fake = FakeHermes([
            {"status": "running"},
            {"status": "succeeded", "output": {"text": "готово"},
             # Формат `_run_usage` API-сервера Hermes, а модель — из `runtime`.
             "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                       "cache_read_tokens": 4, "cache_write_tokens": 0},
             "runtime": {"provider": "deepseek", "model": "m1"}},
        ])
        executor = core.HermesExecutor("http://127.0.0.1:8799", opener=fake,
                                       poll_interval=0)
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        result = executor.run(core.ExecRequest(ctx, "op-1", "turn-1", "style_test",
                                               "промпт", {"style": "friendly"}))
        self.assertEqual(result.text, "готово")
        self.assertEqual(result.tokens, 15)
        self.assertEqual(result.model, "m1")
        self.assertEqual(result.usage["cache_read_tokens"], 4)
        self.assertEqual(fake.requests[0][:2], ("POST", "/v1/runs"))
        self.assertEqual(fake.requests[1][:2], ("GET", "/v1/runs/run-1"))

    def test_r09_missing_usage_is_unknown_not_zero(self):
        fake = FakeHermes([{"status": "succeeded", "output": "текст"}])
        executor = core.HermesExecutor("http://127.0.0.1:8799", opener=fake, poll_interval=0)
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        result = executor.run(core.ExecRequest(ctx, "op-1", "turn-2", "style_test", "p", {}))
        self.assertIsNone(result.tokens)

    def test_r09_failed_run_is_known_error(self):
        fake = FakeHermes([{"status": "failed", "error": "boom"}])
        executor = core.HermesExecutor("http://127.0.0.1:8799", opener=fake, poll_interval=0)
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        with self.assertRaises(core.ExecutorError) as caught:
            executor.run(core.ExecRequest(ctx, "op-1", "turn-3", "style_test", "p", {}))
        self.assertFalse(caught.exception.unknown)

    def test_r09_timeout_is_unknown_and_not_retried(self):
        fake = FakeHermes([{"status": "running"}] * 3)
        executor = core.HermesExecutor("http://127.0.0.1:8799", opener=fake,
                                       timeout=0.01, poll_interval=0)
        ctx = core.Ctx("t1", "typhon", "1001", "bot_a", 1001)
        with self.assertRaises(core.ExecutorError) as caught:
            executor.run(core.ExecRequest(ctx, "op-1", "turn-4", "style_test", "p", {}))
        self.assertTrue(caught.exception.unknown)
        creates = [r for r in fake.requests if r[0] == "POST"]
        self.assertEqual(len(creates), 1, "повторный платный прогон запрещён")


# --- R10: контракт, health, готовность --------------------------------------

class R10Contract(Base):
    def test_r10_health_is_exact_route_and_method(self):
        status, data, _ = self.h.request("GET", "/health")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["mode"], "demo")
        self.assertFalse(data["ready"])
        self.assertEqual(data["status"], "degraded")
        self.assertIn("checks", data)
        self.assertFalse(data["checks"]["delivery"])
        for method, path in (("POST", "/health"), ("GET", "/health/detailed"),
                             ("GET", "/healthz")):
            status, data, _ = self.h.request(method, path)
            self.assertEqual(status, 404, (method, path, data))

    def test_r10_live_readiness_requires_all_dependencies(self):
        class OkExecutor(core.Executor):
            configured = True

            def run(self, request):
                return core.ExecResult(text="x", tokens=1)

        class OkDelivery(core.Delivery):
            configured = True

            def send(self, ctx, text, operation_id):
                return core.DeliveryResult(state="sent", message_id=1)

        service = self.h.service
        service.demo = False
        service.executor = OkExecutor()
        service.delivery = OkDelivery()
        service.budget = OrderedBudget()
        self.assertTrue(service.readiness()["ready"])
        service.budget.configured = False
        self.assertFalse(service.readiness()["ready"])
        self.assertEqual(service.readiness()["mode"], "live")

    def test_r10_preferences_sync_confirms_after_success(self):
        token = self.h.login()
        self.h.save_style(token, style="expert")      # версия 1 — есть что подтверждать
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        self.h.wait_operation(token, data["operation_id"])
        prefs = self.h.prefs(token)
        # Доставки не было (демо-канал), значит и подтверждения нет: «применено»
        # выдаётся только по факту отправки в чат, а не по успешному прогону.
        self.assertIsNone(prefs["applied_version"])
        self.assertEqual(prefs["application_status"], "pending_delivery")

    def test_r10_lease_takeover_midrun_is_unknown_for_execution(self):
        # Аренда продлевается, пока идёт прогон, поэтому «истёк таймаут» больше не
        # потеря аренды. Потеря — это когда задание забрал другой работник: проверим
        # именно это, и что повторного прогона нет.
        executor = SleepyExecutor(delay=0.3)
        self.h = Harness(registry=self.h.registry_raw, executor=executor)
        self.addCleanup(self.h.close)
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        deadline = time.time() + 5
        while time.time() < deadline:
            if executor.calls:
                break
            time.sleep(0.02)
        self.assertTrue(executor.calls, "прогон не начался")
        with self.h.service.store.tx() as conn:
            conn.execute("UPDATE jobs SET lease_owner='other-worker', attempts=attempts+1,"
                         " lease_until=? WHERE operation_id=?",
                         (time.time() + 0.05, data["operation_id"]))
        # Старый работник пишет результат, но аренды уже нет — запись обязана не пройти.
        deadline = time.time() + 5
        while time.time() < deadline:
            with self.h.service.store.tx() as conn:
                rows = conn.execute("SELECT kind FROM reconcile WHERE operation_id=?",
                                    (data["operation_id"],)).fetchall()
            if rows:
                break
            time.sleep(0.02)
        self.assertIn("execution", [r["kind"] for r in rows],
                      "потеря аренды должна уйти в сверку, а не в тишину")
        # Задание забирает новый владелец: исход прогона неизвестен, повтор запрещён.
        self.h.service.recover()
        op = self.h.wait_operation(token, data["operation_id"], timeout=10)
        self.assertEqual(op["execution_status"], "failed")
        self.assertEqual(op["error_code"], "EXECUTION_UNKNOWN")
        self.assertEqual(op["budget_status"], "unknown")
        self.assertEqual(executor.calls, 1, "повторного платного прогона быть не должно")
        self.assertEqual(op["execution_status"], "failed")
        self.assertEqual(op["error_code"], "EXECUTION_UNKNOWN")
        self.assertEqual(op["budget_status"], "unknown")
        self.assertEqual(executor.calls, 1, "прерванный прогон не повторяется")

    def test_r10_demo_marks_delivery_not_started(self):
        token = self.h.login()
        plan = self.h.preview(token)
        status, data = self.h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = self.h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["delivery_status"], "not_started")




# --- R11–R13: готовность, run_id, режим базы, evidence, доставка -------------

class ToggleExecutor(core.Executor):
    """Исполнитель, у которого готовность и колбэк старта управляются тестом."""

    def __init__(self):
        self.calls: list[str] = []
        self.ready = True
        self.run_id = "run-from-api"

    def probe(self) -> bool:
        return self.ready

    def run(self, request, on_started=None):
        self.calls.append(request.operation_id)
        if on_started is not None:
            on_started(self.run_id)
        usage = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10,
                 "cache_read_tokens": 0, "cache_write_tokens": 0}
        return core.ExecResult(text="ответ", tokens=7, model="test-model", usage=usage)


class R11ReadyGate(Base):
    def live(self, executor, delivery=None, budget=None):
        h = Harness(registry=self.h.registry_raw, demo=False, executor=executor,
                    delivery=delivery or test_m1.RecordingDelivery("sent"),
                    budget=budget or OrderedBudget())
        self.addCleanup(h.close)
        return h

    def test_r11_execute_not_ready_spends_nothing(self):
        executor = ToggleExecutor()
        executor.ready = False
        budget = OrderedBudget()
        h = self.live(executor, budget=budget)
        token = h.login()
        plan = h.preview(token)
        status, data = h.execute(token, plan["plan_id"])
        # В live без подтверждённой готовности приём платного действия закрыт.
        self.assertEqual(status, 503, data)
        self.assertEqual(budget.reserves, 0, "резерв не должен запрашиваться")
        self.assertEqual(executor.calls, [], "прогон агента не должен начинаться")

    def test_r11_repeat_of_known_operation_reads_while_not_ready(self):
        executor = ToggleExecutor()
        budget = OrderedBudget()
        h = self.live(executor, budget=budget)
        token = h.login()
        plan = h.preview(token)
        status, data = h.execute(token, plan["plan_id"], key="k-repeat-0000000001")
        self.assertEqual(status, 202, data)
        op_id = data["operation_id"]
        h.wait_operation(token, op_id)
        executor.ready = False           # зависимость упала после приёма
        status, again = h.execute(token, plan["plan_id"], key="k-repeat-0000000001")
        self.assertIn(status, (200, 202), again)      # повтор читается, не платит
        self.assertEqual(again["operation_id"], op_id)
        self.assertEqual(again["execution_status"], "succeeded")
        self.assertEqual(len(executor.calls), 1, "повтор не должен запускать агента")
        self.assertEqual(budget.reserves, 1, "повтор не должен брать вторую бронь")

    def test_r11_run_id_saved_right_after_accept(self):
        executor = ToggleExecutor()
        h = self.live(executor)
        token = h.login()
        plan = h.preview(token)
        status, data = h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        h.wait_operation(token, data["operation_id"])
        row = h.store.one("SELECT run_id FROM operations WHERE operation_id=?",
                          (data["operation_id"],))
        self.assertEqual(row["run_id"], executor.run_id)

    def test_r12_one_db_one_mode(self):
        store = core.Store(os.path.join(self.h.tmp, "mode.sqlite3"))
        store.bind_mode("live")
        store.close()
        other = core.Store(os.path.join(self.h.tmp, "mode.sqlite3"))
        self.addCleanup(other.close)
        with self.assertRaises(SystemExit):
            other.bind_mode("demo")      # demo в живой базе не поднимается
        other.bind_mode("live")          # своя метка по-прежнему принимается

    def test_r13_cleanup_keeps_unknown_evidence(self):
        h = self.live(ToggleExecutor())
        token = h.login()
        plan = h.preview(token)
        status, data = h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op_id = data["operation_id"]
        h.wait_operation(token, op_id)
        with h.store.tx() as conn:
            conn.execute("UPDATE operations SET budget_status='unknown', updated_at=1"
                         " WHERE operation_id=?", (op_id,))
            conn.execute("INSERT INTO reconcile(operation_id, kind, detail, created_at)"
                         " VALUES(?, 'usage', 'нет данных', 1)", (op_id,))
        h.service.cleanup()
        left = h.store.one("SELECT 1 FROM operations WHERE operation_id=?", (op_id,))
        self.assertIsNotNone(left, "нельзя удалять evidence до закрытия сверки")
        with h.store.tx() as conn:
            conn.execute("UPDATE reconcile SET resolved_at=2 WHERE operation_id=?", (op_id,))
            conn.execute("UPDATE operations SET budget_status='settled' WHERE operation_id=?",
                         (op_id,))
        h.service.cleanup()
        self.assertIsNone(h.store.one("SELECT 1 FROM operations WHERE operation_id=?", (op_id,)))

    def test_r12_delivery_unknown_keeps_prefs_pending(self):
        delivery = test_m1.RecordingDelivery("unknown")
        h = self.live(ToggleExecutor(), delivery=delivery)
        token = h.login()
        plan = h.preview(token)
        status, data = h.execute(token, plan["plan_id"])
        self.assertEqual(status, 202, data)
        op = h.wait_operation(token, data["operation_id"])
        self.assertEqual(op["delivery_status"], "unknown")
        kinds = [r["kind"] for r in h.store.all("SELECT kind FROM reconcile WHERE operation_id=?",
                                                (data["operation_id"],))]
        self.assertIn("delivery", kinds)
        # Настройки не подтверждаются без доставки: «применено» без отправки не ставится.
        rows = h.store.all("SELECT applied_version FROM preferences"
                           " WHERE application_status='applied'")
        self.assertEqual([dict(r) for r in rows], [], "applied без доставки не ставится")


if __name__ == "__main__":
    unittest.main(verbosity=2)

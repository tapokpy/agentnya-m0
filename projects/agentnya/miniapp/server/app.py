"""WSGI-приложение Mini App M1: /api/miniapp/v1 по контракту v0.1 + отдача web/.

Запуск: python3 server/app.py --port 8089 --db /tmp/agentnya.sqlite3
Испытания: python3 tests/test_m1.py
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sys
import threading
import time
import traceback
import uuid
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import (  # noqa: E402
    App, ApiError, AuthError, BudgetUnavailable, Registry, Settings, Store,
    build_prompt, iso, verify_init_data,
)

API_PREFIX = "/api/miniapp/v1"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
IDEM_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
STYLES = {"friendly", "business", "mentor", "expert", "listener"}
DETAILS = {"auto", "brief", "detailed"}
MAX_BODY = 64 * 1024

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "..", "web")
SITE_DIR = os.path.abspath(
    os.environ.get("AGENTNYA_SITE_DIR", os.path.join(HERE, "..", "..", "..", "..", "sites", "agentnya"))
)


def prefs_payload(row) -> dict:
    return {
        "style": row["style"],
        "detail": row["detail"],
        "custom_style": row["custom_style"],
        "version": int(row["version"]),
        "applied_version": int(row["applied_version"]) if row["applied_version"] is not None else None,
        "application_status": row["application_status"],
    }


def op_payload(row) -> dict:
    return {
        "operation_id": row["operation_id"],
        "execution_status": row["execution_status"],
        "delivery_status": row["delivery_status"],
        "budget_status": row["budget_status"],
        "error_code": row["error_code"],
        "updated_at": iso(row["updated_at"]),
    }


class MiniappApp:
    def __init__(self, app: App):
        self.app = app

    # --- инфраструктура ---

    def __call__(self, environ, start_response):
        request_id = self._request_id(environ)
        try:
            status, payload, headers = self._route(environ, request_id)
        except ApiError as exc:
            status, payload = exc.status, {
                "code": exc.code, "message": exc.message,
                "retryable": exc.code in {"BUDGET_EXHAUSTED", "BUDGET_UNAVAILABLE", "RATE_LIMITED",
                                          "SERVICE_UNAVAILABLE", "INTERNAL_ERROR"},
                "request_id": request_id,
            }
        except Exception:  # noqa: BLE001 — наружу только контрактная ошибка
            traceback.print_exc()
            status, payload = 500, {"code": "INTERNAL_ERROR", "message": "Внутренняя ошибка",
                                    "retryable": True, "request_id": request_id}
        if isinstance(payload, bytes):
            hdrs = list(headers) + [("Content-Length", str(len(payload))), ("X-Request-Id", request_id)]
            start_response(f"{status} {self._reason(status)}", hdrs)
            return [payload]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = [("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Request-Id", request_id)]
        start_response(f"{status} {self._reason(status)}", hdrs)
        return [body]

    @staticmethod
    def _reason(status: int) -> str:
        return {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized",
                403: "Forbidden", 404: "Not Found", 409: "Conflict", 410: "Gone",
                422: "Unprocessable Entity", 429: "Too Many Requests", 500: "Internal Server Error",
                503: "Service Unavailable"}.get(status, "OK")

    def _request_id(self, environ) -> str:
        given = environ.get("HTTP_X_REQUEST_ID", "")
        return given if REQUEST_ID_RE.match(given or "") else uuid.uuid4().hex

    def _read_json(self, environ, allowed: set[str]) -> dict:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise ApiError("INVALID_INPUT", "Некорректная длина запроса")
        if length > MAX_BODY:
            raise ApiError("INVALID_INPUT", "Слишком большой запрос")
        raw = environ["wsgi.input"].read(length) if length else b""
        if not raw:
            raise ApiError("INVALID_INPUT", "Пустое тело запроса")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError("INVALID_INPUT", "Тело запроса должно быть JSON")
        if not isinstance(body, dict):
            raise ApiError("INVALID_INPUT", "Тело запроса должно быть объектом")
        extra = set(body) - allowed
        if extra:
            raise ApiError("INVALID_INPUT", f"Лишние поля: {', '.join(sorted(extra))}")
        return body

    def _auth(self, environ):
        header = environ.get("HTTP_AUTHORIZATION", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        row = self.app.store.session(token)
        if not row:
            raise AuthError("AUTH_INVALID", "Сессия недействительна, откройте приложение заново")
        return row

    def _tenant(self, tenant_id: str):
        return self.app.tenant(tenant_id)

    # --- маршруты ---

    def _route(self, environ, request_id):
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET").upper()
        if path.startswith(API_PREFIX):
            sub = path[len(API_PREFIX):] or "/"
            handler = self._api_route(method, sub)
            if handler:
                return handler(environ, request_id)
            raise ApiError("NOT_FOUND", "Такого метода нет")
        return self._static(path, method)

    def _api_route(self, method, sub):
        table = {
            ("POST", "/session"): self.h_session,
            ("GET", "/me"): self.h_me,
            ("GET", "/preferences"): self.h_get_prefs,
            ("PATCH", "/preferences"): self.h_patch_prefs,
            ("POST", "/actions/preview"): self.h_preview,
            ("POST", "/actions/execute"): self.h_execute,
        }
        if (method, sub) in table:
            return table[(method, sub)]
        if method == "GET" and sub.startswith("/actions/"):
            return lambda env, rid: self.h_operation(env, rid, sub[len("/actions/"):])
        return None

    def h_session(self, environ, request_id):
        body = self._read_json(environ, {"init_data", "bot_hint"})
        bot_hint = body.get("bot_hint")
        init_data = body.get("init_data")
        if not isinstance(bot_hint, str) or not isinstance(init_data, str):
            raise ApiError("INVALID_INPUT", "Нужны init_data и bot_hint")
        self.app.check_rate("session:" + (environ.get("REMOTE_ADDR") or "-"))

        token = self.app.registry.bot_token(bot_hint)
        if not token:
            raise AuthError("AUTH_INVALID", "Не удалось проверить данные Telegram")
        claims = verify_init_data(init_data, token, now=self.app.clock(),
                                  max_age=self.app.settings.init_data_max_age)
        user = self.app.registry.user(claims["telegram_id"])
        if not user:
            raise ApiError("FORBIDDEN", "Учётная запись не подключена к Агентне")
        if self.app.store.seen_nonce(init_data):
            raise AuthError("AUTH_REPLAY", "Данные Telegram уже использованы, откройте приложение заново")

        self.app.store.upsert_user(user)
        access = self.app.store.create_session(user.telegram_id, user.tenant, self.app.settings.session_ttl)
        return 200, {"access_token": access, "token_type": "Bearer",
                     "expires_in": self.app.settings.session_ttl}, []

    def h_me(self, environ, request_id):
        sess = self._auth(environ)
        tenant = self._tenant(sess["tenant"])
        action_ok = "style_test" in tenant.actions
        available = action_ok and self.app.store.budget_used(tenant.id) < tenant.budget_tokens
        user = self.app.store.user(sess["telegram_id"])
        return 200, {
            "agent_name": (user["agent_name"] if user else tenant.agent_name),
            "capabilities": {"preferences": True, "style_test": action_ok},
            "service_status": "available" if available else ("degraded" if action_ok else "unavailable"),
        }, []

    def h_get_prefs(self, environ, request_id):
        sess = self._auth(environ)
        return 200, prefs_payload(self.app.store.prefs(sess["telegram_id"])), []

    def h_patch_prefs(self, environ, request_id):
        sess = self._auth(environ)
        body = self._read_json(environ, {"style", "detail", "custom_style", "expected_version",
                                         "reset_style"})
        expected = body.get("expected_version")
        if not isinstance(expected, int) or isinstance(expected, bool):
            raise ApiError("INVALID_INPUT", "Нужно целое expected_version")
        if "style" in body and body["style"] not in STYLES:
            raise ApiError("INVALID_INPUT", "Неизвестный стиль")
        if "detail" in body and body["detail"] not in DETAILS:
            raise ApiError("INVALID_INPUT", "Неизвестная детализация")
        if "custom_style" in body and (not isinstance(body["custom_style"], str)
                                       or len(body["custom_style"]) > 200):
            raise ApiError("INVALID_INPUT", "Пожелания к стилю — строка до 200 знаков")
        if "reset_style" in body and not isinstance(body["reset_style"], bool):
            raise ApiError("INVALID_INPUT", "reset_style — булево значение")
        row = self.app.store.patch_prefs(sess["telegram_id"], expected, body)
        return 200, prefs_payload(row), []

    def h_preview(self, environ, request_id):
        sess = self._auth(environ)
        body = self._read_json(environ, {"action_id", "expected_preferences_version"})
        action_id = body.get("action_id")
        expected = body.get("expected_preferences_version")
        if action_id != "style_test":
            raise ApiError("INVALID_INPUT", "Такого действия нет в этой версии приложения")
        if not isinstance(expected, int) or isinstance(expected, bool):
            raise ApiError("INVALID_INPUT", "Нужно целое expected_preferences_version")

        tenant = self._tenant(sess["tenant"])
        if action_id not in tenant.actions:
            raise ApiError("ACTION_NOT_AVAILABLE", "Действие недоступно для вашего аккаунта")
        prefs = self.app.store.prefs(sess["telegram_id"])
        if int(prefs["version"]) != expected:
            raise ApiError("VERSION_CONFLICT", "Настройки изменились, обновите предпросмотр")

        prompt = build_prompt(prefs["style"], prefs["detail"], prefs["custom_style"])
        plan = self.app.store.create_plan(
            sess["telegram_id"], tenant.id, prefs["version"], action_id, prompt,
            ttl=self.app.settings.plan_ttl,
        )
        used, limit = self.app.store.budget_used(tenant.id), tenant.budget_tokens
        return 200, {
            "plan_id": plan["plan_id"],
            "expires_at": iso(plan["expires_at"]),
            "preferences_version": plan["preferences_version"],
            "action_id": action_id,
            "prompt": prompt,
            "requirements": [
                "Проверьте текст запроса перед подтверждением",
                "Бюджет демонстрации: один тестовый запрос на подтверждение",
            ],
            "consequences": [
                f"Агент «{tenant.agent_name}» выполнит запрос и пришлёт ответ в этот чат",
                f"Списывается до {self.app.settings.reserve_tokens} токенов "
                f"(осталось {max(limit - used, 0)} из {limit})",
            ],
            "may_consume_budget": True,
            "requires_confirmation": True,
        }, []

    def h_execute(self, environ, request_id):
        sess = self._auth(environ)
        idem = environ.get("HTTP_IDEMPOTENCY_KEY", "")
        if not IDEM_RE.match(idem or ""):
            raise ApiError("INVALID_INPUT", "Нужен заголовок Idempotency-Key (16–128 символов)")
        body = self._read_json(environ, {"plan_id", "confirmed"})
        plan_id = body.get("plan_id")
        confirmed = body.get("confirmed")
        if not isinstance(plan_id, str) or not plan_id:
            raise ApiError("INVALID_INPUT", "Нужен plan_id")
        if confirmed is not True:
            raise ApiError("INVALID_INPUT", "Запрос не подтверждён")

        store = self.app.store
        payload_hash = hashlib.sha256(f"{plan_id}:{confirmed}".encode()).hexdigest()
        existing = store.operation_by_idem(sess["telegram_id"], idem)
        if existing:
            if existing["payload_hash"] != payload_hash:
                raise ApiError("IDEMPOTENCY_CONFLICT", "Ключ идемпотентности уже использован")
            return 202, op_payload(existing), []
        by_plan = store.operation_by_plan(sess["telegram_id"], plan_id)
        if by_plan:
            return 202, op_payload(by_plan), []

        plan = store.plan(plan_id)
        if not plan or plan["telegram_id"] != sess["telegram_id"]:
            raise ApiError("NOT_FOUND", "Запрос не найден")
        if plan["consumed"] or plan["expires_at"] <= self.app.clock():
            raise ApiError("PLAN_EXPIRED", "Предпросмотр устарел, обновите его")

        tenant = self._tenant(sess["tenant"])
        if plan["tenant"] != tenant.id:
            raise ApiError("NOT_FOUND", "Запрос не найден")
        prefs = store.prefs(sess["telegram_id"])
        if int(prefs["version"]) != int(plan["preferences_version"]):
            raise ApiError("VERSION_CONFLICT", "Настройки изменились после предпросмотра")
        if plan["action_id"] not in tenant.actions:
            raise ApiError("ACTION_NOT_AVAILABLE", "Действие недоступно для вашего аккаунта")

        try:
            op, created = store.create_operation(sess["telegram_id"], tenant.id, plan_id, idem,
                                                 payload_hash)
        except BudgetUnavailable:
            raise
        if not created:
            return 202, op_payload(op), []

        try:
            store.budget_reserve(tenant.id, tenant.budget_tokens, op["operation_id"],
                                 self.app.settings.reserve_tokens)
        except ApiError:
            with store.lock:
                store.conn.execute("DELETE FROM operations WHERE operation_id=?", (op["operation_id"],))
            raise

        store.consume_plan(plan_id)
        op = store.operation(op["operation_id"], sess["telegram_id"])
        worker = threading.Thread(target=self._run_operation, args=(op["operation_id"],), daemon=True)
        self.app.workers.append(worker)
        worker.start()
        return 202, op_payload(op), []

    def h_operation(self, environ, request_id, op_id):
        sess = self._auth(environ)
        if not re.match(r"^[A-Za-z0-9_-]{1,128}$", op_id or ""):
            raise ApiError("INVALID_INPUT", "Некорректный идентификатор")
        row = self.app.store.operation(op_id, sess["telegram_id"])
        if not row:
            raise ApiError("NOT_FOUND", "Операция не найдена")
        return 200, op_payload(row), []

    # --- фоновая работа ---

    def _run_operation(self, operation_id: str) -> None:
        store = self.app.store
        op = store.conn.execute("SELECT * FROM operations WHERE operation_id=?",
                                (operation_id,)).fetchone()
        if not op:
            return
        plan = store.plan(op["plan_id"])
        prefs = store.prefs(op["telegram_id"])
        store.update_operation(operation_id, execution_status="running")
        try:
            text, tokens = self.app.executor.run(plan["prompt"], prefs["style"])
        except Exception:  # noqa: BLE001
            store.budget_release(op["tenant"], operation_id, self.app.settings.reserve_tokens)
            store.update_operation(operation_id, execution_status="failed",
                                   delivery_status="not_started", error_code="EXECUTOR_FAILED")
            return

        store.update_operation(operation_id, execution_status="succeeded",
                               delivery_status="pending", reply_text=text, tokens=tokens)
        user = store.user(op["telegram_id"])
        chat_id = int(user["chat_id"]) if user else 0
        try:
            status = self.app.delivery.send(chat_id, text)
        except Exception:  # noqa: BLE001 — таймаут доставки: не повторяем
            status = "unknown"
        store.budget_settle(op["tenant"], operation_id, self.app.settings.reserve_tokens, tokens)
        store.update_operation(operation_id, delivery_status=status)

    # --- статика ---

    def _static(self, path, method):
        if method not in ("GET", "HEAD"):
            raise ApiError("NOT_FOUND", "Такого метода нет")
        if path in ("/", "/miniapp", "/miniapp/"):
            path = "/miniapp/index.html"
        if path.startswith("/miniapp/"):
            base, rel = WEB_DIR, path[len("/miniapp/"):]
        elif path.startswith("/assets/agentnya/"):
            # только публичные ассеты сайта: одна разрешённая папка
            base, rel = SITE_DIR, path[len("/assets/agentnya/"):]
        else:
            raise ApiError("NOT_FOUND", "Страница не найдена")
        full = os.path.abspath(os.path.join(base, rel))
        if not full.startswith(os.path.abspath(base) + os.sep) or not os.path.isfile(full):
            raise ApiError("NOT_FOUND", "Страница не найдена")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as fh:
            data = fh.read()
        return 200, data, [("Content-Type", ctype)]


def make_server(host="127.0.0.1", port=0, db_path=":memory:", registry=None,
                executor=None, delivery=None, settings=None, quiet=True):
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server as wsgi_make_server

    class Threaded(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    class QuietHandler(WSGIRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003 — без доступа в журнал каждый запрос
            if not quiet:
                super().log_message(fmt, *args)

    reg = registry or Registry.load()
    store = Store(db_path)
    app = App(reg, store, executor=executor, delivery=delivery, settings=settings)
    handler = MiniappApp(app)
    srv = wsgi_make_server(host, port, handler, server_class=Threaded, handler_class=QuietHandler)
    srv.agentnya = app  # type: ignore[attr-defined]
    return srv


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Агентня Mini App M1")
    parser.add_argument("--host", default=os.environ.get("AGENTNYA_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("AGENTNYA_PORT", "8089")))
    parser.add_argument("--db", default=os.environ.get("AGENTNYA_DB", "/opt/data/agentnya/miniapp.sqlite3"))
    args = parser.parse_args(argv)
    os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
    srv = make_server(args.host, args.port, args.db)
    print(f"Агентня Mini App: http://{args.host}:{srv.server_port}/miniapp/  (API {API_PREFIX})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

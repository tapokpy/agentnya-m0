"""WSGI Mini App M1: /api/miniapp/v1 по контракту v0.1 + статика Mini App.

Режимы задаются явно:
  --demo                 демонстрационные исполнитель, бюджет и доставка (помечены как демо)
  рабочий режим          требует --executor-url и --budget-url; без них запуск отклоняется
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from socketserver import ThreadingMixIn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import core  # noqa: E402  — модуль рядом

API_PREFIX = "/api/miniapp/v1"
HERE = os.path.dirname(os.path.abspath(__file__))
WEB_ROOT = os.path.realpath(os.path.join(HERE, "..", "web"))
SITE_ROOT = os.path.realpath(
    os.environ.get("AGENTNYA_SITE_DIR", os.path.join(HERE, "..", "..", "..", "..", "sites", "agentnya"))
)
MAX_BODY = 64 * 1024
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")

# Точный allowlist статики: только публичные файлы Mini App и стили сайта.
STATIC_FILES: dict[str, tuple[str, str, str]] = {
    "/miniapp": (WEB_ROOT, "index.html", "text/html; charset=utf-8"),
    "/miniapp/": (WEB_ROOT, "index.html", "text/html; charset=utf-8"),
    "/miniapp/app.js": (WEB_ROOT, "app.js", "application/javascript; charset=utf-8"),
    "/miniapp/miniapp.css": (WEB_ROOT, "miniapp.css", "text/css; charset=utf-8"),
    "/assets/agentnya/apple.css": (SITE_ROOT, "apple.css", "text/css; charset=utf-8"),
}

SECURITY_HEADERS = [
    ("Content-Security-Policy",
     "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
     "script-src 'self' https://telegram.org; connect-src 'self'; "
     "frame-ancestors https://web.telegram.org https://*.telegram.org; base-uri 'none'; "
     "form-action 'none'; object-src 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
    ("Permissions-Policy", "geolocation=(), camera=(), microphone=()"),
]


class HttpError(Exception):
    def __init__(self, code: str, message: str, status: int, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable


def bad(detail: str = "Проверьте параметры запроса") -> HttpError:
    return HttpError("INVALID_INPUT", detail, 422)


# --- строгая проверка полей ------------------------------------------------

def _obj(body: Any, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise bad("Ожидается JSON-объект")
    extra = set(body) - allowed
    if extra:
        # Имена полей не называем: клиенту хватает причины, схема не должна утекать.
        raise bad("Запрос содержит неподдерживаемые поля")
    return body


def _int(value: Any, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad(f"{name}: ожидается целое число")
    if value < minimum:
        raise bad(f"{name}: значение меньше {minimum}")
    return value


def _str(value: Any, name: str, *, min_len: int = 1, max_len: int = 1000) -> str:
    if not isinstance(value, str):
        raise bad(f"{name}: ожидается строка")
    if not (min_len <= len(value) <= max_len):
        raise bad(f"{name}: длина от {min_len} до {max_len}")
    return value


def _one_of(value: Any, name: str, options: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in options:
        raise bad(f"{name}: допустимые значения — {', '.join(options)}")
    return value


def parse_session(body: Any) -> tuple[str, str]:
    data = _obj(body, {"init_data", "bot_hint"})
    return (_str(data.get("init_data"), "init_data", max_len=16000),
            _str(data.get("bot_hint"), "bot_hint", max_len=64))


def parse_prefs_patch(body: Any) -> dict[str, Any]:
    """Строгая семантика oneOf из контракта: reset_style XOR изменения полей."""
    data = _obj(body, {"expected_version", "style", "detail", "custom_style", "emoji", "reset_style"})
    expected = _int(data.get("expected_version"), "expected_version")
    reset = data.get("reset_style")
    if reset is not None and reset is not True:
        raise bad("reset_style: допускается только true")
    changes = [key for key in ("style", "detail", "custom_style", "emoji") if key in data]
    if reset is True:
        if changes:
            raise bad("reset_style нельзя сочетать с другими настройками")
        return {"expected_version": expected, "reset_style": True}
    if not changes:
        raise bad("Нужен хотя бы один параметр настройки")
    out: dict[str, Any] = {"expected_version": expected}
    if "style" in data:
        out["style"] = _one_of(data["style"], "style", core.STYLES)
    if "detail" in data:
        out["detail"] = _one_of(data["detail"], "detail", core.DETAILS)
    if "custom_style" in data:
        out["custom_style"] = _str(data["custom_style"], "custom_style", min_len=0, max_len=1000)
    if "emoji" in data:
        out["emoji"] = _one_of(data["emoji"], "emoji", core.EMOJI_MODES)
    return out


def parse_preview(body: Any) -> dict[str, Any]:
    data = _obj(body, {"action_id", "expected_preferences_version"})
    return {
        "action_id": _one_of(data.get("action_id"), "action_id", ("style_test",)),
        "expected_preferences_version": _int(data.get("expected_preferences_version"),
                                             "expected_preferences_version"),
    }


def parse_execute(body: Any) -> dict[str, Any]:
    data = _obj(body, {"plan_id", "confirmed"})
    plan_id = _str(data.get("plan_id"), "plan_id", min_len=16, max_len=128)
    if not ID_PATTERN.fullmatch(plan_id):
        raise bad("plan_id: недопустимые символы")
    if data.get("confirmed") is not True:
        raise bad("confirmed: требуется явное подтверждение true")
    return {"plan_id": plan_id}


def parse_idempotency(header: str | None) -> str:
    if header is None:
        raise HttpError("INVALID_INPUT", "Нужен заголовок Idempotency-Key", 422)
    if not KEY_PATTERN.fullmatch(header):
        raise HttpError("INVALID_INPUT", "Idempotency-Key: 16–128 символов, буквы, цифры, - и _", 422)
    return header


# --- приложение -------------------------------------------------------------

@dataclass
class RateLimiter:
    limit: int = 120

    def __post_init__(self) -> None:
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float) -> None:
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < 60]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                raise HttpError("RATE_LIMITED", "Слишком много запросов, попробуйте через минуту",
                                429, retryable=True)
            hits.append(now)
            if len(self._hits) > 5000:
                self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 60}
            self._hits[key] = hits


class MiniApp:
    def __init__(self, service: core.Service, rate_limit: int = 120):
        self.service = service
        self.limiter = RateLimiter(rate_limit)

    # WSGI
    def __call__(self, environ: dict, start_response: Callable) -> list[bytes]:
        request_id = uuid.uuid4().hex
        method = (environ.get("REQUEST_METHOD") or "GET").upper()
        raw_path = environ.get("PATH_INFO") or "/"
        try:
            if method not in ("GET", "HEAD", "POST", "PATCH", "DELETE"):
                # 405 нет в контракте v0.1: отвечаем кодом из enum, а не выдуманным.
                raise HttpError("NOT_FOUND", "Маршрут не найден", 404)
            path = unquote(raw_path)
            if path == "/health":
                if method not in ("GET", "HEAD"):
                    raise HttpError("NOT_FOUND", "Маршрут не найден", 404)
                payload = {"service": "agentnya-miniapp", **self.service.readiness()}
                return self._json(start_response, 200, payload, request_id, method)
            if path.startswith("/health/"):
                raise HttpError("NOT_FOUND", "Маршрут не найден", 404)
            if path in STATIC_FILES:
                if method not in ("GET", "HEAD"):
                    raise HttpError("NOT_FOUND", "Маршрут не найден", 404)
                return self._static(start_response, path, request_id, method)
            payload, status = self._api(environ, method, path, request_id)
            return self._json(start_response, status, payload, request_id, method)
        except HttpError as exc:
            return self._json(start_response, exc.status,
                              {"code": exc.code, "message": exc.message,
                               "retryable": exc.retryable, "request_id": request_id},
                              request_id, method)
        except core.ApiError as exc:
            return self._json(start_response, exc.status,
                              {"code": exc.code, "message": exc.message[:240],
                               "retryable": exc.code in core.RETRYABLE, "request_id": request_id},
                              request_id, method)
        except Exception:  # noqa: BLE001 — наружу только нейтральная ошибка
            traceback.print_exc()
            return self._json(start_response, 500,
                              {"code": "INTERNAL_ERROR", "message": "Внутренняя ошибка сервиса",
                               "retryable": True, "request_id": request_id},
                              request_id, method)

    # --- маршруты ------------------------------------------------------

    def _api(self, environ: dict, method: str, path: str, request_id: str) -> tuple[dict, int]:
        if not path.startswith(API_PREFIX):
            raise HttpError("NOT_FOUND", "Страница не найдена", 404)
        route = path[len(API_PREFIX):].rstrip("/") or "/"
        service = self.service

        if route == "/session" and method == "POST":
            body = self._body(environ)
            init_data, bot_hint = parse_session(body)
            self.limiter.hit("session:" + self._client(environ), time.time())
            return service.open_session(init_data, bot_hint), 200

        allowed = {
            "/session": {"POST"},
            "/me": {"GET"},
            "/preferences": {"GET", "PATCH"},
            "/setup": {"GET", "POST"},
            "/actions/preview": {"POST"},
            "/actions/execute": {"POST"},
        }
        is_operation = route.startswith("/actions/") and len(route) > len("/actions/")
        if route in allowed:
            if method not in allowed[route]:
                raise HttpError("NOT_FOUND", "Маршрут не найден", 404)
        elif not is_operation:
            raise HttpError("NOT_FOUND", "Страница не найдена", 404)
        ctx = service.context(self._bearer(environ))
        self.limiter.hit("api:" + ctx.telegram_id, time.time())

        if route == "/me" and method == "GET":
            return service.me(ctx), 200
        if route == "/preferences" and method == "GET":
            return service.preferences(ctx), 200
        if route == "/preferences" and method == "PATCH":
            body = self._body(environ)
            return service.update_preferences(ctx, parse_prefs_patch(body)), 200
        if route == "/setup" and method == "GET":
            return service.setup_status(ctx), 200
        if route == "/setup" and method == "POST":
            return service.setup_advance(ctx, self._body(environ)), 200
        if route == "/actions/preview" and method == "POST":
            body = self._body(environ)
            return service.preview(ctx, parse_preview(body)), 200
        if route == "/actions/execute" and method == "POST":
            body = self._body(environ)
            payload = parse_execute(body)
            key = parse_idempotency(environ.get("HTTP_IDEMPOTENCY_KEY"))
            view = service.execute(ctx, payload, key)
            return view, 202
        if route.startswith("/actions/") and len(route) > len("/actions/"):
            op_id = route[len("/actions/"):]
            if method != "GET":
                raise HttpError("INVALID_INPUT", "Метод не поддерживается", 405)
            if not ID_PATTERN.fullmatch(op_id):
                raise bad("operation_id: недопустимый формат")
            return service.operation(ctx, op_id), 200
        raise HttpError("NOT_FOUND", "Страница не найдена", 404)

    @staticmethod
    def _client(environ: dict) -> str:
        return str(environ.get("REMOTE_ADDR") or "unknown")

    @staticmethod
    def _bearer(environ: dict) -> str:
        header = environ.get("HTTP_AUTHORIZATION") or ""
        if not header.lower().startswith("bearer "):
            raise core.AuthError("AUTH_INVALID", "Нужен вход через Telegram")
        return header[7:].strip()

    def _body(self, environ: dict) -> Any:
        ctype = (environ.get("CONTENT_TYPE") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HttpError("INVALID_INPUT", "Ожидается Content-Type: application/json", 400)
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise HttpError("INVALID_INPUT", "Некорректная длина тела", 400)
        if length > MAX_BODY:
            raise HttpError("INVALID_INPUT", "Слишком большое тело запроса", 413)
        raw = environ["wsgi.input"].read(length) if length else b""
        if not raw:
            raise HttpError("INVALID_INPUT", "Пустое тело запроса", 400)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise HttpError("INVALID_INPUT", "Тело не является корректным JSON", 400)

    # --- ответы --------------------------------------------------------

    def _static(self, start_response: Callable, path: str, request_id: str, method: str) -> list[bytes]:
        root, rel, ctype = STATIC_FILES[path]
        target = os.path.realpath(os.path.join(root, rel))
        if not target.startswith(root + os.sep) and target != root:
            raise HttpError("NOT_FOUND", "Страница не найдена", 404)
        try:
            with open(target, "rb") as fh:
                data = fh.read()
        except OSError:
            raise HttpError("NOT_FOUND", "Страница не найдена", 404)
        headers = [("Content-Type", ctype), ("Content-Length", str(len(data)))]
        for name, value in SECURITY_HEADERS:
            headers.append((name, value))
        headers.append(("X-Request-Id", request_id))
        start_response("200 OK", headers)
        return [b""] if method == "HEAD" else [data]

    def _json(self, start_response: Callable, status: int, payload: dict,
              request_id: str, method: str) -> list[bytes]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = [("Content-Type", "application/json; charset=utf-8"),
                   ("Content-Length", str(len(body))),
                   ("X-Request-Id", request_id)]
        headers.extend(SECURITY_HEADERS)
        start_response(f"{status} {_reason(status)}", headers)
        return [b""] if method == "HEAD" else [body]


def _reason(status: int) -> str:
    return {
        200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized",
        403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
        410: "Gone", 413: "Payload Too Large", 422: "Unprocessable Entity",
        429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable",
    }.get(status, "Error")


# --- сборка и запуск --------------------------------------------------------

class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    request_queue_size = 64


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — подпись stdlib
        # В журнал только серверные сбои: успешные запросы не засоряют протокол испытаний.
        if len(args) >= 2 and str(args[1]).startswith("5"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))


def build_service(registry: core.Registry, store: core.Store, *, demo: bool,
                  budget: core.BudgetGateway | None = None,
                  executor: core.Executor | None = None,
                  delivery: core.Delivery | None = None,
                  hooks: dict[str, Callable[[str], None]] | None = None,
                  workers: int = 1, rate_limit: int = 120,
                  clock: Callable[[], float] = time.time, model: str = "",
                  queue_max: int = core.QUEUE_MAX,
                  stop_timeout: float = 10.0) -> core.Service:
    if demo:
        budget = budget or core.DemoBudget(store, registry, clock)
        executor = executor or core.DemoExecutor()
        delivery = delivery or core.DemoDelivery()
    elif executor is None or budget is None or delivery is None:
        # Fail-closed: в рабочем режиме заглушки не подставляются.
        raise SystemExit("Сервис: рабочий режим требует настроенных исполнителя, бюджета и доставки")
    return core.Service(registry, store, budget=budget, executor=executor, delivery=delivery,
                        demo=demo, workers=workers, rate_limit=rate_limit, hooks=hooks, clock=clock,
                        model=model, queue_max=queue_max, stop_timeout=stop_timeout)


def make_app(service: core.Service, rate_limit: int = 120) -> MiniApp:
    return MiniApp(service, rate_limit)


def serve(service: core.Service, host: str, port: int) -> None:
    app = make_app(service, service.rate_limit)
    httpd = make_server(host, port, app, server_class=ThreadingWSGIServer, handler_class=QuietHandler)
    httpd.timeout = 30
    service.start()
    mode = "ДЕМО (заглушки, ничего реально не отправляется)" if service.demo else "рабочий режим"
    print(f"Агентня Mini App: http://{host}:{port}/miniapp/  ({mode}); API {API_PREFIX}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.stop()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Mini App Агентни — M1")
    parser.add_argument("--registry", required=True, help="файл реестра тенантов, ботов и пользователей")
    parser.add_argument("--db", required=True, help="файл SQLite (не :memory:)")
    parser.add_argument("--demo", action="store_true", help="демо-режим: заглушки вместо агента и Telegram")
    parser.add_argument("--executor-url", help="адрес исполнителя агента (рабочий режим)")
    parser.add_argument("--executor-token-env", default="API_SERVER_KEY",
                        help="имя переменной с ключом API-сервера Hermes")
    parser.add_argument("--executor-timeout", type=float, default=180.0)
    parser.add_argument("--budget-url", help="адрес панели Олимпа / SIDECAR_URL (рабочий режим)")
    parser.add_argument("--budget-token-env", default="SIDECAR_TOKEN")
    parser.add_argument("--budget-mode", choices=("agent", "own"), default="agent",
                        help="кто ведёт учёт хода: плагин budget-gate в агенте (agent, по умолчанию)"
                             " или сам Mini App (own, только стенд без плагина)")
    parser.add_argument("--model", default="", help="модель агента: уходит и в прогон, и в расход")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--workers", type=int, default=1, help="один активный работник на процесс")
    parser.add_argument("--queue-max", type=int, default=200)
    parser.add_argument("--stop-timeout", type=float, default=10.0)
    parser.add_argument("--rate-limit", type=int, default=120)
    args = parser.parse_args(argv)

    registry = core.Registry.load(args.registry, watch=True)
    store = core.Store(args.db)
    # Одна база — один режим: демо и живые задания не смешиваются.
    store.bind_mode("demo" if args.demo else "live")
    service = build_service(
        registry, store, demo=args.demo,
        budget=None if args.demo else core.SidecarBudget(
            args.budget_url, args.budget_token_env, mode=args.budget_mode)
        if args.budget_url else None,
        executor=None if args.demo else core.HermesExecutor(
            args.executor_url, args.executor_token_env, model=args.model,
            timeout=args.executor_timeout)
        if args.executor_url else None,
        # Доставку делает канал самого агента: Mini App не собирает токены ботов.
        delivery=None if args.demo else core.AgentChannelDelivery(),
        workers=args.workers, rate_limit=args.rate_limit,
        # Без этого ключи CLI молча не влияли: очередь и таймаут остановки брались по умолчанию.
        queue_max=args.queue_max, stop_timeout=args.stop_timeout,
        model=args.model,
    )
    try:
        serve(service, args.host, args.port)
    finally:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Вход на домен Олимпа: корень — только панель, остальное — отказ.

Слушает 127.0.0.1:8792 (наружу — только через туннель). Что делает:
  GET /                        — панель Олимпа; без действующей сессии — 302 на /login
  GET /static/olimp-panel.json — снимок сервера для карточки, тоже за сессией
  /login, /api/auth/*          — проксирует в webui (127.0.0.1:8787) для входа
  /api/extensions/olimp-panel/*— проксирует API панели (только эти маршруты)
  /static/*                    — оформление страницы входа
  всё прочее                   — 404, чтобы домен нигде не показывал панель Геры

A04 (ТЗ P0-01): раньше хватало подстроки `hermes_session=` в Cookie, поэтому
поддельная cookie открывала панель и снимок с адресами сервера. Теперь gate
спрашивает у webui `/api/auth/status` и пускает только при `logged_in: true`;
если webui не ответил — доступ закрыт (fail-closed). Прокси ограничен списком
маршрутов, а изменяющие запросы требуют свой Origin/Referer.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8792
BIND = '127.0.0.1'
UPSTREAM = ('127.0.0.1', 8787)
PANEL = Path('/opt/data/projects/agentnya/panel/olimp-panel.html')
# A04: снимок больше не лежит в публичном static webui — там он отдавался без входа
SNAPSHOT = Path('/opt/data/projects/agentnya/panel/state/olimp-panel.json')
SESSION_TTL_S = 30.0
HOP = {'connection', 'keep-alive', 'transfer-encoding', 'content-encoding', 'content-length',
       'host', 'accept-encoding'}

# маршруты, которые gate пропускает в webui: вход и API самой панели Олимпа
GET_PREFIXES = ('/login', '/static/', '/api/auth/', '/api/extensions/olimp-panel/')
POST_PATHS = ('/api/auth/login', '/api/auth/logout')
POST_PREFIXES = ('/api/extensions/olimp-panel/',)

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, bool]] = {}


def _cache_get(key: str) -> bool | None:
    with _cache_lock:
        item = _cache.get(key)
        if not item:
            return None
        stamp, ok = item
        if time.time() - stamp > SESSION_TTL_S:
            _cache.pop(key, None)
            return None
        return ok


def _cache_put(key: str, ok: bool) -> None:
    with _cache_lock:
        if len(_cache) > 512:      # простая защита от роста: старые сессии забываем
            _cache.clear()
        _cache[key] = (time.time(), ok)


def session_ok(cookie_header: str) -> bool:
    """Действительна ли сессия — спрашиваем webui, а не смотрим на имя cookie.

    Любая ошибка связи означает «не подтвердили» = отказ: молча пускать по
    непроверенной cookie нельзя.
    """
    cookie = (cookie_header or '').strip()
    if 'hermes_session=' not in cookie:
        return False
    key = hashlib.sha256(cookie.encode()).hexdigest()
    cached = _cache_get(key)
    if cached is not None:
        return cached
    ok = False
    try:
        c = http.client.HTTPConnection(*UPSTREAM, timeout=4)
        c.request('GET', '/api/auth/status',
                  headers={'Cookie': cookie, 'Host': 'olimp.ppai.online'})
        r = c.getresponse()
        doc = json.loads(r.read().decode() or '{}')
        ok = bool(doc.get('logged_in'))
        c.close()
    except Exception:  # noqa: BLE001 — нет ответа = нет доступа
        ok = False
    _cache_put(key, ok)
    return ok


class Gate(BaseHTTPRequestHandler):
    server_version = 'olimp-gate/1.1'

    def log_message(self, *a):
        return

    def _send(self, status: int, body: bytes, ctype: str, extra=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, status: int, payload: dict):
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(),
                   'application/json; charset=utf-8')

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header('Location', location)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _has_session(self) -> bool:
        return session_ok(self.headers.get('Cookie') or '')

    def _same_origin(self) -> bool:
        """CSRF: изменяющий запрос должен прийти со страницы этого домена."""
        host = (self.headers.get('Host') or '').strip().lower()
        allowed = {f'https://{host}', f'http://{host}', 'https://olimp.ppai.online'}
        origin = (self.headers.get('Origin') or '').strip().lower().rstrip('/')
        referer = (self.headers.get('Referer') or '').strip().lower()
        if origin and origin != 'null':
            return origin in allowed
        return any(referer.startswith(a + '/') for a in allowed)

    def _proxy(self):
        parsed = urllib.parse.urlparse(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n) if n else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers['Host'] = 'olimp.ppai.online'
        headers['Origin'] = 'https://olimp.ppai.online'
        headers['Referer'] = 'https://olimp.ppai.online/'
        headers['X-Forwarded-Proto'] = 'https'
        headers.setdefault('Sec-Fetch-Site', 'same-origin')
        try:
            c = http.client.HTTPConnection(*UPSTREAM, timeout=120)
            c.request(self.command, parsed.path + (('?' + parsed.query) if parsed.query else ''),
                      body=body, headers=headers)
            r = c.getresponse()
            data = r.read()
        except Exception as e:  # noqa: BLE001
            return self._send(502, f'webui недоступен: {type(e).__name__}'.encode(),
                              'text/plain; charset=utf-8')
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() in ('transfer-encoding', 'content-length', 'connection'):
                continue
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path in ('/', '/index.html'):
            if not self._has_session():
                return self._redirect('/login?next=/')
            try:
                page = PANEL.read_bytes()
            except OSError:
                return self._json(500, {'error': 'панель не найдена на сервере'})
            return self._send(200, page, 'text/html; charset=utf-8')
        if path in ('/static/olimp-panel.json', '/olimp-panel.json'):
            if not self._has_session():
                return self._json(401, {'error': 'нужна действующая сессия'})
            if SNAPSHOT.exists():
                return self._send(200, SNAPSHOT.read_bytes(), 'application/json; charset=utf-8')
            return self._json(404, {'error': 'снимка нет'})
        if path == '/login' or path.startswith('/static/') or path == '/api/auth/status':
            return self._proxy()
        if path.startswith('/api/'):
            if not any(path.startswith(p) for p in GET_PREFIXES):
                return self._json(404, {'error': 'маршрут не входит в панель Олимпа'})
            if not self._has_session():
                return self._json(401, {'error': 'нужна действующая сессия'})
            return self._proxy()
        return self._json(404, {'error': 'тут только панель Олимпа'})

    def _change(self):
        path = urllib.parse.urlparse(self.path).path
        if not (path in POST_PATHS or any(path.startswith(p) for p in POST_PREFIXES)):
            return self._json(404, {'error': 'маршрут не входит в панель Олимпа'})
        if not self._same_origin():
            return self._json(403, {'error': 'запрос с чужого сайта отклонён (CSRF)'})
        if path not in POST_PATHS and not self._has_session():
            return self._json(401, {'error': 'нужна действующая сессия'})
        return self._proxy()

    def do_POST(self):  # noqa: N802
        return self._change()

    def do_DELETE(self):  # noqa: N802
        return self._change()

    def do_PUT(self):  # noqa: N802
        return self._change()

    def do_PATCH(self):  # noqa: N802
        return self._change()

    def do_HEAD(self):  # noqa: N802
        return self.do_GET()


def main() -> None:
    srv = ThreadingHTTPServer((BIND, PORT), Gate)
    print(f'olimp-gate на {BIND}:{PORT}', flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()

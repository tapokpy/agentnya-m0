#!/usr/bin/env python3
"""Мост между агентом и панелью Олимпа.

Агент берёт здесь свои настройки (персона, навыки, задачи, лимит, остаток),
сообщает навыки, техническую статистику ответов и получает бюджет на запрос.

A01 (ТЗ P0-01): текст переписки в панель больше не уходит — передаются только
длины строк, токены, цена и код ошибки. A02: перед платным запросом агент берёт
бронь бюджета, иначе запрос не начинается; повтор с тем же turn_id не списывает
деньги второй раз.

    from agent_client import Agent
    a = Agent()                      # читает SIDECAR_URL и SIDECAR_TOKEN
    cfg = a.config()
    a.skills(['bitrix24-rest', 'pdf'])
    tid = a.new_turn_id()
    a.reserve(tid, est_input_tokens=6000, est_output_tokens=800)
    ...                              # платный запрос к модели
    a.report_turn('вопрос', 'ответ', usage, turn_id=tid)
"""
from __future__ import annotations

import json
import os
import uuid
import urllib.error
import urllib.request


class BudgetExceeded(RuntimeError):
    """Денег на запрос нет либо учёт недоступен — платный запрос запрещён."""


class Agent:
    def __init__(self, url: str | None = None, token: str | None = None):
        self.url = (url or os.environ.get('SIDECAR_URL') or 'http://127.0.0.1:8791').rstrip('/')
        self.token = token or os.environ.get('SIDECAR_TOKEN') or ''
        if not self.token:
            raise RuntimeError('нет SIDECAR_TOKEN — агент не сможет отчитываться панели')

    @staticmethod
    def new_turn_id() -> str:
        """Ключ идемпотентности одного ответа: с ним повтор отчёта не спишет дважды."""
        return uuid.uuid4().hex

    def _call(self, method: str, path: str, body: dict | None = None, timeout: int = 15,
              allow: tuple[int, ...] = ()) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json',
                                              'X-Agent-Token': self.token})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode() or '{}')
        except urllib.error.HTTPError as e:
            # A01: тело ошибки может содержать чужой текст — в сообщение берём
            # только поле error нашего же формата и обрезаем его.
            detail = ''
            try:
                doc = json.loads(e.read().decode(errors='replace') or '{}')
                if isinstance(doc, dict):
                    detail = str(doc.get('error') or '')[:160].replace('\n', ' ')
            except Exception:  # noqa: BLE001
                detail = ''
            if e.code in allow:
                return {'ok': False, 'status': e.code, 'error': detail}
            raise RuntimeError(f'{method} {path} → {e.code}: {detail or "без текста"}') from None

    # --- чтение ---
    def config(self) -> dict:
        """Персона, навыки, задачи, лимит и остаток на сегодня."""
        return self._call('GET', '/agents/{}/config'.format(self._me()))

    def budget(self) -> dict:
        """Лимит, потрачено, забронировано, остаток и признак блокировки."""
        return self._call('GET', '/budget')

    def _me(self) -> int:
        if not hasattr(self, '_tid'):
            self._tid = int(self._call('GET', '/agents/me')['id'])
        return self._tid

    # --- запись ---
    def skills(self, names: list[str]) -> dict:
        return self._call('POST', f'/agents/{self._me()}/skills', {'names': names})

    def reserve(self, turn_id: str, est_usd: float = 0.0,
                est_input_tokens: int = 0, est_output_tokens: int = 0,
                model: str = '') -> dict:
        """A02: разрешение на платный запрос. Нет денег или учёта — BudgetExceeded."""
        body = {'turn_id': turn_id, 'model': model,
                'est_usd': est_usd, 'est_input_tokens': est_input_tokens,
                'est_output_tokens': est_output_tokens}
        res = self._call('POST', '/budget/reserve', body, allow=(429, 503))
        if not res.get('ok'):
            code = 'budget_exhausted' if res.get('status') == 429 else 'budget_unavailable'
            raise BudgetExceeded(f'{code}: {res.get("error") or "нет разрешения на запрос"}')
        return res

    def message(self, user_text: str = '', answer_text: str = '', channel: str = 'telegram',
                cache_hit_tokens: int = 0, cache_miss_tokens: int = 0,
                completion_tokens: int = 0, model: str = '', turn_id: str = '',
                error_code: str = '') -> dict:
        """Статистика ответа без содержания (A01): длины, токены, канал, код ошибки."""
        payload = {'channel': channel, 'user_chars': len(user_text or ''),
                   'answer_chars': len(answer_text or ''), 'model': model,
                   'error_code': error_code}
        if turn_id:
            payload['turn_id'] = turn_id
        else:   # старый путь без ключа: токены уходят справочно, деньги не двигаются
            payload.update({'cache_hit_tokens': cache_hit_tokens,
                            'cache_miss_tokens': cache_miss_tokens,
                            'completion_tokens': completion_tokens})
        return self._call('POST', '/messages', payload)

    def usage(self, cache_hit_tokens: int = 0, cache_miss_tokens: int = 0,
              completion_tokens: int = 0, model: str = '', turn_id: str = '') -> dict:
        """Единственный источник денег: расход за запрос. Повтор с turn_id не удваивает."""
        body = {'cache_hit_tokens': cache_hit_tokens, 'cache_miss_tokens': cache_miss_tokens,
                'completion_tokens': completion_tokens, 'model': model}
        if turn_id:
            body['turn_id'] = turn_id
        return self._call('POST', '/usage', body)

    def report_turn(self, user_text: str, answer_text: str, usage: dict, model: str = '',
                    turn_id: str = '', error_code: str = '') -> dict:
        """Отчёт по уже выполненному запросу: деньги один раз, затем статистика."""
        turn_id = turn_id or self.new_turn_id()
        self.usage(cache_hit_tokens=usage.get('cache_hit_tokens', 0),
                   cache_miss_tokens=usage.get('cache_miss_tokens', 0),
                   completion_tokens=usage.get('completion_tokens', 0),
                   model=model, turn_id=turn_id)
        return self.message(user_text, answer_text, model=model, turn_id=turn_id,
                            error_code=error_code)

    # --- расписания (R11/F17) ---
    # До этой правки в клиенте не было ни claim, ни done, а маршруты закрывал
    # админский барьер: обновлённая панель умела расписания, но выполнить их
    # было некому.
    def schedules(self) -> list[dict]:
        """Свои задания с состоянием (status, last_run, run_date)."""
        return self._call('GET', f'/agents/{self._me()}/schedules').get('schedules', [])

    def claim(self, sid: int) -> dict:
        """Атомарный захват задания. Отказ (`too_early`, `already_running`, `unknown`)
        приходит как RuntimeError с текстом панели — повторять захват нельзя."""
        return self._call('POST', f'/agents/{self._me()}/schedules/{sid}/claim')

    def done(self, sid: int, status: str = 'done', note: str = '') -> dict:
        """Подтверждение результата. Только оно обновляет `last_run`."""
        if status not in ('done', 'failed', 'unknown'):
            raise ValueError('status: done|failed|unknown')
        return self._call('POST', f'/agents/{self._me()}/schedules/{sid}/done',
                          {'status': status, 'note': str(note)[:400]})

    def run_due(self, runner, log=print) -> list[dict]:
        """Один проход: забрать готовые задания и выполнить каждое ровно один раз.

        `runner(schedule) -> (status, note)`, где status ∈ done|failed|unknown.
        Падение исполнителя не выдаётся за успех: результат уходит как `unknown`,
        и панель больше не повторяет задание сама — нужна сверка.
        """
        results = []
        for sch in self.schedules():
            sid = int(sch.get('id') or 0)
            if not sid:
                continue
            try:
                job = self.claim(sid)
            except RuntimeError as e:      # не готово, уже забрано или прошлый исход неизвестен
                log(f'задание {sid}: не забрано — {e}')
                continue
            try:
                status, note = runner(job)
            except Exception as e:         # noqa: BLE001 — любой сбой исполнителя
                status, note = 'unknown', f'исполнитель упал: {e}'
            if status not in ('done', 'failed', 'unknown'):
                status, note = 'unknown', f'непонятный статус {status!r}: {note}'
            self.done(sid, status, note)
            results.append({'id': sid, 'status': status, 'note': note})
        return results

    def serve(self, runner, interval: float = 30.0, stop=None, log=print) -> None:
        """Цикл исполнителя: проход, пауза, проверка `stop()`."""
        import time
        while True:
            try:
                self.run_due(runner, log=log)
            except RuntimeError as e:      # панель недоступна — ждём, не теряя задание
                log(f'проход расписаний не удался: {e}')
            if stop is not None and stop():
                return
            time.sleep(interval)

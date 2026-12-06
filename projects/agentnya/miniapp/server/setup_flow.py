"""Shared setup catalogue and resumable onboarding. No network or model calls.

The authenticated transport supplies ctx and agent_name. Client input is never
an OAuth receipt or evidence of an external action.
"""
from __future__ import annotations

import time

STYLES = {
    "conversational": ("Собеседник", "Живой, дружелюбный диалог.",
        "Начни с трёх главных дел. Что тебе чаще всего мешает их закончить?"),
    "business": ("Деловой помощник", "Результат, структура, конкретика.",
        "Определи три приоритета, выдели рабочие блоки и оставь резерв времени."),
    "concise": ("Лаконичный", "Минимум слов, максимум смысла.",
        "Три приоритета. Сложное — первым. Оставь резерв. Вечером подведи итог."),
    "mentor": ("Наставник", "Понятные объяснения и примеры.",
        "Представь день как чемодан: сначала положи крупные задачи, затем мелкие."),
    "expert": ("Эксперт", "Аргументы, сравнения и глубокий анализ.",
        "Совмести матрицу Эйзенхауэра для приоритетов и Time Blocking для расписания."),
}
DETAILS = {"brief": "Кратко", "auto": "Авто", "detailed": "Подробно"}
EMOJI = {
    "none": ("Без эмодзи", "Не добавляй эмодзи в собственный текст, включая отчёты."),
    "low": ("Мало эмодзи", "Редкие смысловые акценты: 0–1 / 1–3 / 2–5."),
    "medium": ("Среднее количество", "Смысловая навигация: 1–2 / 3–6 / 6–10."),
    "high": ("Очень много эмодзи", "Яркое оформление: 1–3 / 6–12 / 12–20."),
}
GOOGLE_SERVICES = ("Calendar", "Gmail", "Drive", "Docs", "Sheets", "Tasks", "Contacts")

SCHEMA = """
CREATE TABLE IF NOT EXISTS onboarding(
 tenant TEXT NOT NULL, agent TEXT NOT NULL, telegram_id TEXT NOT NULL,
 step TEXT NOT NULL, version INTEGER NOT NULL,
 display_name TEXT NOT NULL, needs TEXT NOT NULL,
 google_choice TEXT NOT NULL, task_service TEXT NOT NULL,
 updated_at REAL NOT NULL, PRIMARY KEY(tenant, agent, telegram_id)
);
"""
DEFAULT = dict(step="name", version=0, display_name="", needs="",
               google_choice="undecided", task_service="undecided")
CHOICES = {
    "name": {"save_name": "needs", "skip": "needs"},
    "needs": {"save_needs": "style", "skip": "style"},
    "style": {"style_done": "google", "skip": "google"},
    "google": {"request_google": "todoist", "skip": "todoist"},
    "todoist": {"request_todoist": "first_action", "google_tasks": "first_action",
                "skip": "first_action"},
    "first_action": {"finish": "ready", "skip": "ready"},
    "ready": {},
}


def catalogue():
    return {
        "styles": [{"id": k, "label": v[0], "description": v[1], "example": v[2]}
                   for k, v in STYLES.items()],
        "details": [{"id": k, "label": v} for k, v in DETAILS.items()],
        "emoji": [{"id": k, "label": v[0]} for k, v in EMOJI.items()],
        "sample_question": "Хочу научиться эффективно планировать свой день. С чего начать?",
        "google_services": list(GOOGLE_SERVICES),
    }


def _row(conn, owner):
    row = conn.execute(
        "SELECT * FROM onboarding WHERE tenant=? AND agent=? AND telegram_id=?", owner
    ).fetchone()
    return {k: row[k] for k in DEFAULT} if row is not None else dict(DEFAULT)


def _screen(state, agent_name):
    step = state["step"]
    messages = {
        "name": f"Привет! Я {agent_name}, твой персональный помощник. "
                "Помогу с планами, информацией и документами. Как к тебе обращаться?",
        "needs": "Чем ты занимаешься и с какими делами тебе чаще всего нужна помощь? "
                 "Можешь пропустить или сохранить короткий ответ.",
        "style": "Настроим стиль общения, подробность и эмодзи.",
        "google": "Предлагаю подключить Google: календарь, почту, диск и другие сервисы. "
                  "Подключение потребует отдельной авторизации.",
        "todoist": "Где тебе удобнее вести список дел: Todoist или Google Задачи?",
        "first_action": "Знакомство почти закончено. Можно попросить меня составить "
                        "план дня или черновик списка задач.",
        "ready": "Настройка завершена. Можешь продолжить общение или изменить настройки.",
    }
    # Interest is not connection. Only a trusted future OAuth adapter may attest access.
    return {**state, "message": messages[step], "actions": list(CHOICES[step]),
            "connections": {"google": "not_verified", "todoist": "not_verified"},
            "oauth_available": False, "catalogue": catalogue()}


class SetupService:
    def __init__(self, store, error, clock=time.time):
        self.store, self.error, self.clock = store, error, clock

    def get(self, ctx, agent_name):
        with self.store.tx() as conn:
            state = _row(conn, ctx.owner_key)
        return _screen(state, agent_name)

    def advance(self, ctx, agent_name, payload):
        if not isinstance(payload, dict) or set(payload) - {"expected_version", "action", "value"}:
            raise self.error("INVALID_INPUT", "Проверьте параметры настройки")
        version, action = payload.get("expected_version"), payload.get("action")
        if type(version) is not int or version < 0 or not isinstance(action, str):
            raise self.error("INVALID_INPUT", "Неверная версия или действие")
        if action in ("save_name", "save_needs"):
            value = payload.get("value")
            limit = 80 if action == "save_name" else 400
            if (not isinstance(value, str) or not value.strip() or len(value) > limit
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise self.error("INVALID_INPUT", "Введите короткий текст без управляющих символов")
            value = value.strip()
        else:
            if "value" in payload:
                raise self.error("INVALID_INPUT", "Для этого действия текст не нужен")
            value = ""
        with self.store.tx() as conn:
            state = _row(conn, ctx.owner_key)
            if state["version"] != version:
                raise self.error("VERSION_CONFLICT", "Настройки изменились, обновите экран")
            next_step = CHOICES[state["step"]].get(action)
            if next_step is None:
                raise self.error("INVALID_INPUT", "Действие недоступно на этом этапе")
            if action == "save_name":
                state["display_name"] = value
            elif action == "save_needs":
                state["needs"] = value
            elif state["step"] == "google":
                state["google_choice"] = "requested" if action == "request_google" else "later"
            elif state["step"] == "todoist":
                state["task_service"] = {"request_todoist": "todoist",
                                         "google_tasks": "google_tasks",
                                         "skip": "none"}[action]
            state.update(step=next_step, version=version + 1)
            conn.execute(
                "INSERT INTO onboarding(tenant,agent,telegram_id,step,version,display_name,"
                "needs,google_choice,task_service,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tenant,agent,telegram_id) DO UPDATE SET step=excluded.step,"
                "version=excluded.version,display_name=excluded.display_name,needs=excluded.needs,"
                "google_choice=excluded.google_choice,task_service=excluded.task_service,"
                "updated_at=excluded.updated_at",
                (*ctx.owner_key, state["step"], state["version"], state["display_name"],
                 state["needs"], state["google_choice"], state["task_service"], self.clock()))
        return _screen(state, agent_name)

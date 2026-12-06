# Агентня — исходники сайта и панели (M0)

Очищенный снимок рабочей ревизии `ab6ecfb` (ветка `w05/agentnya-apple-light`,
репозиторий `gera-ops`, приватный). История коммитов намеренно не переносится:
снимок одним коммитом, чтобы не публиковать внутренние ветки и служебные файлы.

## Что внутри

| Путь | Что это |
| --- | --- |
| `sites/agentnya/` | публичный сайт: `index.html`, `agentnya.css`, `data/*.json` (каталог навыков, 15 промптов, примеры), сборщики |
| `projects/agentnya/site/` | прототип мобильной версии (`index.html`, `world.html`) |
| `projects/agentnya/panel/` | админ-панель и sidecar API (`sidecar.py`, `releases.py`, `snapshot.py`, `watchdog.py`, `agent_client.py`), html панели |
| `projects/agentnya/gate/` | Telegram-гейт с allowlist |
| `projects/agentnya/deploy/` | compose-шаблон, RUNBOOK, acceptance, backup, systemd-юниты |
| `projects/agentnya/docs/` | проектные заметки по Агентне |

## Что исключено и почему

- `knowledge/` — внутренние заметки (личное, изоляция памяти, разведка аналогов), не для публикации.
- `sites/agentnya/qa/` — 6 МБ скриншотов мобильной вёрстки.
- Всё вне `sites/agentnya` и `projects/agentnya` (память, навыки, скрипты, конфиги агента).
- Секреты: токены не в коде, а в `/opt/data/secrets/` на сервере; в снимке только пути.

## Правки при очистке

- В `projects/agentnya/panel/olimp-panel.html` и `sidecar.py` числовой Telegram ID владельца
  в примерах заменён на нейтральный `123456789`.

## Состояние контракта

API Contract v0.1 от ChatGPT в этот снимок **не применён** — здесь чистый исходник на `ab6ecfb`.
Реестр SKILL.md остаётся на Олимпе, в записи `sites/agentnya/data/skills-catalog.json` —
только продуктовая часть каталога.

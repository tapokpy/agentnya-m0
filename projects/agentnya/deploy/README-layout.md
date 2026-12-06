# Раскладка агента Агентни на сервере (вариант 3: контейнер на агента)
#
# Один образ, один каталог на агента, один том памяти.
# Агент не публикует портов и не видит чужих сетей и томов.

Образ:      hermes-agent:<тег>        собирается из /srv/agentnya/src (копия репозитория Hermes)
Каталоги:   /srv/agentnya/agents/<slug>/config.yaml   настройки агента (читает только он)
            /srv/agentnya/agents/<slug>/.env          ключи, 0600, root
            /srv/agentnya/agents/<slug>/compose.yaml  генерируется add-agent.sh
            /srv/agentnya/backups/<slug>/             архивы памяти
Том:        agentnya_<slug>_data                      монтируется в /opt/data контейнера
Сеть:       agentnya_<slug> (bridge)                  своя на агента, портов наружу нет

Почему так:
- том монтируется только в свой контейнер — чужой памяти нет в файловой системе агента;
- своего порта нет вообще: агент сам стучится в панель и в API модели, снаружи в него не входят;
- обновление = новый тег образа и пересоздание контейнера, том остаётся на месте.

## Уточнено по факту запуска (05.12.2026)

- Образ: `hermes-agent:2026.12.05-2`, 4,7 ГБ, Hermes v0.23.3.
- `HERMES_UID/GID=10000` (владелец `/opt/data` внутри образа).
- `cap_add`: SETUID, SETGID, CHOWN, DAC_OVERRIDE, FOWNER, KILL — минимум для s6, остальное снято.
- `/run` — tmpfs с `exec`, `/tmp` — tmpfs 64 МБ.
- Память Момо в томе `agentnya-momo-data`, архив 1,7 МБ, cron 04:17.
- Проверено: контейнер `running`, restarts=0, Telegram подключён (polling), ключ DeepSeek отвечает 200.

## Единый источник скриптов (P0-01 A05)

Каталог `deploy` — один и тот же набор файлов в двух репозиториях:
`projects/agentnya/deploy` и `projects/olimp-agents/deploy` побайтово совпадают
(`update.sh`, `image_ref.py`, `backup.sh`, `restore.sh`, `add-agent.sh`,
`compose.agent.template.yaml`, `config.example.yaml`, `README-layout.md`, `systemd/`).
Расхождение ловит `tests/test_p0_deploy.py::SingleSourceTest` — правка только в одном
месте роняет тест, поэтому «две разные версии update.sh» больше не появятся.

Скрипты ищут шаблоны и `image_ref.py` **рядом с собой**, а не в `/srv/agentnya/deploy`:
чистый клон репозитория разворачивает агента без ручного копирования файлов.
`ROOT` (по умолчанию `/srv/agentnya`) задаёт только данные сервера.

Таймеры: `deploy/systemd/agentnya-backup.timer` (ежедневно 03:00 — до ночной рефлексии)
и `agentnya-watchdog.timer` (каждые 3 часа). Установка: скопировать оба `.timer` и
`.service` в `/etc/systemd/system/`, затем `systemctl enable --now agentnya-backup.timer
agentnya-watchdog.timer`.


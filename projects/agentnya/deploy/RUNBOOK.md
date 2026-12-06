# Runbook: вариант 3 — контейнер на агента (сервер olimp-01)

## Что где лежит

```
/srv/agentnya/
├── src/                      копия репозитория Hermes (собирается в образ)
├── state/current-image       тег, который сейчас выкачен
├── compose.agent.template.yaml
├── config.example.yaml
├── add-agent.sh update.sh backup.sh restore.sh
├── agents/<slug>/
│   ├── compose.yaml          генерируется add-agent.sh
│   ├── .env                  0600, ключи агента
│   └── config.yaml           персона и модель
└── backups/<slug>/           *.tgz, 14 последних
```

Тома: `agentnya-<slug>-data` (память агента, монтируется в `/opt/data`).
Сети: `agentnya-<slug>` — своя bridge-сеть на агента, портов наружу нет.

## Первый запуск сервера (один раз, ~40 минут)

1. `apt-get update && apt-get install -y docker.io` (или официальный скрипт Docker), `systemctl enable --now docker`.
2. `mkdir -p /srv/agentnya/{src,state,agents,secrets,backups}`, права 700 на `secrets` и `backups`.
3. Скопировать исходники Hermes в `/srv/agentnya/src` (rsync с рабочей машины или git clone + checkout тега).
4. `docker build -t hermes-agent:$(date +%Y.%m.%d)-1 /srv/agentnya/src` — 10–15 мин на 4 ядрах.
5. Проверка образа: `docker run --rm --entrypoint hermes hermes-agent:<тег> --version`.
6. `./add-agent.sh momo` — 3–5 мин: каталог, ключи, том, сеть, запуск.
7. Проверка: `docker ps`, `docker logs agentnya-momo --tail 50`, в панели — расход за день.
8. Cron: `17 4 * * * /srv/agentnya/backup.sh` (ночной бэкап).

## Обновление (еженедельно и чаще)

```bash
cd /srv/agentnya && ./update.sh            # тег по дате
./update.sh 2026.12.10-1                   # или конкретный
```

Что делает: сборка образа → проверка `--version` → по очереди каждый агент пересоздаётся
с новым образом (том не трогается) → если контейнер не поднялся или в логах `Traceback`,
автоматический откат на предыдущий тег → `state/current-image` обновляется, старые образы чистятся.

Время: сборка 10–15 мин, выкатка 4–6 мин на трёх агентов. Память и переписка не стираются —
она в томе, а не в образе.

Ручной откат одного агента:

```bash
IMAGE=hermes-agent:<предыдущий> docker compose -f /srv/agentnya/agents/momo/compose.yaml up -d --force-recreate
```

## Добавить агента (4-й и далее)

```bash
./add-agent.sh lena
```
3–5 минут. Дальше в панели: имя, лимит в долларах, персона, навыки. Пока агентов 3–4 —
память сервера позволяет (1,8 ГБ лимит на контейнер, 7,9 ГБ всего). На пятом — второй VPS.

## Бэкап и восстановление

```bash
./backup.sh                                  # все агенты, 14 последних архивов
./restore.sh momo /srv/agentnya/backups/momo/20261205-0417.tgz
```
Перед восстановлением текущий том копируется в `pre-restore-*.tgz` — ошибка не убивает данные.
Восстановление одного агента — 2–4 минуты, остальные не останавливаются.

## Жизненный цикл из панели

Панель не имеет доступа в сети агентов. Стоп/старт она делает по SSH на сервер:

```
ssh -i /opt/data/.ssh/id_ed25519 root@45.15.186.128 \
  "docker compose -f /srv/agentnya/agents/momo/compose.yaml stop"
```

Правило: агент может писать в панель (свой токен, только свои ручки), панель в агента — только
командой жизненного цикла. Читать память агента через панель нельзя: такой ручки нет.

## Границы, которые нельзя нарушать при доработках

1. Не монтировать `/var/run/docker.sock` и не давать `--privileged`: это root на всё.
2. Не монтировать каталог `agents/` целиком — только том своего агента.
3. Не добавлять `ports:` агенту; входящий трафик агенту не нужен.
4. Не ставить `network_mode: host`.
5. Ключи — только в `.env` контейнера (0600), не в образе и не в compose.
6. Образ пересобирать из тега, а не из «того, что лежит в src сейчас» — иначе откат невозможен.


## Грабли, уже пройденные (не повторять)

1. `docker build` без BuildKit падает на `COPY --chmod` → `apt install docker-buildx` и `DOCKER_BUILDKIT=1`.
2. Внутри сборки не резолвятся имена → `ln -sf /run/systemd/resolve/resolv.conf /etc/resolv.conf`, сборка с `--network=host`.
3. Копировать `src` без каталога `tools/` нельзя: падает `ImportError: tool_backend_helpers`. Тяжёлые подкаталоги
   `tools/{chromium-*,ffmpeg-*,node-*,python-*,uv-*,npm-*,ripgrep-*}` не нужны — образ ставит их сам, нужны `*.py`.
4. `HERMES_UID` должен совпадать с владельцем `/opt/data` в образе — **10000**, иначе `cd: can't cd to /opt/data`.
5. `tmpfs` в Docker по умолчанию `noexec` → s6 не стартует: `/run:size=8m,mode=755,exec`.
6. `cap_drop: ALL` без `cap_add: [SETUID,SETGID,CHOWN,DAC_OVERRIDE,FOWNER,KILL]` → `s6-applyuidgid: unable to set supplementary group list`.
7. Сеть и том должны создаваться compose, а не вручную, иначе предупреждения о метках; том можно объявить `external: true`.
8. Размер образа 4,7 ГБ; первый сбор 20–30 минут, повторная с кешем — 1–2 минуты.

## Что проверять раз в неделю

- `docker ps` — три контейнера `Up`, без рестартов (`docker inspect -f '{{.RestartCount}}'`).
- `docker stats --no-stream` — RSS на агента не растёт к лимиту.
- `df -h /` — тома и логи не съели диск.
- Свежий архив в `backups/<slug>/` за сегодня.

## Пересоздание контейнера агента (без compose)

На сервере нет compose-файла и нет `add-agent.sh`, контейнеры созданы вручную. Env читается
только при создании, `docker restart` новые значения не подхватывает — нужно пересоздать:

```bash
IMG=$(cat /srv/agentnya/state/current-image); c=ares
docker rm -f agentnya-$c
docker run -d --name agentnya-$c --hostname $c --restart unless-stopped \
  --network agentnya-$c --network-alias $c --network agentnya-net \
  --cap-drop=ALL --cap-add=CHOWN --cap-add=DAC_OVERRIDE --cap-add=FOWNER \
  --cap-add=SETGID --cap-add=SETUID --cap-add=KILL \
  --read-only --tmpfs /run:rw,exec,size=64m --tmpfs /tmp:rw,exec,size=256m \
  -v agentnya-$c-data:/opt/data \
  --env-file /srv/agentnya/secrets/$c.env -e AGENT_SLUG=$c $IMG gateway run
```

Проверка после пересоздания: `docker inspect -f '{{.State.Status}} {{.RestartCount}}' agentnya-$c`
даёт `running 0`, в журнале через 15–20 с появляется «Connected to Telegram (polling mode)».

Грабли: `--cap-drop=ALL` без возврата шести прав ломает инициализацию s6 (`/run/s6/basedir/bin/init:
Permission denied`, контейнер уходит в цикл перезапусков); `--tmpfs /run` без `exec` даёт ту же ошибку.

#!/usr/bin/env bash
# add-agent.sh <slug> — новый агент одной командой.
# Делает: каталог, .env (600), compose из шаблона, том, сеть, запуск.
#
# Шаблоны берутся из каталога самого скрипта, а не из ROOT: клон репозитория
# разворачивает агента без ручного копирования файлов в /srv/agentnya.
set -euo pipefail

ROOT=${ROOT:-/srv/agentnya}
TPL=$(cd "$(dirname "$0")" && pwd)      # шаблоны лежат рядом со скриптом
SLUG=${1:?нужен slug агента, например momo}
[[ "$SLUG" =~ ^[a-z0-9][a-z0-9-]{1,30}$ ]] || { echo "slug: только a-z, 0-9, дефис"; exit 1; }

DIR=$ROOT/agents/$SLUG
VOL=agentnya-$SLUG-data
NET=agentnya-$SLUG
# без явного IMAGE берём принятую версию из общего указателя (R10): latest не используется
IMG=${IMAGE:-$(cat "$ROOT/state/current-image" 2>/dev/null || echo '')}
[[ -n $IMG ]] || { echo "нет принятой версии: $ROOT/state/current-image пуст. Укажите IMAGE=hermes-agent:<тег>@sha256:<64 hex>"; exit 1; }

if [[ -d "$DIR" && -f "$DIR/.env" ]]; then echo "каталог уже есть, обновляю запуск: $DIR"; fi

mkdir -p "$DIR" "$ROOT/backups/$SLUG"

# ключи: из панели (tenant env) или пустой шаблон, который заполняет владелец
if [[ -f $ROOT/secrets/$SLUG.env ]]; then
  install -m 600 "$ROOT/secrets/$SLUG.env" "$DIR/.env"
else
  : > "$DIR/.env"
  for k in DEEPSEEK_API_KEY TELEGRAM_BOT_TOKEN SIDECAR_URL SIDECAR_TOKEN; do
    printf '%s=\n' "$k" >> "$DIR/.env"      # шаблон без значений: заполняет владелец
  done
  chmod 600 "$DIR/.env"
fi

sed "s/__SLUG__/$SLUG/g" "$TPL/compose.agent.template.yaml" > "$DIR/compose.yaml"

# персона и настройки приходят из панели; файл обязателен, иначе агент стартует с дефолтом
[[ -f "$DIR/config.yaml" ]] || sed "s/__SLUG__/$SLUG/g" "$TPL/config.example.yaml" > "$DIR/config.yaml"

# сеть и том создаёт compose по описанию — метки тогда правильные.
# общая сеть для stt/tts должна существовать: compose её только подключает
docker network inspect agentnya-net >/dev/null 2>&1 || {
  echo "нет сети agentnya-net (голосовые сервисы). Создать: docker network create agentnya-net"
  exit 1
}

IMAGE=$IMG docker compose -f "$DIR/compose.yaml" up -d

sleep 5
docker ps --filter "name=agentnya-$SLUG" --format '{{.Names}} {{.Status}}'
echo "готово: агент $SLUG, том $VOL, сеть $NET, версия $IMG, портов наружу нет"

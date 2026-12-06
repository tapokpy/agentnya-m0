#!/usr/bin/env bash
# update.sh <тег> [агент ...] — собрать образ и выкатить агентам по очереди.
#
# Правила (R10, F14–F16):
#   * принятая версия хранится полной ссылкой `<repo>:<тег>@sha256:...`, без «latest»;
#   * запускаем контейнер по **ID образа** (`sha256:...`), а не по тегу: тег можно
#     переставить, ID — нет. Прямо перед запуском сверяем ID, на котором тег;
#     после запуска сверяем `.Image` контейнера — ID образа, на котором он реально
#     работает (`{{.Id}}` контейнера для этого не годится, это ID контейнера);
#   * прежняя версия фиксируется до обновления, указатель меняется атомарно и
#     только после успеха всех агентов;
#   * готовность — приложение, а не «Running»: healthcheck, READY_CMD или штатный
#     `hermes gateway status` внутри контейнера. Живой PID готовностью не считается;
#     если проверить готовность нечем — выкатка не принимается;
#   * принятый тег нельзя переписать другим содержимым: это молча ломает откат;
#   * ID образов, нужные для отката, пишутся в state/images.keep, чистка — только
#     висячих слоёв.
set -uo pipefail

ROOT=${ROOT:-/srv/agentnya}
STATE=$ROOT/state
AGENTS_DIR=$ROOT/agents
# A10: модуль проверки ссылок ищется рядом со скриптом — тогда чистый клон
# olimp-agents работает без ручного копирования файлов в /srv/agentnya/deploy
REFTOOL=${REFTOOL:-$(cd "$(dirname "$0")" && pwd)/image_ref.py}
[[ -f $REFTOOL ]] || REFTOOL=$ROOT/deploy/image_ref.py
# A06: Тифос обновляется первым, и его провал запрещает трогать остальных;
# Гера (агент владельца) в автоматические обновления не входит
FIRST=${FIRST:-typhon}
EXCLUDE=${EXCLUDE:-gera}
READY_WAIT=${READY_WAIT:-60}          # секунд на готовность одного агента
LOG_WINDOW=${LOG_WINDOW:-120}         # окно журнала для поиска фатальных строк
READY_CMD=${READY_CMD:-}              # {container} — свой health-пробник
TAG=${1:-}
if [[ $# -gt 0 ]]; then shift; fi
ONLY=("$@")

CUR=$STATE/current-image
RESULT=$STATE/last-deploy.json
KEEP=$STATE/images.keep

die() { echo "ОТКАЗ: $*" >&2; exit 4; }
say() { echo "$*"; }
ref_ok() { python3 "$REFTOOL" check "$1" >/dev/null 2>&1; }
ref_name() { python3 "$REFTOOL" name "$1"; }
ref_id() { python3 "$REFTOOL" id "$1"; }

image_id_of() { docker image inspect -f '{{.Id}}' "$1" 2>/dev/null || true; }
container_image() { docker inspect -f '{{.Image}}' "agentnya-$1" 2>/dev/null || true; }

STARTED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
[[ -n $TAG ]] || die "нужен тег сборки: update.sh <тег> [агент ...]"
[[ -f $REFTOOL ]] || die "нет модуля проверки ссылок $REFTOOL"

mkdir -p "$STATE/agents"

# --- 1. прежняя принятая версия: фиксируем до любых изменений --------------
PREV=""
if [[ -s $CUR ]]; then
  PREV=$(tr -d '[:space:]' < "$CUR")
  ref_ok "$PREV" || die "state/current-image недопустим ($PREV). Нужен вид hermes-agent:<тег>@sha256:<64 hex>. Образы не тронуты."
  docker image inspect "$(ref_name "$PREV")" >/dev/null 2>&1 \
    || docker image inspect "$(ref_id "$PREV")" >/dev/null 2>&1 \
    || die "прежний образ $(ref_name "$PREV") отсутствует локально: откат невозможен, выкатка не начата"
else
  say "прежней принятой версии нет: первая выкатка, откатываться будет некуда"
fi

# --- 2. сборка и фиксация полной ссылки ------------------------------------
IMAGE_NAME="hermes-agent:$TAG"
say "1/5 сборка $IMAGE_NAME"
if ! docker build -t "$IMAGE_NAME" "$ROOT/src"; then
  die "сборка не удалась: ни один агент не тронут${PREV:+, прежняя версия $PREV сохранена}"
fi

ID=$(image_id_of "$IMAGE_NAME")
[[ $ID == sha256:* ]] || die "docker не вернул ID образа $IMAGE_NAME (получено: '${ID}')"
NEW=$(python3 "$REFTOOL" make hermes-agent "$TAG" "$ID") \
  || die "не удалось зафиксировать ссылку для $IMAGE_NAME@$ID"

# принятый тег нельзя переписать: иначе «прежняя версия» станет другим образом
if [[ -n $PREV && "$(ref_name "$PREV")" == "$IMAGE_NAME" ]]; then
  PREV_ID=$(ref_id "$PREV")
  [[ "$PREV_ID" == "$ID" ]] || die "тег $IMAGE_NAME уже принят с другим содержимым ($PREV_ID ≠ $ID). Перезапись принятого тега запрещена — соберите новый тег"
fi
say "    принята $NEW"

say "2/5 проверка образа"
if ! docker run --rm --entrypoint hermes "$IMAGE_NAME" --version >/dev/null 2>&1; then
  die "образ не запускается (hermes --version), выкатка не начата"
fi

# --- 3. выкатка ------------------------------------------------------------
say "3/5 выкатка по одному"
failed=(); rolled=(); broken=(); images=(); skipped=()
targets=(); first_dir=""
if [[ ${#ONLY[@]} -gt 0 ]]; then
  for slug in "${ONLY[@]}"; do
    if [[ -n $EXCLUDE && $slug == "$EXCLUDE" ]]; then say "  · $slug исключён из автообновления"; continue; fi
    targets+=("$AGENTS_DIR/$slug/")
  done
else
  for d in "$AGENTS_DIR"/*/; do
    slug=$(basename "$d")
    if [[ -n $EXCLUDE && $slug == "$EXCLUDE" ]]; then say "  · $slug исключён из автообновления"; continue; fi
    if [[ -n $FIRST && $slug == "$FIRST" ]]; then first_dir=$d; continue; fi
    targets+=("$d")
  done
  [[ -n $first_dir ]] && targets=("$first_dir" "${targets[@]}")
fi
[[ -n $FIRST && -n $first_dir ]] && say "  первым идёт $FIRST: его провал остановит остальных"

health_status() {
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
    "agentnya-$1" 2>/dev/null || echo missing
}

fatal_count() {
  docker logs --since "${LOG_WINDOW}s" "agentnya-$1" 2>&1 \
    | grep -Eci 'Traceback|CRITICAL|panic:|fatal error' || true
}

app_probe() {
  # Штатный пробник: приложение отвечает само, а не «процесс существует».
  # READY_CMD перекрывает его, если у агента своя проверка.
  local name="agentnya-$1" cmd
  if [[ -n $READY_CMD ]]; then
    cmd=${READY_CMD//\{container\}/$name}
    bash -c "$cmd" >/dev/null 2>&1
    return
  fi
  docker exec "$name" python3 -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8642/health', timeout=5).status==200 else 1)" >/dev/null 2>&1 \
    || docker exec "$name" hermes gateway status >/dev/null 2>&1
}

is_ready() {
  local slug=$1 name="agentnya-$1" health
  [[ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" == "true" ]] || return 1
  health=$(health_status "$slug")
  case $health in
    healthy) return 0 ;;
    unhealthy) return 1 ;;
  esac
  # healthcheck отсутствует — спрашиваем само приложение, а не PID процесса
  app_probe "$slug" || return 1
  [[ "$(fatal_count "$slug")" -eq 0 ]]
}

wait_ready() {
  local slug=$1 i
  for ((i = 0; i < READY_WAIT / 2; i++)); do
    sleep 2
    is_ready "$slug" && return 0
  done
  return 1
}

# запуск по ID образа: тег мог быть переставлен, ID — нет
start_agent() {
  local dir=$1 image_id=$2
  IMAGE="$image_id" docker compose -f "$dir/compose.yaml" up -d --force-recreate >/dev/null 2>&1
}

on_image() {
  # контейнер обязан работать именно на ожидаемом ID образа
  local slug=$1 want=$2 got
  got=$(container_image "$slug")
  got=${got//[[:space:]]/}
  [[ -n $got && $got == "$want" ]]
}

for d in "${targets[@]}"; do
  slug=$(basename "$d")
  if [[ -n ${stopped:-} ]]; then skipped+=("$slug"); continue; fi
  [[ -f "$d/compose.yaml" ]] || continue
  say "  → $slug"

  want=$(ref_id "$NEW")
  have=$(image_id_of "$(ref_name "$NEW")")
  if [[ "$have" != "$want" ]]; then
    say "    ✗ тег $(ref_name "$NEW") указывает на ${have:-несуществующий образ}, а принят $want"
    failed+=("$slug"); broken+=("$slug:digest")
    [[ -n $FIRST && $slug == "$FIRST" ]] && { stopped=1; say "    ‼ первым шёл $FIRST: остальные не тронуты"; }
    continue
  fi

  start_agent "$d" "$want"
  compose_rc=$?
  ok=0
  if [[ $compose_rc -eq 0 ]] && on_image "$slug" "$want" && wait_ready "$slug"; then
    ok=1
  fi

  if [[ $ok -eq 1 ]]; then
    images+=("$slug"$'\t'"$NEW")
    say "    ✓ $slug на $NEW"
    continue
  fi

  failed+=("$slug")
  # Диагностика точная (origin/main): отличаем «контейнер жив, но не на принятой
  # версии» от «compose не поднялся». Аварийный стоп выкатки (HEAD) остаётся ниже.
  if [[ $compose_rc -eq 0 ]] && ! on_image "$slug" "$want"; then
    got_now=$(container_image "$slug")
    say "    ✗ $slug работает не на принятой версии (${got_now:-ответ docker пустой})"
  else
    say "    ✗ $slug не готов (compose rc=$compose_rc)"
  fi
  if [[ -n $FIRST && $slug == "$FIRST" ]]; then
    stopped=1
    say "    ‼ $FIRST не поднялся: остальные агенты в этой выкатке не трогаются"
  fi
  if [[ -z $PREV ]]; then
    broken+=("$slug:нет_версии_для_отката")
    say "    ‼ откатываться некуда: агент оставлен как есть, нужен ручной разбор"
    continue
  fi

  prev_id=$(ref_id "$PREV")
  prev_tag_id=$(image_id_of "$(ref_name "$PREV")")
  if [[ "$prev_tag_id" != "$prev_id" ]]; then
    broken+=("$slug:прежний_тег_переставлен")
    say "    ‼ тег $(ref_name "$PREV") теперь указывает на ${prev_tag_id:-пусто} вместо $prev_id: откат не начат"
    continue
  fi

  start_agent "$d" "$prev_id"
  rollback_rc=$?
  back=0
  if [[ $rollback_rc -eq 0 ]] && on_image "$slug" "$prev_id" && wait_ready "$slug"; then
    back=1
  fi
  if [[ $back -eq 1 ]]; then
    rolled+=("$slug")
    images+=("$slug"$'\t'"$PREV")
    say "    ↩ $slug откатан на $PREV"
  else
    broken+=("$slug:откат_не_удался")
    say "    ‼ ОТКАТ НЕ УДАЛСЯ для $slug (rc=$rollback_rc): нужен ручной разбор"
  fi
done

# --- 4. фактические версии агентов и общий итог ----------------------------
for slug in $(printf '%s\n' "${images[@]:-}" | cut -f1 | sort -u); do
  [[ -n $slug ]] || continue
  ref=$(printf '%s\n' "${images[@]}" | awk -F'\t' -v s="$slug" '$1==s{print $2; exit}')
  [[ -n $ref ]] && printf '%s\n' "$ref" > "$STATE/agents/$slug.image"
done

# ID, нужные для отката, не должны попасть под чистку
{
  [[ -n $PREV ]] && ref_id "$PREV"
  ref_id "$NEW"
} 2>/dev/null | sort -u > "$KEEP"

if [[ ${#broken[@]} -gt 0 ]]; then
  status="rollback_failed"
elif [[ ${#failed[@]} -gt 0 ]]; then
  status="partial"
else
  status="ok"
fi

tmp="$RESULT.tmp.$$"
{
  printf '{\n  "started": "%s",\n  "finished": "%s",\n' "$STARTED" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf '  "status": "%s",\n  "tag": "%s",\n  "ref": "%s",\n  "prev": "%s",\n' \
    "$status" "$TAG" "$NEW" "$PREV"
  printf '  "agents": {'
  sep=""
  for pair in "${images[@]:-}"; do
    [[ -n $pair ]] || continue
    printf '%s"%s": "%s"' "$sep" "${pair%%$'\t'*}" "${pair#*$'\t'}"
    sep=", "
  done
  printf '},\n  "failed": ['
  sep=""
  for s in "${failed[@]:-}"; do [[ -n $s ]] || continue; printf '%s"%s"' "$sep" "$s"; sep=", "; done
  printf '],\n  "rollback_failed": ['
  sep=""
  for s in "${broken[@]:-}"; do [[ -n $s ]] || continue; printf '%s"%s"' "$sep" "$s"; sep=", "; done
  printf '],\n  "skipped": ['
  sep=""
  for s in "${skipped[@]:-}"; do [[ -n $s ]] || continue; printf '%s"%s"' "$sep" "$s"; sep=", "; done
  printf ']\n}\n'
} > "$tmp" && mv -f "$tmp" "$RESULT"

# --- 5. итог ---------------------------------------------------------------
case $status in
  ok)
    printf '%s\n' "$NEW" > "$CUR.tmp.$$" && mv -f "$CUR.tmp.$$" "$CUR"   # атомарно, после успеха
    docker image prune -f >/dev/null 2>&1 || true                        # только висячие слои
    say "4/5 принята версия $NEW"
    say "5/5 обновлены все агенты"
    exit 0
    ;;
  partial)
    say "4/5 принятая версия не менялась: остаётся ${PREV:-нет}"
    say "5/5 откатаны: ${rolled[*]:-нет}; не тронуты: ${failed[*]:-нет}; пропущены: ${skipped[*]:-нет}"
    exit 2
    ;;
  *)
    say "4/5 АВАРИЯ: откат не удался у ${broken[*]}"
    say "5/5 образы не чистились, прежняя версия ${PREV:-нет} сохранена"
    exit 3
    ;;
esac

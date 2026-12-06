#!/usr/bin/env bash
# restore.sh <slug> <архив.tgz.enc> [--force] — вернуть память агента из архива.
#
# Порядок (A08 ТЗ P0-01) — действующий том не трогается, пока копия не проверена:
#   1. сверка sha256 и расшифровка архива во временный каталог;
#   2. распаковка в отдельный временный том ($TMP), а не в данные агента;
#   3. проверка пригодности: sqlite integrity_check, обязательные файлы, размер;
#   4. шифрованная копия текущих данных (pre-restore-<ts>) — путь отката;
#   5. только теперь замена содержимого тома и запуск контейнера;
#   6. если агент не поднялся — содержимое возвращается из pre-restore, снова запуск;
#   7. маркер state/restore/<slug>.last: тот же архив дважды не применяется
#      (--force — осознанно повторить).
#
# Переменные: ROOT=/srv/agentnya  DOCKER=docker  BACKUP_KEY_FILE=  VOLROOT=
set -uo pipefail
ROOT=${ROOT:-/srv/agentnya}
DOCKER=${DOCKER:-docker}
KEY=${BACKUP_KEY_FILE:-$ROOT/secrets/backup.key}
LOG=$ROOT/backups/restore.log.tsv
MARK=$ROOT/state/restore
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

die() { echo "ОТКАЗ: $*" >&2; exit 1; }
say() { echo "$*"; }
log() { printf '%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$3" >> "$LOG"; }

SLUG=${1:-}; ARC=${2:-}; FORCE=0
[[ ${3:-} == --force ]] && FORCE=1
[[ -n $SLUG && -n $ARC ]] || die "использование: restore.sh <slug> <архив.tgz.enc> [--force]"
[[ -f $ARC ]] || die "нет файла $ARC"
[[ -s $KEY ]] || die "нет ключа шифрования $KEY — архив не прочитать"
mkdir -p "$(dirname "$LOG")" "$MARK"

data_dir() {  # $1 — slug
  if [[ -n ${VOLROOT:-} ]]; then printf '%s' "$VOLROOT/$1"; return 0; fi
  $DOCKER volume inspect -f '{{.Mountpoint}}' "agentnya-$1-data"
}

check_dbs() {  # $1 — каталог; каждый *.db обязан пройти integrity_check
  local bad=0
  while IFS= read -r -d '' db; do
    python3 - "$db" <<'PY' || bad=1
import sqlite3, sys
con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True)
row = con.execute('PRAGMA integrity_check').fetchone()
con.close()
sys.exit(0 if row and row[0] == 'ok' else 1)
PY
    [[ $bad -eq 0 ]] || { echo "  база не прошла integrity_check: $(basename "$db")" >&2; return 1; }
  done < <(find "$1" -maxdepth 2 -name '*.db' -print0 2>/dev/null)
  return 0
}

hash_of() { sha256sum "$1" | cut -d' ' -f1; }

# 0. повтор уже завершённого восстановления
sum=$(hash_of "$ARC")
if [[ -f $MARK/$SLUG.last && $FORCE -eq 0 ]] && grep -qx "$sum" "$MARK/$SLUG.last"; then
  die "этот архив уже применялся к $SLUG (маркер $MARK/$SLUG.last). Повторить осознанно: --force"
fi

# 1. проверка архива до любых действий с данными
if [[ -f $ARC.sha256 ]]; then
  want=$(cut -d' ' -f1 < "$ARC.sha256")
  [[ $want == "$sum" ]] || die "sha256 не совпадает с манифестом: архив повреждён или подменён"
  say "✓ sha256 совпадает с манифестом"
fi
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$ARC" -out "$TMP/arc.tar" \
  -pass "file:$KEY" 2>/dev/null || die "архив не расшифровывается ключом $KEY"
tar tf "$TMP/arc.tar" >/dev/null 2>&1 || die "внутри не tar: архив битый"
say "✓ расшифровка и структура архива в порядке"

# 2. распаковка в отдельный временный том
mkdir -p "$TMP/data"
tar xf "$TMP/arc.tar" -C "$TMP/data" 2>/dev/null || die "распаковка во временный том не удалась"
entries=$(find "$TMP/data" -mindepth 1 | wc -l)
[[ $entries -gt 0 ]] || die "архив пуст: восстанавливать нечего"

# 3. пригодность восстановленных данных
check_dbs "$TMP/data" || die "восстановленные базы битые — текущие данные не тронуты"
[[ -s $TMP/data/config.yaml ]] || [[ -d $TMP/data/memories ]] \
  || die "в архиве нет config.yaml и каталога memories — это не данные агента"
if [[ -f $TMP/data/memories/MEMORY.md && ! -s $TMP/data/memories/MEMORY.md ]]; then
  die "memory пуста — похоже на неполный архив"
fi
say "✓ данные пригодны: файлов $entries, базы прошли integrity_check"

# 4. страховка: шифрованная копия того, что работает сейчас
DEST=$(data_dir "$SLUG") || die "нет данных агента $SLUG (том agentnya-$SLUG-data)"
if [[ -n ${VOLROOT:-} ]]; then
  # проверочный прогон в отдельный том: каталога может ещё не быть, создаём
  mkdir -p "$DEST" || die "не создать отдельный том $DEST"
fi
[[ -d $DEST ]] || die "каталог данных $DEST не найден"
BK=$ROOT/backups/$SLUG
mkdir -p "$BK"
SAFE=$BK/pre-restore-$(date +%Y%m%d-%H%M%S).tgz.enc
tar cf "$TMP/pre.tar" -C "$DEST" . 2>/dev/null || die "не прочитать текущие данные для страховки"
openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -in "$TMP/pre.tar" -out "$SAFE" \
  -pass "file:$KEY" || die "не создать страховочную копию — данные не тронуты"
say "✓ страховка текущих данных: $(basename "$SAFE")"

restart() {
  [[ -n ${VOLROOT:-} ]] && return 0                      # в тестах контейнеров нет
  [[ -f $ROOT/agents/$SLUG/compose.yaml ]] || return 0
  $DOCKER compose -f "$ROOT/agents/$SLUG/compose.yaml" up -d --force-recreate >/dev/null 2>&1 || return 1
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 2
    [[ $($DOCKER inspect -f '{{.State.Running}}' "agentnya-$SLUG" 2>/dev/null) == true ]] && return 0
  done
  return 1
}

# 5. замена содержимого тома (страховка уже есть)
find "$DEST" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || die "не очистить том"
tar xf "$TMP/arc.tar" -C "$DEST" || {
  say "✗ распаковка в том сорвалась — возвращаю страховку"
  find "$DEST" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$SAFE" -out "$TMP/back.tar" -pass "file:$KEY" \
    && tar xf "$TMP/back.tar" -C "$DEST"
  restart || say "‼ агент не поднялся и после отката: нужен ручной разбор"
  log "$SLUG" "fail" "распаковка, откат из $(basename "$SAFE")" ""
  exit 3
}

if restart; then
  echo "$sum" >> "$MARK/$SLUG.last"
  log "$SLUG" "ok" "$(basename "$ARC")" "$entries файлов"
  say "✓ восстановлено: $SLUG из $(basename "$ARC"); агент запущен"
  exit 0
fi

say "✗ агент не поднялся на восстановленных данных — откатываю"
find "$DEST" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$SAFE" -out "$TMP/back.tar" -pass "file:$KEY" \
  && tar xf "$TMP/back.tar" -C "$DEST" || die "ОТКАТ НЕ УДАЛСЯ: данные в $SAFE, разбор вручную"
if restart; then
  log "$SLUG" "rollback" "$(basename "$ARC")" "агент поднят на прежних данных"
  say "↩ откат выполнен: $SLUG работает на прежних данных"
  exit 4
fi
log "$SLUG" "rollback_failed" "$(basename "$ARC")" "агент не поднялся ни на новых, ни на старых данных"
die "агент не поднимается ни на новых, ни на прежних данных: данные прежние, нужен ручной разбор"

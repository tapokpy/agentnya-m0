#!/usr/bin/env bash
# backup.sh — согласованный зашифрованный архив памяти каждого агента.
#
# Что делает (A07 ТЗ P0-01):
#   * sqlite-базы снимаются встроенным '.backup', а не копированием файла:
#     из живой базы с WAL иначе уезжает битый огрызок;
#   * tar → AES-256-CBC (openssl, ключ в файле 0600) → sha256 рядом с архивом;
#   * после записи архив РАСШИФРОВЫВАЕТСЯ во временный файл и читается `tar tf` —
#     нерасшифровываемый или битый архив не считается успехом;
#   * KEEP=30 дней; старые копии удаляются только ПОСЛЕ успешной проверки новой,
#     поэтому неудачный запуск не уносит предыдущую исправную копию;
#   * всё пишется в технический журнал TSV (время, агент, файл, размер, sha256, итог).
#
# Использование:  backup.sh [slug ...]        # без аргументов — все агенты
# Переменные:     ROOT=/srv/agentnya  KEEP=30  VOLROOT=  BACKUP_KEY_FILE=  DOCKER=docker
# VOLROOT — каталог, где данные агентов лежат просто папками (<VOLROOT>/<slug>);
# нужен для проверки скрипта без docker, на сервере не задаётся.
set -uo pipefail

ROOT=${ROOT:-/srv/agentnya}
KEEP=${KEEP:-30}
DOCKER=${DOCKER:-docker}
KEY=${BACKUP_KEY_FILE:-$ROOT/secrets/backup.key}
BK=$ROOT/backups
LOG=$BK/backup.log.tsv
STAMP=$(date +%Y%m%d-%H%M%S)
# рабочий каталог — на большом диске, а не в /tmp: на Олимпе /tmp это tmpfs 3,9 ГБ,
# а архив Тифоса 1,6 ГБ плюс шифрованная копия и проверка в него не влезают
TMPBASE=${TMPDIR:-$ROOT/tmp}
mkdir -p "$TMPBASE"
TMP=$(mktemp -d "$TMPBASE/bk.XXXXXX")
trap 'rm -rf "$TMP"' EXIT

say() { echo "$*"; }
log() { printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$3" "$4" "$5" >> "$LOG"; }

mkdir -p "$BK" || { echo "ОТКАЗ: не создать $BK" >&2; exit 1; }

# --- ключ шифрования: только файл 0600, в журнал и вывод не попадает ----------
if [[ ! -s $KEY ]]; then
  mkdir -p "$(dirname "$KEY")" && chmod 700 "$(dirname "$KEY")"
  ( umask 077; openssl rand -hex 32 > "$KEY" ) || { echo "ОТКАЗ: не создать ключ $KEY" >&2; exit 1; }
  say "ключ шифрования создан: $KEY — сохраните его отдельно, без ключа архивы не читаются"
fi
[[ $(stat -c %a "$KEY" 2>/dev/null) == 600 ]] || chmod 600 "$KEY" 2>/dev/null || true
[[ -s $KEY ]] || { echo "ОТКАЗ: ключ $KEY пуст" >&2; exit 1; }

data_dir() {  # $1 — том, $2 — slug
  if [[ -n ${VOLROOT:-} ]]; then printf '%s' "$VOLROOT/$2"; return 0; fi
  $DOCKER volume inspect -f '{{.Mountpoint}}' "$1"
}

snapshot_db() {  # $1 — живая база, $2 — куда положить снимок
  python3 - "$1" "$2" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close(); src.close()
PY
}

check_db() {  # снимок должен читаться и проходить quick_check
  python3 - "$1" <<'PY'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
row = con.execute('PRAGMA quick_check').fetchone()
con.close()
sys.exit(0 if row and row[0] == 'ok' else 1)
PY
}

list_agents() {
  if [[ $# -gt 0 ]]; then printf '%s\n' "$@"; return; fi
  if [[ -n ${VOLROOT:-} ]]; then
    for d in "$VOLROOT"/*/; do [[ -d $d ]] && basename "$d"; done
  else
    $DOCKER volume ls --format '{{.Name}}' | sed -n 's/^agentnya-\(.*\)-data$/\1/p'
  fi
}

slugs=$(list_agents "$@")
[[ -n $slugs ]] || { echo "ОТКАЗ: агентов не найдено (ни томов agentnya-*-data, ни каталогов в VOLROOT)" >&2; exit 1; }

fail_total=0
while read -r slug; do
  [[ -n $slug ]] || continue
  src=$(data_dir "agentnya-$slug-data" "$slug") || {
    log "$slug" - - - "нет данных агента"; say "✗ $slug: нет данных"; fail_total=1; continue; }
  [[ -d $src ]] || { log "$slug" - - - "каталог $src не найден"; say "✗ $slug: каталог данных не найден"; fail_total=1; continue; }

  work=$TMP/$slug
  mkdir -p "$work/dbs"

  # 1. снимки баз — до архива, иначе tar унесёт недописанный WAL
  db_fail=0
  while IFS= read -r -d '' db; do
    name=$(basename "$db")
    if ! snapshot_db "$db" "$work/dbs/$name" || ! check_db "$work/dbs/$name"; then
      log "$slug" - - - "sqlite-снимок $name не прошёл проверку"
      say "✗ $slug: база $name не снята"
      db_fail=1
    fi
  done < <(find "$src" -maxdepth 2 -name '*.db' -print0 2>/dev/null)
  [[ $db_fail -eq 0 ]] || { fail_total=1; continue; }

  # 2. один tar: файлы тома + снимки баз вместо живых баз
  #    Код 1 у tar — «каталог изменился во время чтения»: агент живёт и пишет.
  #    Это не сбой копии: пригодность архива всё равно проверяется чтением ниже.
  excl=(--exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' --exclude='*.db-journal'
        --exclude='*.sock')
  tar cf "$work/full.tar" -C "$src" "${excl[@]}" . 2>"$work/tar.err"
  tar_rc=$?
  if [[ $tar_rc -ne 0 && $tar_rc -ne 1 ]]; then
    log "$slug" - - - "tar не удался (код $tar_rc)"
    say "✗ $slug: сборка архива не удалась (код $tar_rc)"; fail_total=1; continue
  fi
  if [[ $tar_rc -eq 1 ]]; then
    log "$slug" - - - "том менялся во время копирования, архив проверяется"
    say "… $slug: том менялся во время копирования, проверяю архив"
  fi
  if compgen -G "$work/dbs/*" >/dev/null; then
    tar rf "$work/full.tar" -C "$work/dbs" . 2>/dev/null || {
      log "$slug" - - - "снимки баз не попали в архив"; say "✗ $slug: снимки не в архиве"; fail_total=1; continue; }
  fi

  # 3. шифрование, затем обратная проверка расшифровкой и чтением tar
  out=$BK/$slug
  mkdir -p "$out"
  part=$out/$STAMP.tgz.enc.partial
  final=$out/$STAMP.tgz.enc
  if ! openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt \
        -in "$work/full.tar" -out "$part" -pass "file:$KEY"; then
    rm -f "$part"; log "$slug" - - - "шифрование не удалось"; say "✗ $slug: шифрование"; fail_total=1; continue
  fi
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$part" \
        -out "$work/check.tar" -pass "file:$KEY" 2>/dev/null || ! tar tf "$work/check.tar" >/dev/null 2>&1; then
    rm -f "$part"; log "$slug" - - - "архив не расшифровывается или битый"
    say "✗ $slug: архив не прошёл проверку"; fail_total=1; continue
  fi
  # в архиве не должно быть живых файлов WAL/SHM и журнала sqlite
  if tar tf "$work/check.tar" | grep -qE '\.db-(wal|shm|journal)$'; then
    rm -f "$part"; log "$slug" - - - "в архиве остались WAL/SHM живых баз"
    say "✗ $slug: в архиве WAL/SHM"; fail_total=1; continue
  fi
  mv -f "$part" "$final"
  sum=$(sha256sum "$final" | cut -d' ' -f1)
  printf '%s  %s\n' "$sum" "$(basename "$final")" > "$final.sha256"
  size=$(du -h "$final" | cut -f1)
  log "$slug" "$(basename "$final")" "$size" "$sum" "ok"
  say "✓ $slug: $size, sha256 ${sum:0:16}…"

  # 4. retention — только теперь, и только архивы старше KEEP дней
  find "$out" -maxdepth 1 -name '*.tgz.enc' -mtime +"$KEEP" -print 2>/dev/null |
    while read -r old; do log "$slug" "$(basename "$old")" - - "удалено: старше ${KEEP}д"; rm -f "$old" "$old.sha256"; done
  find "$out" -maxdepth 1 -name '*.tgz' -mtime +"$KEEP" -delete 2>/dev/null || true   # старые открытые
done <<< "$slugs"

if [[ $fail_total -ne 0 ]]; then
  say "ИТОГ: есть неудачные копии, прежние архивы не тронуты (журнал $LOG)"
  # уведомление администратора: событие в панели + внешний канал, если он задан
  bash "$(dirname "$0")/notify.sh" critical "резервная копия" \
       "есть неудачные копии, прежние архивы целы (журнал $LOG)" >/dev/null 2>&1 || true
  exit 2
fi
say "ИТОГ: копии созданы и проверены, журнал $LOG"

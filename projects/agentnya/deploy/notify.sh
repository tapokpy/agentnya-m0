#!/usr/bin/env bash
# notify.sh — уведомление администратора из скриптов Олимпа.
#
# Пишет событие в базу панели (его видно в веб-панели и в журнале событий) и,
# если задан NOTIFY_CMD, вызывает внешний канал (например, отправку в Telegram).
# Телеграм-токен в скрипт не встраивается: канал передаётся командой окружения.
#
# Использование: notify.sh <critical|warning|info> "<что случилось>" "<подробности>"
# Переменные:    ROOT=/srv/agentnya  SIDECAR_DB=$ROOT/panel.db  NOTIFY_CMD=""
# Код возврата:  0 — событие записано (или базы ещё нет), 1 — не записалось и NOTIFY_CMD не сработал.
set -uo pipefail

SEV=${1:-info}
ACTION=${2:-событие}
DETAIL=${3:-}
ROOT=${ROOT:-/srv/agentnya}
DB=${SIDECAR_DB:-$ROOT/panel.db}
LOG="$ROOT/logs/notify.tsv"
mkdir -p "$(dirname "$LOG")" 2>/dev/null || true

stamp=$(date '+%Y-%m-%d %H:%M:%S')
rc=0

if [[ -f $DB ]]; then
  python3 - "$DB" "$SEV" "$ACTION" "$DETAIL" "$stamp" <<'PY' || rc=1
import sqlite3, sys
db, sev, action, detail, stamp = sys.argv[1:6]
con = sqlite3.connect(db, timeout=10)
con.execute("INSERT INTO events(actor, tenant_id, action, result, ts, severity) "
            "VALUES ('скрипт', NULL, ?, ?, ?, ?)",
            (action[:80], detail[:400], stamp, sev))
con.commit()
con.close()
PY
else
  echo "нет базы панели: $DB" >&2
  rc=1
fi

printf '%s\t%s\t%s\t%s\t%s\n' "$stamp" "$SEV" "$ACTION" "$DETAIL" "$([[ $rc -eq 0 ]] && echo ok || echo fail)" >> "$LOG"

if [[ -n ${NOTIFY_CMD:-} ]]; then
  if ! MSG="[$SEV] $ACTION — $DETAIL" bash -c "$NOTIFY_CMD"; then
    echo "внешний канал не сработал: NOTIFY_CMD" >&2
    rc=1
  fi
fi

echo "$SEV: $ACTION — $DETAIL"
exit $rc

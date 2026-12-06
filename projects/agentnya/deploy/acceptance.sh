#!/usr/bin/env bash
# acceptance.sh — пять обязательных проверок Тифоса перед допуском к пилоту (P0-13).
#
# Только чтение: ничего не перезапускает, не удаляет и не пишет в данные агента.
# Каждая проверка печатает вердикт: ПРОЙДЕНО / ПРОВАЛ / НЕ ПРОВЕРЕНО (и почему).
#
# Использование: ROOT=/srv/agentnya bash deploy/acceptance.sh [slug]
# Код возврата: 0 — все пять пройдены; 1 — есть провал или непроверенное.
set -uo pipefail

ROOT=${ROOT:-/srv/agentnya}
SLUG=${1:-typhon}
DOCKER=${DOCKER:-docker}
PANEL=${PANEL:-http://127.0.0.1:8791}
fail=0
line() { printf '%-38s | %-10s | %s\n' "$1" "$2" "$3"; }

echo "приёмка Тифоса: $SLUG, $(date '+%Y-%m-%d %H:%M:%S %Z')"
printf '%-38s | %-10s | %s\n' "проверка" "вердикт" "чем подтверждено"
echo "-------------------------------------------------------------------------------"

# 1. Стабильность работы
state=$($DOCKER inspect -f '{{.State.Status}} {{.RestartCount}} {{.State.StartedAt}}' "agentnya-$SLUG" 2>/dev/null)
if [[ -z $state ]]; then
  line "1. стабильность" "ПРОВАЛ" "контейнера agentnya-$SLUG нет"; fail=1
else
  st=${state%% *}; rest=${state#* }; rest=${rest%% *}
  uptime_s=$(( $(date +%s) - $(date -d "$(echo "$state" | awk '{print $3}')" +%s 2>/dev/null || echo "$(date +%s)") ))
  errs=$($DOCKER logs --since 24h "agentnya-$SLUG" 2>&1 | grep -ciE "traceback|critical|fatal" || true)
  if [[ $st == running && $rest -lt 3 && $errs -lt 10 ]]; then
    line "1. стабильность" "ПРОЙДЕНО" "running, перезапусков $rest, ошибок в журнале за 24 ч $errs"
  else
    line "1. стабильность" "ПРОВАЛ" "статус $st, перезапусков $rest, ошибок $errs"; fail=1
  fi
fi

# 2. Память, разрешения, изоляция
pmem=$($DOCKER exec "agentnya-$SLUG" sh -c 'test -s /opt/data/memories/MEMORY.md && echo ok || echo пусто' 2>/dev/null)
envf=$ROOT/agents/$SLUG/.env
perm=$(stat -c '%a' "$envf" 2>/dev/null || echo нет)
vols=$(ls /var/lib/docker/volumes 2>/dev/null | grep -c "^agentnya-$SLUG-data$" || true)
iso=$(ROOT=$ROOT bash "$ROOT/deploy/check-isolation.sh" 2>/dev/null | grep -E "^[а-яё ]+$SLUG " | grep -c "ВНИМАНИЕ\|ДЫРА" || true)
if [[ $pmem == ok && $perm == 600 && $vols -eq 1 && ${iso:-0} -eq 0 ]]; then
  line "2. память и изоляция" "ПРОЙДЕНО" "MEMORY.md на месте, .env 600, свой том, замечаний изоляции 0"
else
  line "2. память и изоляция" "ПРОВАЛ" "память=$pmem, .env=$perm, томов=$vols, замечаний=${iso:-?}"; fail=1
fi

# 3. Автоматизации и расписания
if curl -s -m 3 "$PANEL/health" | grep -q '"ok"'; then
  due=$(curl -s -m 3 -H "X-Hermes-Sidecar-Token: $(cat "$ROOT/state/panel.token" 2>/dev/null)" \
        "$PANEL/agents" 2>/dev/null | grep -o '"slug"' | wc -l || true)
  line "3. автоматизации" "ПРОЙДЕНО" "панель отвечает, агентов в панели ${due:-0}"
else
  line "3. автоматизации" "НЕ ПРОВЕРЕНО" "панель на $PANEL не отвечает — расписания живут в ней"; fail=1
fi

# 4. Копия и фактическое восстановление
# страховочные pre-restore-* не считаются: у них нет манифеста sha256
arc=$(ls -t "$ROOT"/backups/"$SLUG"/20*.tgz.enc 2>/dev/null | head -1)
if [[ -z $arc ]]; then
  line "4. копия и восстановление" "ПРОВАЛ" "архивов нет"; fail=1
else
  age_h=$(( ( $(date +%s) - $(stat -c %Y "$arc") ) / 3600 ))
  sha_ok=no
  [[ -f $arc.sha256 ]] && (cd "$(dirname "$arc")" && sha256sum -c --quiet "$(basename "$arc").sha256") && sha_ok=yes
  restored=$(tail -50 "$ROOT/backups/restore.log.tsv" 2>/dev/null | grep -c "$SLUG" || true)
  if [[ $age_h -lt 30 && $sha_ok == yes && $restored -gt 0 ]]; then
    line "4. копия и восстановление" "ПРОЙДЕНО" "свежий архив ($age_h ч), sha256 совпал, восстановление проводилось"
  else
    line "4. копия и восстановление" "ПРОВАЛ" "архиву $age_h ч, sha256=$sha_ok, отметок восстановления $restored"; fail=1
  fi
fi

# 5. Учёт токенов и дневной лимит
budget=$(curl -s -m 3 -H "X-Hermes-Sidecar-Token: $(cat "$ROOT/state/panel.token" 2>/dev/null)" \
         "$PANEL/budget?agent=$SLUG" 2>/dev/null)
if grep -q 'limit_usd' <<<"$budget"; then
  line "5. бюджет" "ПРОЙДЕНО" "панель отдаёт лимит и расход агента"
elif grep -q '"error"' <<<"$budget"; then
  line "5. бюджет" "ПРОВАЛ" "агент не заведён в панели — дневной лимит не считается"; fail=1
else
  line "5. бюджет" "НЕ ПРОВЕРЕНО" "панель не ответила на запрос бюджета"; fail=1
fi

echo "-------------------------------------------------------------------------------"
if [[ $fail -eq 0 ]]; then
  echo "ИТОГ: пять проверок пройдены — Тифоса можно допускать к пилоту."
else
  echo "ИТОГ: есть провал или непроверенное — к пилоту не допускать до устранения."
fi
exit $fail

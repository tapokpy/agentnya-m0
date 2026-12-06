#!/usr/bin/env bash
# check-isolation.sh — повторяемая проверка изоляции агентов на сервере (только чтение).
#
# Запускать на хосте Olimp (там, где живут контейнеры agentnya-*):
#   bash check-isolation.sh [slug ...] > isolation-$(date +%F).txt
#
# Ничего не меняет: ни один контейнер не перезапускается, файлы не правятся.
# Каждая строка — «ПРОВЕРКА | факт | итог», чтобы отчёт можно было приложить к приёмке.
set -uo pipefail

SLUGS=("$@")
if [[ ${#SLUGS[@]} -eq 0 ]]; then
  mapfile -t SLUGS < <(docker ps --format '{{.Names}}' | sed -n 's/^agentnya-\(.*\)$/\1/p' | sort)
fi
[[ ${#SLUGS[@]} -ge 1 ]] || { echo "нет контейнеров agentnya-*"; exit 1; }

row() { printf '%-34s | %-58s | %s\n' "$1" "$2" "$3"; }
head_row() { printf '%-34s | %-58s | %s\n' "ПРОВЕРКА" "ФАКТ" "ИТОГ"; \
             printf '%s\n' "-----------------------------------+------------------------------------------------------------+--------"; }

echo "изоляция агентов, $(date -u +%FT%TZ), хост $(hostname), агентов: ${#SLUGS[@]}"
head_row

for s in "${SLUGS[@]}"; do
  c="agentnya-$s"
  if ! docker inspect "$c" >/dev/null 2>&1; then
    row "агент $s" "контейнера $c нет" "пропуск"; continue
  fi

  mount=$(docker inspect -f '{{range .Mounts}}{{.Name}}:{{.Destination}} {{end}}' "$c")
  own=$(grep -c "agentnya-$s-data:/opt/data" <<<"$mount")
  foreign=$(grep -o 'agentnya-[a-z0-9-]*-data' <<<"$mount" | grep -v "^agentnya-$s-data$" | tr '\n' ' ')
  row "тома $s" "свой: $own, чужих: ${foreign:-нет}" "$([[ $own -ge 1 && -z $foreign ]] && echo ок || echo ВНИМАНИЕ)"

  sock=$(docker inspect -f '{{range .Mounts}}{{.Source}} {{end}}' "$c" | grep -c docker.sock)
  row "docker.sock $s" "монтирований: $sock" "$([[ $sock -eq 0 ]] && echo ок || echo ДЫРА)"

  priv=$(docker inspect -f '{{.HostConfig.Privileged}}' "$c")
  caps=$(docker inspect -f '{{.HostConfig.CapDrop}}' "$c")
  row "привилегии $s" "privileged=$priv cap_drop=$caps" \
      "$([[ $priv == false && $caps == *ALL* ]] && echo ок || echo ВНИМАНИЕ)"

  ro=$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$c")
  row "корень только чтение $s" "readonly=$ro" "$([[ $ro == true ]] && echo ок || echo ВНИМАНИЕ)"

  net=$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$c")
  row "сети $s" "${net% }" "$(grep -qw "agentnya-$s" <<<"$net" && echo ок || echo ВНИМАНИЕ)"

  envf="/srv/agentnya/agents/$s/.env"
  if [[ -r $envf ]]; then
    mode=$(stat -c %a "$envf")
    row "ключи $s" "$envf режим $mode" "$([[ $mode == 600 || $mode == 400 ]] && echo ок || echo ВНИМАНИЕ)"
  else
    row "ключи $s" "$envf не читается" "пропуск"
  fi
done

if [[ ${#SLUGS[@]} -ge 2 ]]; then
  a="${SLUGS[0]}"; b="${SLUGS[1]}"
  ha=$(docker exec "agentnya-$a" sh -c 'sha256sum /opt/data/config.yaml 2>/dev/null | cut -d" " -f1' || true)
  hb=$(docker exec "agentnya-$b" sh -c 'sha256sum /opt/data/config.yaml 2>/dev/null | cut -d" " -f1' || true)
  row "разные данные $a/$b" "sha256 ${ha:-—} / ${hb:-—}" "$([[ -n $ha && -n $hb && $ha != $hb ]] && echo ок || echo ВНИМАНИЕ)"

  grab=$(docker exec "agentnya-$a" sh -c 'ls /opt/data/../agentnya-'"$b"'-data 2>&1 | head -1' || true)
  row "чтение данных $b из $a" "$(echo "$grab" | cut -c1-58)" "$(grep -qi 'no such\|not found\|denied' <<<"$grab" && echo ок || echo ДЫРА)"

  hit=$(docker exec "agentnya-$a" sh -c "python3 - <<'PY'
import socket, sys
try:
    socket.create_connection(('agentnya-$b', 8642), timeout=3).close()
    print('connected')
except Exception as e:
    print(type(e).__name__)
PY" || true)
  row "API соседа $b из $a" "$(echo "$hit" | tail -1)" "$(grep -qv connected <<<"$hit" && echo ок || echo ВНИМАНИЕ)"
fi

echo
echo "итог: строки со ВНИМАНИЕ/ДЫРА — разбирать до приёмки; «ок» без живого docker не считается."

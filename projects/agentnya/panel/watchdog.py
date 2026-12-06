#!/usr/bin/env python3
"""Сторож агентов Олимпа: находит сбой, перезапускает, сообщает админу (A09).

Что проверяет за один проход:
  * контейнер каждого агента в базе панели: есть ли, запущен ли, не циклично ли
    перезапускается, есть ли healthcheck и что он говорит;
  * журнал контейнера за окно проверки — Traceback/CRITICAL как признак падения
    приложения, а не только «status=running»;
  * расписание агента: если задача просрочена больше чем на LATE_S — это тревога,
    но НЕ повод перезапускать (агент жив, вопрос в расписании);
  * ресурсы хоста: память и диск против порогов.

Правила перезапуска:
  * намеренно остановленный агент (paused / «остановлен» в панели) не трогается;
  * сбой считается подтверждённым только на втором подряд проходе — одиночный
    промах docker не поднимает контейнер зря;
  * не больше MAX_ATTEMPTS перезапусков на агента в сутки;
  * после перезапуска проверяется готовность; результат — в журнал панели;
  * если перезапуск не помог, в событие попадают варианты решения.

Токены не расходуются: сторож не обращается к модели, только к docker и базе.

Запуск:  watchdog.py --once        (для cron/systemd-timer, каждые N часов)
         watchdog.py --loop        (живой цикл, интервал WATCH_INTERVAL_S)
         watchdog.py --dry-run     (только отчёт, без перезапусков)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(os.environ.get('SIDECAR_BASE') or '/opt/data/projects/agentnya')
DB = Path(os.environ.get('SIDECAR_DB') or (BASE / 'panel.db'))
STATE = Path(os.environ.get('WATCH_STATE') or (BASE / 'state' / 'watchdog.json'))
DOCKER = os.environ.get('DOCKER') or 'docker'
INTERVAL_S = int(os.environ.get('WATCH_INTERVAL_S') or 3 * 3600)   # несколько раз в сутки
LOG_WINDOW_S = int(os.environ.get('WATCH_LOG_WINDOW_S') or 900)
READY_WAIT_S = int(os.environ.get('WATCH_READY_WAIT_S') or 60)
MAX_ATTEMPTS = int(os.environ.get('WATCH_MAX_ATTEMPTS') or 3)      # в сутки на агента
LATE_S = int(os.environ.get('WATCH_LATE_S') or 600)
MEM_FREE_MIN_MB = int(os.environ.get('WATCH_MEM_FREE_MIN_MB') or 300)
DISK_FREE_MIN_PCT = int(os.environ.get('WATCH_DISK_FREE_MIN_PCT') or 10)
MSK = 3


def now_msk() -> str:
    return (datetime.utcnow() + timedelta(hours=MSK)).strftime('%Y-%m-%d %H:%M:%S')


def run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    """Обёртка над docker: в тестах подменяется, поэтому никаких глобальных вызовов."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or '') + (p.stderr or '')
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, f'{type(e).__name__}: {e}'


def inspect(name: str) -> dict | None:
    rc, out = run([DOCKER, 'inspect', '--format',
                   '{{json .State}}|{{json .Config.Healthcheck}}', name])
    if rc != 0 or '|' not in out:
        return None
    state_s, _, health_s = out.strip().partition('|')
    try:
        state = json.loads(state_s)
    except ValueError:
        return None
    return {'running': bool(state.get('Running')), 'status': state.get('Status'),
            'restarts': state.get('RestartCount'), 'exit': state.get('ExitCode'),
            'health': (state.get('Health') or {}).get('Status'),
            'healthcheck': health_s.strip() not in ('null', '', '{}')}


def fatal_lines(name: str) -> int:
    rc, out = run([DOCKER, 'logs', '--since', f'{LOG_WINDOW_S}s', name])
    if rc != 0:
        return 0
    marks = ('Traceback (most recent call last)', 'CRITICAL', 'panic:', 'fatal error')
    return sum(1 for line in out.splitlines() if any(m in line for m in marks))


def wait_ready(name: str, budget: int = READY_WAIT_S) -> bool:
    end = time.time() + budget
    while time.time() < end:
        st = inspect(name)
        if st and st['running'] and st['health'] in (None, 'healthy') and fatal_lines(name) == 0:
            return True
        time.sleep(3)
    return False


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, STATE)


def panel_db() -> sqlite3.Connection | None:
    if not DB.exists():
        return None
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def event(con, tid: int | None, action: str, result: str, severity: str = 'info') -> None:
    con.execute('INSERT INTO events(tenant_id, ts, action, result, severity) VALUES (?,?,?,?,?)',
                (tid, now_msk(), action[:80], result[:400], severity))
    con.commit()


def notify(action: str, detail: str, severity: str = 'info') -> None:
    """Уведомление администратора вне панели: только если задан NOTIFY_CMD.

    По умолчанию событие уже записано в базу панели, поэтому молчание здесь —
    не потеря информации, а отсутствие внешнего канала.
    """
    con = panel_db()
    if con is not None:
        event(con, None, action, detail, severity)
        con.close()
    cmd = os.environ.get('NOTIFY_CMD')
    if not cmd:
        return
    env = dict(os.environ, MSG=f'[{severity}] {action} — {detail}')
    try:
        subprocess.run(cmd, shell=True, env=env, timeout=30, check=False)
    except Exception as exc:  # noqa: BLE001 — уведомление не должно ронять сторожа
        print(f'уведомление не ушло: {exc}', file=sys.stderr)


def host_resources() -> list[str]:
    """Память и диск хоста — только предупреждения: это не повод перезапускать агента."""
    problems = []
    try:
        mem = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            k, _, v = line.partition(':')
            mem[k] = int(v.strip().split()[0]) // 1024
        free_mb = mem.get('MemAvailable', 0)
        if free_mb and free_mb < MEM_FREE_MIN_MB:
            problems.append(f'память: свободно {free_mb} МБ < {MEM_FREE_MIN_MB} МБ')
    except Exception:  # noqa: BLE001
        pass
    try:
        total, used, free = shutil.disk_usage('/')
        pct = free * 100.0 / total if total else 100
        if pct < DISK_FREE_MIN_PCT:
            problems.append(f'диск: свободно {pct:.0f}% < {DISK_FREE_MIN_PCT}%')
    except Exception:  # noqa: BLE001
        pass
    return problems


def due_schedule_problems(con, tid: int) -> list[str]:
    """Просроченная задача: агент жив, поэтому только предупреждение."""
    out = []
    try:
        rows = con.execute('SELECT title, at_time, days, last_run, status FROM schedules '
                           'WHERE tenant_id=? AND enabled=1', (tid,)).fetchall()
    except sqlite3.Error:
        return out
    today = (datetime.utcnow() + timedelta(hours=MSK)).date()
    for r in rows:
        at = str(r['at_time'] or '')
        if not at or ':' not in at:
            continue
        if r['last_run'] and str(r['last_run'])[:10] == today.isoformat():
            continue
        try:
            hh, mm = (int(x) for x in at.split(':')[:2])
        except ValueError:
            continue
        planned = datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm)
        if (datetime.now() - planned).total_seconds() > LATE_S:
            out.append(f"расписание «{r['title']}» на {at} не выполнено")
    return out


SOLUTIONS = [
    'посмотреть журнал: docker logs --tail 200 agentnya-{slug}',
    'проверить переменные в {root}/agents/{slug}/.env (ключ, токен, SIDECAR_URL)',
    'проверить лимит: если в панели «остановлен по лимиту» — поднять лимит или ждать новых суток',
    'проверить память сервера: free -m; при нехватке — временно остановить другого агента',
    'крайний случай: docker compose -f {root}/agents/{slug}/compose.yaml up -d --force-recreate',
]


def check_agent(con, row, state: dict, dry: bool, root: Path) -> list[str]:
    """Один проход по агенту. Возвращает строки отчёта (пусто = всё в порядке)."""
    slug, tid = row['slug'], row['id']
    name = f'agentnya-{slug}'
    report: list[str] = []
    st = state.setdefault(slug, {'fails': 0, 'attempts': {}, 'notified': False})
    today = (datetime.utcnow() + timedelta(hours=MSK)).strftime('%Y-%m-%d')
    st['attempts'] = {k: v for k, v in (st.get('attempts') or {}).items() if k == today}

    if row['paused']:
        st['fails'] = 0
        return report                       # остановлен намеренно — не трогаем

    info = inspect(name)
    health_ok = bool(info and info['running'] and info['health'] in (None, 'healthy'))
    fatals = fatal_lines(name) if info and info['running'] else 0
    problems: list[str] = []
    if info is None:
        problems.append('контейнера нет')
    elif not info['running']:
        problems.append(f"контейнер не запущен (status={info['status']}, exit={info['exit']})")
    else:
        if info['health'] == 'unhealthy':
            problems.append('healthcheck: unhealthy')
        if fatals:
            problems.append(f'в журнале за {LOG_WINDOW_S // 60} мин: {fatals} фатальных строк')
        if info['restarts'] is not None and info['restarts'] >= 5:
            problems.append(f"цикл перезапусков: RestartCount={info['restarts']}")
    problems += due_schedule_problems(con, tid)
    report += problems

    if health_ok and fatals == 0:
        st['fails'] = 0
        return report

    st['fails'] = int(st.get('fails') or 0) + 1
    if st['fails'] < 2:
        report.append('сбой единичный: ждём подтверждения на следующем проходе')
        return report

    used = int(st['attempts'].get(today) or 0)
    if used >= MAX_ATTEMPTS:
        msg = (f'перезапуски исчерпаны ({used}/{MAX_ATTEMPTS} за сутки). '
               'Варианты: ' + '; '.join(s.format(slug=slug, root=root) for s in SOLUTIONS[:3]))
        event(con, tid, 'сторож: нужен человек', msg, severity='bad')
        report.append(msg)
        return report

    if dry:
        report.append('dry-run: перезапуск не выполнялся')
        return report

    st['attempts'][today] = used + 1
    event(con, tid, 'сторож: перезапуск',
          f"попытка {used + 1}/{MAX_ATTEMPTS}: {', '.join(problems) or 'признаки сбоя'}")
    run([DOCKER, 'restart', name], timeout=90)
    if wait_ready(name):
        st['fails'] = 0
        st['notified'] = False
        event(con, tid, 'сторож: восстановлен',
              f'агент {slug} поднялся после перезапуска {used + 1}/{MAX_ATTEMPTS}')
        report.append(f'↩ {slug} восстановлен перезапуском')
        var = os.environ.get('WATCH_NOTIFY_CMD')   # свой канал уведомления, если задан
        if var:
            subprocess.run(var.replace('{slug}', slug).replace('{status}', 'восстановлен'),
                           shell=True, capture_output=True)
    else:
        msg = ('перезапуск не помог. Варианты: '
               + '; '.join(s.format(slug=slug, root=root) for s in SOLUTIONS))
        event(con, tid, 'сторож: не восстановлен', msg, severity='bad')
        report.append(msg)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description='сторож агентов Олимпа')
    ap.add_argument('--once', action='store_true', help='один проход (для cron)')
    ap.add_argument('--loop', action='store_true', help='цикл с интервалом WATCH_INTERVAL_S')
    ap.add_argument('--dry-run', action='store_true', help='только отчёт, без перезапусков')
    ap.add_argument('--interval', type=int, default=INTERVAL_S)
    a = ap.parse_args()
    if not (a.once or a.loop):
        a.once = True

    con = panel_db()
    if con is None:
        print(f'нет базы панели {DB}: сторожить нечего', file=sys.stderr)
        return 1
    state = load_state()

    def pass_once() -> int:
        rows = con.execute('SELECT id, slug, paused FROM tenants ORDER BY slug').fetchall()
        problems = 0
        restarted: list[str] = []
        for row in rows:
            lines = check_agent(con, row, state, a.dry_run, Path('/srv/agentnya'))
            for line in lines:
                print(f"{row['slug']}: {line}")
                if 'перезапущ' in line or 'восстановлен' in line:
                    restarted.append(f"{row['slug']}: {line}")
            problems += len(lines)
        for p in host_resources():
            print(f'хост: {p}')
            problems += 1
        save_state(state)
        print(f'проход {now_msk()}: агентов {len(rows)}, замечаний {problems}')
        # P0-09: администратор узнаёт и об успешном восстановлении, и о неудаче
        if restarted:
            notify('восстановление агента', '; '.join(restarted)[:400], 'info')
        if problems:
            notify('сторож агентов', f'замечаний {problems}, подробности в журнале панели',
                   'warning' if not restarted else 'info')
        return 0 if problems == 0 else 2

    if a.once:
        return pass_once()
    while True:
        pass_once()
        time.sleep(max(60, a.interval))


if __name__ == '__main__':
    sys.exit(main())

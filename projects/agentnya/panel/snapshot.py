#!/usr/bin/env python3
"""Снимок состояния для панели Олимпа (фаза A1 — только чтение).
Пишет JSON рядом с панелью в статике webui. Ничего не меняет на серверах."""
import json, os, socket, sqlite3, subprocess, time, pathlib, datetime

MSK = datetime.timezone(datetime.timedelta(hours=3))  # Минск, без перехода на летнее

BASE = pathlib.Path('/opt/data/projects/agentnya')
DB = BASE / 'panel.db'
# A04: снимок хранится рядом с панелью (каталог 0700) и отдаётся gate только
# после проверки сессии. В публичном static webui он отдавался без входа.
OUT = BASE / 'panel' / 'state' / 'olimp-panel.json'
HOST_IP = '45.15.186.128'
SSH_KEY = pathlib.Path('/opt/data/.ssh/id_ed25519')

def init_db():
    BASE.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript('''
    CREATE TABLE IF NOT EXISTS tenants(
      id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, display_name TEXT,
      profile_path TEXT, bot_token_ref TEXT, plan TEXT DEFAULT 'test',
      quota_tokens_day INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
      created_at TEXT DEFAULT (datetime('now')));
    CREATE TABLE IF NOT EXISTS usage_daily(
      tenant_id INTEGER, date TEXT, tokens_in INTEGER DEFAULT 0,
      tokens_out INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0,
      PRIMARY KEY(tenant_id, date));
    CREATE TABLE IF NOT EXISTS events(
      id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT (datetime('now')),
      actor TEXT, tenant_id INTEGER, action TEXT, result TEXT);
    ''')
    con.commit()
    return con

def ssh_probe():
    """Читает состояние сервера, только если уже есть ключ. Иначе честно говорит 'нет ключа'."""
    open_ = False
    try:
        s = socket.create_connection((HOST_IP, 22), timeout=4); s.close(); open_ = True
    except OSError:
        pass
    # адрес, порт SSH и наличие ключа наружу не отдаём: панели нужны только
    # «сервер отвечает» и цифры RAM/диска
    info = {'reachable': False, 'uptime': None, 'mem': None, 'disk': None, 'error': None}
    if not (open_ and SSH_KEY.exists()):
        info['error'] = None if open_ else 'порт 22 не отвечает'
        return info
    cmd = ('hostname; uptime -p; free -m | awk \'/Mem:/{print $2" "$3" "$7}\'; '
           'df -h / | awk \'NR==2{print $2" "$3" "$4" "$5}\'; '
           'docker ps --format "{{.Names}}" 2>/dev/null | wc -l')
    try:
        r = subprocess.run(['ssh', '-i', str(SSH_KEY), '-o', 'BatchMode=yes',
                            '-o', 'StrictHostKeyChecking=no', '-o', 'ConnectTimeout=6',
                            f'root@{HOST_IP}', cmd], capture_output=True, text=True, timeout=25)
        if r.returncode == 0:
            lines = [x.strip() for x in r.stdout.strip().splitlines()]
            if len(lines) >= 5:
                info.update(reachable=True, uptime=lines[1],
                            mem={'total_mb': int(lines[2].split()[0]), 'used_mb': int(lines[2].split()[1]),
                                 'available_mb': int(lines[2].split()[2])},
                            disk={'size': lines[3].split()[0], 'used': lines[3].split()[1],
                                  'avail': lines[3].split()[2], 'use_pct': lines[3].split()[3]},
                            containers=int(lines[4] or 0))
        else:
            info['error'] = (r.stderr or 'ssh отказал').strip().splitlines()[-1][:160]
    except Exception as e:  # noqa: BLE001
        info['error'] = str(e)[:160]
    return info

def main():
    con = init_db()
    tenants = [dict(zip(['id', 'slug', 'display_name', 'profile_path', 'plan', 'status'], r))
               for r in con.execute('SELECT id, slug, display_name, profile_path, plan, status FROM tenants ORDER BY id')]
    usage = {}
    for tid, tin, tout, cost in con.execute(
            'SELECT tenant_id, SUM(tokens_in), SUM(tokens_out), SUM(cost_usd) FROM usage_daily GROUP BY tenant_id'):
        usage[tid] = {'tokens_in': tin, 'tokens_out': tout, 'cost_usd': round(cost or 0, 4)}
    for t in tenants:
        t.update(usage.get(t['id'], {'tokens_in': 0, 'tokens_out': 0, 'cost_usd': 0}))
    events = [dict(zip(['ts', 'actor', 'action', 'result'], r)) for r in
              con.execute('SELECT ts, actor, action, result FROM events ORDER BY id DESC LIMIT 10')]

    data = {
        'generated_at': datetime.datetime.now(MSK).strftime('%Y-%m-%d %H:%M:%S'),
        'phase': 'A3 — форма агентов',
        'server': ssh_probe(),
        'tenants': tenants,
        'events': events,
        'server_cost_eur_month': 23.73,
        'per_instance_mb': 1729,
        'roadmap': [
            ['A1', 'реестр и статусы', 'готово'],
            ['A2', 'создание, старт, стоп', 'следующая'],
            ['A3', 'ключи, лимиты в деньгах, каналы', 'готово'],
            ['A4', 'автостоп по бюджету, алерты', 'следующая'],
            ['A5', 'аудит, бэкап, алерты', 'план'],
        ],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    try:
        OUT.parent.chmod(0o700)
    except OSError:
        pass
    tmp = OUT.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, OUT)
    print(OUT, len(tenants), 'tenants')

if __name__ == '__main__':
    import sys, time as _t
    if '--loop' in sys.argv:
        while True:
            try:
                main()
            except Exception as _e:  # noqa: BLE001 — цикл не должен падать
                print('ошибка снимка:', _e, flush=True)
            _t.sleep(120)
    else:
        main()

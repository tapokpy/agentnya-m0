"""Выпуски навыков детей Олимпа: пакет, состояния, установка, откат, анонсы, обращения.

Модуль намеренно не зависит от sidecar.py: всё состояние — в отдельной базе
releases.db, все внешние действия — через объект-исполнитель (Executor).
Так ядро проверяется тестами с заглушкой, а живой деплой подключается отдельно.

Главные инварианты (из ТЗ 1.0):
* утверждённый пакет неизменяем — смена любого файла даёт другой release_id;
* установка разрешается явной командой владельца, а не фразой в чате;
* «установлено», «сценарий проверен» и «объявление доставлено» — разные факты;
* неизвестный исход отправки не повторяется слепо;
* ошибка одного ребёнка не прячется за общим зелёным статусом.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from io import BytesIO
from pathlib import Path

# ---------------------------------------------------------------- константы

MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_FILES = 200
WAIT_LIMIT_S = 30 * 60          # сколько установка ждёт безопасной точки
LOCK_TTL_S = 15 * 60            # протухание блокировки операций ребёнка

SKILL_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
CHILD_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,30}$')

# каталоги и файлы, которые не имеют права попасть в выпуск
FORBIDDEN_PARTS = {'memory', 'sessions', '.ssh', 'secrets', 'pending', 'logs', 'cache'}
FORBIDDEN_NAMES = {'.env', 'config.yaml', 'auth.json', 'cookies.json', 'id_rsa',
                   'id_ed25519', 'known_hosts', 'queue.db'}

SECRET_PATTERNS = (
    ('приватный ключ', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
    ('ключ OpenAI/DeepSeek', re.compile(r'\bsk-[A-Za-z0-9]{20,}')),
    ('токен GitHub', re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}')),
    ('ключ AWS', re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('токен Slack', re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}')),
    ('токен Telegram-бота', re.compile(r'\b\d{8,10}:[A-Za-z0-9_-]{35}\b')),
    ('токен панели', re.compile(r'\bSIDECAR_TOKEN\s*=\s*\S+')),
    ('пароль в присваивании', re.compile(r'(?i)\b(?:password|passwd|secret|api_key|token)\s*[:=]\s*["\']?[A-Za-z0-9_\-+/=]{12,}')),
)

RELEASE_STATES = ('draft', 'checked', 'ready', 'blocked', 'archived')
INSTALL_STATES = ('pending', 'waiting_busy', 'precheck', 'installing', 'verifying',
                  'installed', 'error', 'needs_connection', 'conflict', 'rolled_back',
                  'cancelled')
BEHAVIOR_STATES = ('not_checked', 'running', 'passed', 'failed', 'manual')
ANNOUNCE_STATES = ('not_required', 'pending', 'sending', 'confirmed', 'error', 'unknown')
ISSUE_STATES = ('new', 'triage', 'fixed_waiting', 'closed')

STEP_ORDER = ('pending', 'waiting_busy', 'precheck', 'installing', 'verifying')


class ReleaseError(Exception):
    """Ошибка с кодом: код отдаётся в JSON, текст — владельцу по-русски."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def canonical_json(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- сборка пакета

def collect_skill_files(skill_dir: Path, roots=()) -> dict[str, bytes]:
    """Только явные файлы навыка; symlink, обход путей и память — отказ."""
    skill_dir = Path(skill_dir).resolve()
    if not skill_dir.is_dir():
        raise ReleaseError('no_skill_dir', f'каталог навыка не найден: {skill_dir.name}')
    if roots:
        ok = False
        for r in roots:
            try:
                skill_dir.relative_to(Path(r).resolve())
                ok = True
                break
            except ValueError:
                continue
        if not ok:
            raise ReleaseError('path_outside', 'навык вне разрешённой области — сборка запрещена')
    files: dict[str, bytes] = {}
    total = 0
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        base = Path(dirpath)
        for d in list(dirnames):
            p = base / d
            if p.is_symlink():
                raise ReleaseError('symlink', f'symlink в пакете запрещён: {p.name}')
            if d in FORBIDDEN_PARTS or d.startswith('__pycache__') or d.startswith('.'):
                dirnames.remove(d)
        for name in filenames:
            p = base / name
            rel = p.relative_to(skill_dir).as_posix()
            if p.is_symlink():
                raise ReleaseError('symlink', f'symlink в пакете запрещён: {rel}')
            if name in FORBIDDEN_NAMES or name.startswith('.'):
                raise ReleaseError('forbidden_file', f'файл не выпускается: {rel}')
            if any(part in FORBIDDEN_PARTS for part in rel.split('/')[:-1]):
                raise ReleaseError('forbidden_file', f'каталог не выпускается: {rel}')
            size = p.stat().st_size
            if size > MAX_FILE_BYTES:
                raise ReleaseError('too_big', f'файл больше {MAX_FILE_BYTES // 1024} КБ: {rel}')
            total += size
            if total > MAX_TOTAL_BYTES:
                raise ReleaseError('too_big', 'пакет больше 5 МБ')
            if len(files) >= MAX_FILES:
                raise ReleaseError('too_many', f'файлов больше {MAX_FILES}')
            files[rel] = p.read_bytes()
    if 'SKILL.md' not in files:
        raise ReleaseError('no_manifest', 'в навыке нет SKILL.md — это не навык')
    return files


def scan_secrets(files: dict[str, bytes]) -> list[dict]:
    """Грубая проверка на секреты. Не гарантия: состав и diff всё равно видит владелец."""
    found = []
    for path in sorted(files):
        try:
            text = files[path].decode('utf-8', 'ignore')
        except Exception:  # noqa: BLE001
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for kind, rx in SECRET_PATTERNS:
                if rx.search(line):
                    found.append({'path': path, 'line': lineno, 'kind': kind})
                    break
    return found


def build_manifest(*, skill_id: str, version: str, title: str, summary: str = '',
                   changelog: str = '', files: dict[str, bytes], created_by: str = 'владелец',
                   compatibility: dict | None = None, required_connections=(),
                   permissions=(), checks=(), announcement: dict | None = None,
                   rollback: dict | None = None, experimental: bool = True) -> dict:
    if not SKILL_RE.match(skill_id or ''):
        raise ReleaseError('bad_skill_id', 'id навыка: a-z, 0-9, дефис, до 64 знаков')
    if not re.match(r'^\d+\.\d+\.\d+$', version or ''):
        raise ReleaseError('bad_version', 'версия в формате 1.0.0')
    manifest = {
        'skill_id': skill_id,
        'version': version,
        'title': title or skill_id,
        'summary': summary,
        'changelog': changelog,
        'created_at': now_utc(),
        'created_by': created_by,
        'files': [{'path': p, 'sha256': sha256_hex(files[p]), 'size': len(files[p])}
                  for p in sorted(files)],
        'compatibility': compatibility or {'engine': '>=1.0'},
        'required_connections': list(required_connections),
        'permissions': list(permissions),
        'checks': list(checks),
        'announcement': announcement or {'type': 'minor', 'text': '', 'mode': 'off'},
        'rollback': rollback or {},
        'experimental': bool(experimental),
    }
    manifest['release_id'] = release_id_of(manifest)
    return manifest


_ID_FIELDS = ('skill_id', 'version', 'title', 'summary', 'changelog', 'created_by', 'files',
              'compatibility', 'required_connections', 'permissions', 'checks', 'announcement',
              'experimental')


def release_id_of(manifest: dict) -> str:
    # Отпечаток — только содержимое пакета. created_at и ссылка на предыдущий выпуск
    # производные: одинаковая сборка даёт тот же release_id, повтор не плодит версии.
    body = {k: manifest.get(k) for k in _ID_FIELDS}
    return 'rel-' + sha256_hex(canonical_json(body))[:20]


# ---------------------------------------------------------------- хранилище

SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS releases(
        release_id TEXT PRIMARY KEY, skill_id TEXT NOT NULL, version TEXT NOT NULL,
        title TEXT, summary TEXT, changelog TEXT, created_at TEXT, created_by TEXT,
        manifest_sha TEXT, state TEXT DEFAULT 'draft', experimental INTEGER DEFAULT 1,
        prev_release_id TEXT, checks_json TEXT, notes TEXT)''',
    '''CREATE TABLE IF NOT EXISTS release_files(
        release_id TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER,
        PRIMARY KEY(release_id, path))''',
    '''CREATE TABLE IF NOT EXISTS child_skills(
        child_id TEXT NOT NULL, skill_id TEXT NOT NULL, version TEXT, sha TEXT,
        release_id TEXT, installed_at TEXT, PRIMARY KEY(child_id, skill_id))''',
    '''CREATE TABLE IF NOT EXISTS runs(
        run_id TEXT PRIMARY KEY, release_id TEXT, kind TEXT, actor TEXT,
        started_at TEXT, finished_at TEXT, state TEXT DEFAULT 'running', note TEXT)''',
    '''CREATE TABLE IF NOT EXISTS recipients(
        run_id TEXT NOT NULL, child_id TEXT NOT NULL, state TEXT DEFAULT 'pending',
        step TEXT, attempt INTEGER DEFAULT 0, prev_version TEXT, new_version TEXT,
        error TEXT, updated_at TEXT, behavior TEXT DEFAULT 'not_checked',
        checks_json TEXT, PRIMARY KEY(run_id, child_id))''',
    '''CREATE TABLE IF NOT EXISTS announcements(
        release_id TEXT NOT NULL, child_id TEXT NOT NULL, kind TEXT NOT NULL,
        state TEXT DEFAULT 'pending', message_id TEXT, attempt INTEGER DEFAULT 0,
        updated_at TEXT, error TEXT, PRIMARY KEY(release_id, child_id, kind))''',
    '''CREATE TABLE IF NOT EXISTS journal(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, run_id TEXT, release_id TEXT,
        child_id TEXT, step TEXT, outcome TEXT, reason TEXT, detail TEXT)''',
    '''CREATE TABLE IF NOT EXISTS issues(
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, child_id TEXT, category TEXT,
        body TEXT, status TEXT DEFAULT 'new', release_id TEXT, version TEXT,
        updated_at TEXT, context TEXT)''',
    '''CREATE TABLE IF NOT EXISTS child_locks(
        child_id TEXT PRIMARY KEY, run_id TEXT, acquired_at TEXT)''',
)


class Store:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _init(self):
        with self.con() as con:
            for ddl in SCHEMA:
                con.execute(ddl)

    def con(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA busy_timeout=5000')
        return con

    # --- выпуски
    def save_release(self, manifest: dict, files: dict[str, bytes], state: str,
                     notes: str = '') -> dict:
        rid = manifest['release_id']
        with self.con() as con:
            if con.execute('SELECT 1 FROM releases WHERE release_id=?', (rid,)).fetchone():
                return self.release(rid)
            con.execute('INSERT INTO releases(release_id, skill_id, version, title, summary, '
                        'changelog, created_at, created_by, manifest_sha, state, experimental, '
                        'prev_release_id, checks_json, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (rid, manifest['skill_id'], manifest['version'], manifest['title'],
                         manifest['summary'], manifest['changelog'], manifest['created_at'],
                         manifest['created_by'], sha256_hex(canonical_json(manifest)), state,
                         int(manifest['experimental']), manifest['rollback'].get('from_release'),
                         json.dumps(manifest['checks'], ensure_ascii=False), notes))
            for f in manifest['files']:
                con.execute('INSERT INTO release_files(release_id, path, sha256, size) '
                            'VALUES (?,?,?,?)', (rid, f['path'], f['sha256'], f['size']))
        self.write_package(manifest, files)
        return self.release(rid)

    def package_dir(self, rid: str) -> Path:
        return self.db_path.parent / 'releases' / rid

    def write_package(self, manifest: dict, files: dict[str, bytes]) -> Path:
        d = self.package_dir(manifest['release_id'])
        if d.is_dir():
            return d
        tmp = d.with_name(d.name + '.tmp-' + uuid.uuid4().hex[:6])
        for rel, data in files.items():
            dst = tmp / 'files' / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        (tmp / 'files').mkdir(exist_ok=True)
        (tmp / 'manifest.json').write_bytes(
            json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True).encode())
        os.replace(tmp, d)
        return d

    def read_package(self, rid: str) -> tuple[dict, dict[str, bytes]]:
        d = self.package_dir(rid)
        man_path = d / 'manifest.json'
        if not man_path.is_file():
            raise ReleaseError('no_package', 'пакет выпуска потерян на диске', 409)
        manifest = json.loads(man_path.read_text())
        files = {}
        for f in manifest['files']:
            p = d / 'files' / f['path']
            if not p.is_file():
                raise ReleaseError('no_package', f'в пакете нет файла {f["path"]}', 409)
            files[f['path']] = p.read_bytes()
        return manifest, files

    def verify_package(self, rid: str) -> dict:
        """Хеши перед установкой: изменённый после утверждения пакет отклоняется."""
        manifest, files = self.read_package(rid)
        if release_id_of(manifest) != manifest['release_id']:
            raise ReleaseError('tampered', 'манифест изменён после утверждения выпуска', 409)
        bad = [f['path'] for f in manifest['files']
               if sha256_hex(files.get(f['path'], b'')) != f['sha256']]
        if bad:
            raise ReleaseError('tampered', 'файлы изменены после утверждения: ' + ', '.join(bad[:3]), 409)
        return manifest

    def release(self, rid: str) -> dict:
        with self.con() as con:
            row = con.execute('SELECT * FROM releases WHERE release_id=?', (rid,)).fetchone()
            if not row:
                raise ReleaseError('no_release', 'выпуска нет', 404)
            d = dict(row)
            d['checks'] = json.loads(d.pop('checks_json') or '[]')
            d['experimental'] = bool(d['experimental'])
            d['files'] = [dict(r) for r in con.execute(
                'SELECT path, sha256, size FROM release_files WHERE release_id=? ORDER BY path',
                (rid,))]
            try:
                d['manifest'] = json.loads((self.package_dir(rid) / 'manifest.json').read_text())
            except OSError:
                d['manifest'] = None
        return d

    def releases(self) -> list[dict]:
        with self.con() as con:
            return [dict(r) for r in con.execute(
                'SELECT release_id, skill_id, version, title, summary, state, experimental, '
                'created_at, prev_release_id FROM releases ORDER BY created_at DESC')]

    def set_release_state(self, rid: str, state: str, notes: str = '') -> None:
        with self.con() as con:
            con.execute('UPDATE releases SET state=?, notes=? WHERE release_id=?',
                        (state, notes, rid))

    def last_release(self, skill_id: str) -> dict | None:
        with self.con() as con:
            row = con.execute('SELECT * FROM releases WHERE skill_id=? ORDER BY created_at DESC '
                              'LIMIT 1', (skill_id,)).fetchone()
        return dict(row) if row else None

    # --- журнал
    def journal(self, step: str, outcome: str, *, run_id=None, release_id=None,
                child_id=None, reason='', detail='') -> None:
        with self.con() as con:
            con.execute('INSERT INTO journal(ts, run_id, release_id, child_id, step, outcome, '
                        'reason, detail) VALUES (?,?,?,?,?,?,?,?)',
                        (now_utc(), run_id, release_id, child_id, step, outcome, reason, detail))

    def journal_list(self, limit: int = 100, release_id: str | None = None) -> list[dict]:
        q = 'SELECT * FROM journal'
        args: tuple = ()
        if release_id:
            q += ' WHERE release_id=?'
            args = (release_id,)
        q += ' ORDER BY id DESC LIMIT ?'
        with self.con() as con:
            return [dict(r) for r in con.execute(q, args + (limit,))]

    # --- блокировки
    def lock(self, child_id: str, run_id: str) -> bool:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=LOCK_TTL_S)).isoformat(timespec='seconds')
        with self.con() as con:
            row = con.execute('SELECT run_id, acquired_at FROM child_locks WHERE child_id=?',
                              (child_id,)).fetchone()
            if row and row['run_id'] != run_id and (row['acquired_at'] or '') > cutoff:
                return False
            con.execute('INSERT INTO child_locks(child_id, run_id, acquired_at) VALUES (?,?,?) '
                        'ON CONFLICT(child_id) DO UPDATE SET run_id=excluded.run_id, '
                        'acquired_at=excluded.acquired_at', (child_id, run_id, now_utc()))
            return True

    def unlock(self, child_id: str, run_id: str) -> None:
        with self.con() as con:
            con.execute('DELETE FROM child_locks WHERE child_id=? AND run_id=?', (child_id, run_id))

    def locked_by(self, child_id: str) -> str | None:
        with self.con() as con:
            row = con.execute('SELECT run_id FROM child_locks WHERE child_id=?',
                              (child_id,)).fetchone()
        return row[0] if row else None


# ---------------------------------------------------------------- исполнитель

class Executor:
    """Интерфейс внешних действий. Все живые команды — только отсюда."""

    def probe(self, child: dict) -> dict:
        raise NotImplementedError

    def apply(self, child: dict, manifest: dict, files: dict[str, bytes], prev: dict | None) -> dict:
        raise NotImplementedError

    def verify(self, child: dict, manifest: dict, files: dict[str, bytes]) -> dict:
        raise NotImplementedError

    def rollback(self, child: dict, manifest: dict, files: dict[str, bytes]) -> dict:
        raise NotImplementedError

    def announce(self, child: dict, text: str, kind: str) -> dict:
        return {'outcome': 'unknown', 'message_id': None, 'error': 'отправка не настроена'}


class LocalExecutor(Executor):
    """Локальный каталог вместо сервера: для тестов, демо и приёмки без живых детей.

    Раскладка: <root>/<slug>/skills/<skill_id>/..., служебное — <root>/<slug>/_state.json.
    """

    def __init__(self, root: Path, autocreate: bool = False):
        self.root = Path(root)
        # демо-режим панели: каталог ребёнка создаётся сам, иначе «недоступен» навсегда
        self.autocreate = autocreate

    def _dir(self, child: dict) -> Path:
        slug = child.get('slug') or child.get('child_id') or ''
        if not CHILD_RE.match(slug):
            raise ReleaseError('bad_child', 'недопустимый slug ребёнка')
        return self.root / slug

    def _state(self, child: dict) -> dict:
        p = self._dir(child) / '_state.json'
        if p.is_file():
            return json.loads(p.read_text())
        return {'busy': False, 'engine': 'hermes-agent:local', 'connections': ['telegram'],
                'free_mb': 5000}

    def probe(self, child: dict) -> dict:
        d = self._dir(child)
        if self.autocreate and not d.is_dir():
            d.mkdir(parents=True, exist_ok=True)
        st = self._state(child)
        out = {'available': d.is_dir(), 'busy': bool(st.get('busy')),
               'engine': st.get('engine') or 'hermes-agent:local',
               'free_mb': int(st.get('free_mb') or 0),
               'connections': list(st.get('connections') or []),
               'skills': st.get('installed') or {},
               'reason': '' if d.is_dir() else 'агент не найден на сервере'}
        return out

    def apply(self, child, manifest, files, prev):
        root = self._dir(child) / 'skills' / manifest['skill_id']
        stage = root.with_name(root.name + '.new-' + uuid.uuid4().hex[:6])
        if stage.exists():
            shutil.rmtree(stage)
        for rel, data in files.items():
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        if root.exists():
            shutil.rmtree(root)
        root.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage, root)
        st = self._state(child)
        st.setdefault('installed', {})[manifest['skill_id']] = {
            'version': manifest['version'], 'release_id': manifest['release_id'],
            'sha': manifest['release_id']}
        p = self._dir(child) / '_state.json'
        p.write_text(json.dumps(st, ensure_ascii=False))
        return {'ok': True, 'removed_extra': []}

    def verify(self, child, manifest, files):
        root = self._dir(child) / 'skills' / manifest['skill_id']
        missing, bad = [], []
        for rel, data in files.items():
            p = root / rel
            if not p.is_file():
                missing.append(rel)
            elif sha256_hex(p.read_bytes()) != sha256_hex(data):
                bad.append(rel)
        extra = []
        if root.is_dir():
            known = set(files)
            for p in root.rglob('*'):
                if p.is_file():
                    rel = p.relative_to(root).as_posix()
                    if rel not in known:
                        extra.append(rel)
        return {'ok': not missing and not bad, 'missing': missing, 'bad': bad, 'extra': extra}

    def rollback(self, child, manifest, files):
        return self.apply(child, manifest, files, None)

    def announce(self, child, text, kind):
        d = self._dir(child)
        inbox = d / 'announcements.jsonl'
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open('a') as f:
            f.write(json.dumps({'ts': now_utc(), 'kind': kind, 'text': text}, ensure_ascii=False) + '\n')
        return {'outcome': 'confirmed', 'message_id': 'local-' + uuid.uuid4().hex[:8]}


class SshExecutor(Executor):
    """Живой сервер Олимпа: docker на удалённой машине через ssh.

    Команды собраны из фиксированных шаблонов, значения проверены регулярками:
    произвольную shell-строку из панели выполнить нельзя.
    """

    def __init__(self, ssh_target: str, key: str = '', root: str = '/srv/agentnya',
                 timeout: int = 30):
        self.ssh_target = ssh_target
        self.key = key
        self.root = root
        self.timeout = timeout

    def _run(self, script: str, stdin: bytes | None = None) -> tuple[int, bytes, str]:
        import subprocess
        args = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=no',
                '-o', f'ConnectTimeout={self.timeout}']
        if self.key:
            args += ['-i', self.key]
        try:
            p = subprocess.run(args + [self.ssh_target, script], input=stdin,
                               capture_output=True, timeout=self.timeout + 20)
            return p.returncode, p.stdout, p.stderr.decode('utf-8', 'ignore')[:300]
        except Exception as e:  # noqa: BLE001
            return 255, b'', str(e)[:300]

    def _cname(self, child: dict) -> str:
        slug = child.get('slug') or ''
        if not CHILD_RE.match(slug):
            raise ReleaseError('bad_child', 'недопустимый slug ребёнка')
        return 'agentnya-' + slug

    def probe(self, child):
        c = self._cname(child)
        code, out, err = self._run(
            f'docker inspect -f "{{{{.State.Running}}}} {{{{.Config.Image}}}}" {c}; '
            f'df -Pm /srv | tail -1')
        text = out.decode('utf-8', 'ignore').strip().splitlines()
        if code != 0 or not text:
            return {'available': False, 'busy': False, 'engine': '', 'free_mb': 0,
                    'connections': [], 'skills': {}, 'reason': err or 'агент не отвечает'}
        running, image = (text[0].split(' ', 1) + [''])[:2]
        free_mb = 0
        if len(text) > 1:
            parts = text[1].split()
            if len(parts) >= 4 and parts[3].isdigit():
                free_mb = int(parts[3])
        code2, out2, _ = self._run(
            f'docker exec {c} sh -c "ls /opt/data/skills 2>/dev/null; '
            f'cat /opt/data/skills/.installed.json 2>/dev/null"')
        skills = []
        installed = {}
        if code2 == 0:
            raw = out2.decode('utf-8', 'ignore')
            head, _, tail = raw.partition('\n{')
            skills = [s for s in head.split() if s]
            if tail:
                try:
                    installed = json.loads('{' + tail)
                except ValueError:
                    installed = {}
        return {'available': running == 'true', 'busy': False, 'engine': image,
                'free_mb': free_mb, 'connections': [], 'skills': installed, 'dirs': skills,
                'reason': '' if running == 'true' else 'контейнер остановлен'}

    def _extract(self, child, manifest, files):
        c = self._cname(child)
        if not SKILL_RE.match(manifest['skill_id']):
            raise ReleaseError('bad_skill_id', 'недопустимый id навыка')
        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tf:
            for rel, data in files.items():
                rel = rel.replace('\\', '/')
                if rel.startswith('/') or '..' in rel.split('/'):
                    raise ReleaseError('bad_path', f'недопустимый путь в пакете: {rel}')
                info = tarfile.TarInfo(rel)
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, BytesIO(data))
        stage = f'/opt/data/skills/.new-{manifest["skill_id"]}'
        dst = f'/opt/data/skills/{manifest["skill_id"]}'
        script = (f'docker exec -i {c} sh -c "rm -rf {stage} && mkdir -p {stage} && tar xzf - -C {stage}" && '
                  f'docker exec -i {c} sh -c "rm -rf {dst} && mv {stage} {dst}"')
        code, out, err = self._run(script, stdin=buf.getvalue())
        if code != 0:
            raise ReleaseError('apply_failed', 'распаковка не удалась: ' + (err or 'код ' + str(code)), 409)

    def apply(self, child, manifest, files, prev):
        self._extract(child, manifest, files)
        return {'ok': True}

    def verify(self, child, manifest, files):
        c = self._cname(child)
        base = f'/opt/data/skills/{manifest["skill_id"]}'
        code, out, err = self._run(f'docker exec {c} sh -c "cd {base} && find . -type f | sort | '
                                   f'xargs sha256sum"')
        if code != 0:
            return {'ok': False, 'missing': ['каталог навыка'], 'bad': [], 'extra': []}
        got = {}
        for line in out.decode('utf-8', 'ignore').splitlines():
            h, _, path = line.partition('  ')
            got[path.lstrip('./')] = h
        bad = [f['path'] for f in manifest['files'] if got.get(f['path']) != f['sha256']]
        extra = [p for p in got if p not in {f['path'] for f in manifest['files']}]
        return {'ok': not bad and not extra, 'missing': [], 'bad': bad, 'extra': extra}

    def rollback(self, child, manifest, files):
        self._extract(child, manifest, files)
        return {'ok': True}


# ---------------------------------------------------------------- сервис

class ReleaseService:
    def __init__(self, store: Store, executor: Executor, *, allowed_roots=(),
                 announce_auto: bool = True):
        self.store = store
        self.ex = executor
        self.allowed_roots = tuple(allowed_roots)
        self.announce_auto = announce_auto
        self._thread: threading.Thread | None = None

    # ---------- подготовка
    def build(self, *, skill_dir, skill_id: str, version: str, title: str, summary: str = '',
              changelog: str = '', created_by: str = 'владелец',
              required_connections=(), permissions=(), checks=(), announcement=None,
              compatibility=None) -> dict:
        files = collect_skill_files(Path(skill_dir), self.allowed_roots)
        secrets = scan_secrets(files)
        prev = self.store.last_release(skill_id)
        meta_ann = announcement or {'type': 'minor', 'text': '', 'mode': 'off'}
        manifest = build_manifest(
            skill_id=skill_id, version=version, title=title, summary=summary, changelog=changelog,
            files=files, created_by=created_by, compatibility=compatibility,
            required_connections=required_connections, permissions=permissions, checks=checks,
            announcement=meta_ann,
            rollback={'from_release': prev['release_id']} if prev else {},
            experimental=True)
        state = 'blocked' if secrets else 'draft'
        notes = ('найдены секреты: ' + ', '.join(f'{s["path"]}:{s["line"]} ({s["kind"]})'
                                                  for s in secrets[:5])) if secrets else ''
        rel = self.store.save_release(manifest, files, state, notes)
        self.store.journal('сборка', 'отказ' if secrets else 'ок', release_id=manifest['release_id'],
                           reason=notes)
        out = dict(rel, secrets=secrets, changelog_preview=manifest['changelog'][:400])
        return out

    def approve(self, release_id: str, actor: str = 'владелец') -> dict:
        rel = self.store.release(release_id)
        if rel['state'] == 'blocked':
            raise ReleaseError('blocked', 'выпуск заблокирован: ' + (rel.get('notes') or 'секреты в пакете'), 409)
        if rel['state'] == 'draft':
            self.store.set_release_state(release_id, 'checked')
            self.store.journal('проверка владельцем', 'ок', release_id=release_id, reason=actor)
            rel = self.store.release(release_id)
        return rel

    def set_ready(self, release_id: str, actor: str = 'владелец') -> dict:
        rel = self.approve(release_id, actor)
        if rel['state'] != 'ready':
            self.store.set_release_state(release_id, 'ready')
        return self.store.release(release_id)

    # ---------- запуски
    def _new_run(self, release_id: str, children: list[dict], kind: str, actor: str) -> str:
        if not children:
            raise ReleaseError('no_children', 'не выбран ни один ребёнок')
        run_id = 'run-' + uuid.uuid4().hex[:12]
        with self.store.con() as con:
            con.execute('INSERT INTO runs(run_id, release_id, kind, actor, started_at, state) '
                        'VALUES (?,?,?,?,?,?)', (run_id, release_id, kind, actor, now_utc(), 'running'))
            for ch in children:
                cid = str(ch.get('id') or ch.get('slug'))
                installed = con.execute('SELECT release_id FROM child_skills WHERE child_id=? '
                                        'AND skill_id=(SELECT skill_id FROM releases WHERE release_id=?)',
                                        (cid, release_id)).fetchone()
                if kind == 'install' and installed and installed[0] == release_id:
                    con.execute('INSERT INTO recipients(run_id, child_id, state, step, updated_at, '
                                'new_version) SELECT ?,?,?,?,?,version FROM releases WHERE release_id=?',
                                (run_id, cid, 'installed', 'уже установлено', now_utc(), release_id))
                    continue
                con.execute('INSERT INTO recipients(run_id, child_id, state, step, updated_at) '
                            'VALUES (?,?,?,?,?)', (run_id, cid, 'pending', 'в очереди', now_utc()))
        self.store.journal('запуск ' + kind, 'принят', run_id=run_id, release_id=release_id,
                           detail=', '.join(str(c.get('id') or c.get('slug')) for c in children))
        return run_id

    def install(self, release_id: str, children: list[dict], actor: str = 'владелец') -> dict:
        rel = self.store.release(release_id)
        if rel['state'] not in ('checked', 'ready'):
            raise ReleaseError('not_ready', 'выпуск не проверен владельцем', 409)
        self.store.verify_package(release_id)  # изменённый пакет не устанавливаем
        run_id = self._new_run(release_id, children, 'install', actor)
        self._queue_announcements(release_id, [str(c.get('id') or c.get('slug')) for c in children],
                                  rel['manifest'].get('announcement') or {})
        return self.run(run_id)

    def rollback(self, release_id: str, children: list[dict], actor: str = 'владелец') -> dict:
        rel = self.store.release(release_id)
        prev_id = rel.get('prev_release_id')
        if not prev_id:
            raise ReleaseError('no_prev', 'у выпуска нет предыдущей версии для отката', 409)
        self.store.verify_package(prev_id)
        run_id = self._new_run(prev_id, children, 'rollback', actor)
        with self.store.con() as con:
            con.execute("UPDATE runs SET note=? WHERE run_id=?", ('откат с ' + release_id, run_id))
        return self.run(run_id)

    def stop(self, run_id: str, actor: str = 'владелец') -> dict:
        now = now_utc()
        with self.store.con() as con:
            row = con.execute('SELECT state FROM runs WHERE run_id=?', (run_id,)).fetchone()
            if not row:
                raise ReleaseError('no_run', 'запуска нет', 404)
            con.execute("UPDATE runs SET state='stopped', note=? WHERE run_id=?",
                        ('остановил ' + actor, run_id))
            con.execute("UPDATE recipients SET state='cancelled', step='отменено владельцем', "
                        "updated_at=? WHERE run_id=? AND state IN ('pending','waiting_busy')",
                        (now, run_id))
        self.store.journal('остановка', 'ок', run_id=run_id, reason=actor)
        return self.run(run_id)

    def retry_failed(self, run_id: str, actor: str = 'владелец') -> dict:
        with self.store.con() as con:
            n = con.execute("UPDATE recipients SET state='pending', step='повтор', error=NULL, "
                            "attempt=attempt+1, updated_at=? WHERE run_id=? AND state IN "
                            "('error','needs_connection','conflict','cancelled')",
                            (now_utc(), run_id)).rowcount
            con.execute("UPDATE runs SET state='running', finished_at=NULL, note=? WHERE run_id=?",
                        ('повтор неудачных: ' + str(n), run_id))
        self.store.journal('повтор', 'ок', run_id=run_id, detail=f'{n} получателей')
        return self.run(run_id)

    def run(self, run_id: str) -> dict:
        with self.store.con() as con:
            r = con.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()
            if not r:
                raise ReleaseError('no_run', 'запуска нет', 404)
            recs = [dict(x) for x in con.execute(
                'SELECT * FROM recipients WHERE run_id=? ORDER BY child_id', (run_id,))]
        out = dict(r)
        out['recipients'] = recs
        counts: dict[str, int] = {}
        for x in recs:
            counts[x['state']] = counts.get(x['state'], 0) + 1
        out['counts'] = counts
        return out

    # ---------- анонсы
    def _queue_announcements(self, release_id: str, child_ids: list[str], ann: dict) -> None:
        text = (ann.get('text') or '').strip()
        if not text:
            return
        # политика ТЗ: новая возможность — включено по умолчанию (mode=on),
        # улучшение/исправление — по выбору владельца (mode=off): решаем заранее
        auto = (ann.get('mode') or 'on') == 'on'
        state = 'pending' if auto else 'not_required'
        with self.store.con() as con:
            for cid in child_ids:
                con.execute('INSERT OR IGNORE INTO announcements(release_id, child_id, kind, '
                            'state, updated_at) VALUES (?,?,?,?,?)',
                            (release_id, cid, 'announce', state, now_utc()))

    def announcements(self, release_id: str | None = None) -> list[dict]:
        q = 'SELECT * FROM announcements'
        args: tuple = ()
        if release_id:
            q += ' WHERE release_id=?'
            args = (release_id,)
        q += ' ORDER BY updated_at DESC'
        with self.store.con() as con:
            return [dict(r) for r in con.execute(q, args)]

    def send_announcements(self, child_lookup, only_id: int | None = None,
                           release_id: str | None = None) -> list[dict]:
        """child_lookup(cid) -> dict ребёнка. Исход unknown не повторяется сам.

        Автоматически уходят только pending. Явная отправка по выпуску (release_id)
        добирает и not_required: владелец решил объявить то, что по умолчанию молчит.
        """
        done = []
        with self.store.con() as con:
            q = "SELECT * FROM announcements WHERE state='pending'"
            args: tuple = ()
            if release_id:
                q = ("SELECT * FROM announcements WHERE state IN ('pending','not_required') "
                     "AND release_id=?" + (' AND rowid=?' if only_id else ''))
                args = (release_id,) + ((only_id,) if only_id else ())
            elif only_id:
                q += ' AND rowid=?'
                args = (only_id,)
            rows = [dict(r) for r in con.execute(q + ' ORDER BY updated_at', args)]
        for a in rows:
            child = child_lookup(a['child_id'])
            if not child:
                continue
            rel = self.store.release(a['release_id'])
            text = (rel['manifest'].get('announcement') or {}).get('text') or ''
            with self.store.con() as con:
                con.execute("UPDATE announcements SET state='sending', updated_at=?, attempt=attempt+1 "
                            "WHERE release_id=? AND child_id=? AND kind=?",
                            (now_utc(), a['release_id'], a['child_id'], a['kind']))
            try:
                res = self.ex.announce(child, text, a['kind'])
            except Exception as e:  # noqa: BLE001
                res = {'outcome': 'unknown', 'error': str(e)[:200]}
            st = 'confirmed' if res.get('outcome') == 'confirmed' else (
                'error' if res.get('outcome') == 'error' else 'unknown')
            with self.store.con() as con:
                con.execute('UPDATE announcements SET state=?, message_id=?, error=?, updated_at=? '
                            'WHERE release_id=? AND child_id=? AND kind=?',
                            (st, res.get('message_id'), res.get('error'), now_utc(),
                             a['release_id'], a['child_id'], a['kind']))
            self.store.journal('анонс', st, release_id=a['release_id'], child_id=a['child_id'],
                               reason=str(res.get('error') or ''))
            done.append({'child_id': a['child_id'], 'state': st,
                         'message_id': res.get('message_id')})
        return done

    def retry_announcement(self, release_id: str, child_id: str, kind: str = 'announce') -> dict:
        """Явный повтор доставки. Только по нажатию владельца: слепых повторов нет."""
        with self.store.con() as con:
            row = con.execute('SELECT state, attempt FROM announcements WHERE release_id=? AND '
                              'child_id=? AND kind=?', (release_id, child_id, kind)).fetchone()
            if not row:
                raise ReleaseError('no_announcement', 'объявления для этого ребёнка нет', 404)
            con.execute("UPDATE announcements SET state='pending', error=?, updated_at=? "
                        "WHERE release_id=? AND child_id=? AND kind=?",
                        ('повтор вручную, попытка ' + str(row['attempt'] + 1), now_utc(),
                         release_id, child_id, kind))
        self.store.journal('анонс', 'повтор вручную', release_id=release_id, child_id=child_id)
        return {'release_id': release_id, 'child_id': child_id, 'state': 'pending'}

    # ---------- машина состояний
    def tick(self, run_id: str, child_lookup, wait_limit_s: int = WAIT_LIMIT_S) -> dict:
        run = self.run(run_id)
        if run['state'] not in ('running',):
            return run
        rel = self.store.release(run['release_id'])
        manifest, files = self.store.read_package(rel['release_id'])
        # целостность пакета — до первой установки
        for f in manifest['files']:
            if sha256_hex(files[f['path']]) != f['sha256']:
                self._fail_run(run_id, 'пакет изменён после утверждения — установка остановлена')
                return self.run(run_id)
        progressed = False
        for rec in run['recipients']:
            if rec['state'] in ('installed', 'rolled_back'):
                continue
            child = child_lookup(rec['child_id'])
            if not child:
                self._set_rec(run_id, rec['child_id'], 'error', 'ребёнок не найден в панели',
                              error='нет такого ребёнка')
                progressed = True
                continue
            if run['kind'] == 'rollback':
                self._step_rollback(run_id, rel, manifest, files, rec, child)
            else:
                self._step_install(run_id, rel, manifest, files, rec, child, wait_limit_s)
            progressed = True
            break  # по одному получателю за такт: виден честный ход, легко проверить
        run = self.run(run_id)
        live = [r for r in run['recipients'] if r['state'] not in
                ('installed', 'error', 'needs_connection', 'conflict', 'rolled_back', 'cancelled')]
        if not live:
            states = {r['state'] for r in run['recipients']}
            final = 'done' if states <= {'installed', 'rolled_back'} else (
                'partial' if states & {'installed', 'rolled_back'} else 'failed')
            with self.store.con() as con:
                con.execute('UPDATE runs SET state=?, finished_at=? WHERE run_id=?',
                            (final, now_utc(), run_id))
            self.store.journal('итог', final, run_id=run_id, release_id=run['release_id'],
                               detail=json.dumps(run['counts'], ensure_ascii=False))
            return self.run(run_id)
        return run if progressed else self.run(run_id)

    def _step_install(self, run_id, rel, manifest, files, rec, child, wait_limit_s):
        cid = rec['child_id']
        st = rec['state']
        if st == 'pending':
            probe = self._probe(child)
            if not probe['available']:
                return self._set_rec(run_id, cid, 'needs_connection', 'нужно подключение',
                                     error=probe.get('reason') or 'агент недоступен')
            if probe['busy']:
                return self._set_rec(run_id, cid, 'waiting_busy', 'ждёт свободной минуты')
            return self._set_rec(run_id, cid, 'precheck', 'предварительная проверка')
        if st == 'waiting_busy':
            wait = _age_s(rec['updated_at'])
            if wait > wait_limit_s:
                return self._set_rec(run_id, cid, 'error', 'ожидание затянулось',
                                     error=f'задача не освободилась за {wait_limit_s // 60} мин')
            probe = self._probe(child)
            if not probe['available']:
                return self._set_rec(run_id, cid, 'needs_connection', 'нужно подключение',
                                     error=probe.get('reason') or 'агент недоступен')
            if probe['busy']:
                with self.store.con() as con:
                    con.execute('UPDATE recipients SET updated_at=? WHERE run_id=? AND child_id=?',
                                (now_utc(), run_id, cid))
                return
            return self._set_rec(run_id, cid, 'precheck', 'предварительная проверка')
        if st == 'precheck':
            probe = self._probe(child)
            if probe['free_mb'] < 100:
                return self._set_rec(run_id, cid, 'error', 'нет места', error='меньше 100 МБ на диске')
            need = set(manifest.get('required_connections') or [])
            miss = sorted(need - set(probe.get('connections') or []))
            if miss:
                return self._set_rec(run_id, cid, 'needs_connection', 'требует подключения',
                                     error='нет подключений: ' + ', '.join(miss))
            cur = (probe.get('skills') or {}).get(manifest['skill_id'])
            with self.store.con() as con:
                known = con.execute('SELECT release_id FROM child_skills WHERE child_id=? AND '
                                    'skill_id=?', (cid, manifest['skill_id'])).fetchone()
            if cur and (not known or known[0] != cur.get('release_id')):
                # на ребёнке версия, которой нет в журнале: чужая правка, не перезаписываем
                return self._set_rec(run_id, cid, 'conflict', 'конфликт локальной правки',
                                     error='навык изменён на стороне ребёнка — нужен выбор владельца')
            if not self.store.lock(cid, run_id):
                return self._set_rec(run_id, cid, 'error', 'занят другой операцией',
                                     error='у ребёнка идёт другая операция')
            prev = None
            if cur:
                prev = {'version': cur.get('version'), 'release_id': cur.get('release_id')}
            with self.store.con() as con:
                con.execute('UPDATE recipients SET state=?, step=?, updated_at=?, prev_version=? '
                            'WHERE run_id=? AND child_id=?',
                            ('installing', 'устанавливается', now_utc(),
                             (prev or {}).get('version'), run_id, cid))
            try:
                self.ex.apply(child, manifest, files, prev)
            except Exception as e:  # noqa: BLE001
                self.store.unlock(cid, run_id)
                return self._set_rec(run_id, cid, 'error', 'установка не удалась',
                                     error=str(e)[:300])
            return
        if st == 'installing':
            res = self.ex.verify(child, manifest, files)
            if not res.get('ok'):
                detail = ('лишние файлы: ' + ', '.join((res.get('extra') or [])[:3])) if res.get('extra') \
                    else ('не совпали: ' + ', '.join((res.get('bad') or res.get('missing') or [])[:3]))
                return self._set_rec(run_id, cid, 'error', 'проверка файлов не прошла',
                                     error=detail, behavior='failed')
            ok = self._behavior_check(run_id, rel, child, manifest)
            with self.store.con() as con:
                con.execute('INSERT INTO child_skills(child_id, skill_id, version, sha, release_id, '
                            'installed_at) VALUES (?,?,?,?,?,?) ON CONFLICT(child_id, skill_id) '
                            'DO UPDATE SET version=excluded.version, sha=excluded.sha, '
                            'release_id=excluded.release_id, installed_at=excluded.installed_at',
                            (cid, manifest['skill_id'], manifest['version'],
                             manifest['release_id'], manifest['release_id'], now_utc()))
            self.store.unlock(cid, run_id)
            self._set_rec(run_id, cid, 'installed', 'установлен', behavior='passed' if ok else 'manual',
                          new_version=manifest['version'])
            self.store.journal('установка', 'установлен', run_id=run_id,
                               release_id=manifest['release_id'], child_id=cid,
                               detail=manifest['version'])
            return
        return

    def _step_rollback(self, run_id, rel, manifest, files, rec, child):
        cid = rec['child_id']
        st = rec['state']
        if st == 'pending':
            probe = self._probe(child)
            if not probe['available']:
                return self._set_rec(run_id, cid, 'needs_connection', 'нужно подключение',
                                     error=probe.get('reason') or 'агент недоступен')
            if probe['busy']:
                return self._set_rec(run_id, cid, 'waiting_busy', 'ждёт свободной минуты')
            if not self.store.lock(cid, run_id):
                return self._set_rec(run_id, cid, 'error', 'занят другой операцией')
            with self.store.con() as con:
                row = con.execute('SELECT version FROM child_skills WHERE child_id=? AND skill_id=?',
                                  (cid, manifest['skill_id'])).fetchone()
                con.execute("UPDATE recipients SET state='installing', step=?, updated_at=?, "
                            "prev_version=? WHERE run_id=? AND child_id=?",
                            ('откатывается', now_utc(), row[0] if row else None, run_id, cid))
            try:
                self.ex.rollback(child, manifest, files)
            except Exception as e:  # noqa: BLE001
                self.store.unlock(cid, run_id)
                return self._set_rec(run_id, cid, 'error', 'откат не удался', error=str(e)[:300])
            return
        if st in ('installing', 'waiting_busy'):
            if st == 'waiting_busy':
                probe = self._probe(child)
                if probe['busy']:
                    return
                return self._set_rec(run_id, cid, 'pending', 'продолжает откат')
            res = self.ex.verify(child, manifest, files)
            self.store.unlock(cid, run_id)
            if not res.get('ok'):
                return self._set_rec(run_id, cid, 'error', 'откат не подтверждён',
                                     error='файлы не совпали с предыдущей версией')
            with self.store.con() as con:
                con.execute('INSERT INTO child_skills(child_id, skill_id, version, sha, release_id, '
                            'installed_at) VALUES (?,?,?,?,?,?) ON CONFLICT(child_id, skill_id) '
                            'DO UPDATE SET version=excluded.version, sha=excluded.sha, '
                            'release_id=excluded.release_id, installed_at=excluded.installed_at',
                            (cid, manifest['skill_id'], manifest['version'],
                             manifest['release_id'], manifest['release_id'], now_utc()))
            self._set_rec(run_id, cid, 'rolled_back', 'откатан',
                          new_version=manifest['version'])
            self.store.journal('откат', 'ок', run_id=run_id, child_id=cid,
                               release_id=manifest['release_id'])

    def _probe(self, child: dict) -> dict:
        try:
            p = self.ex.probe(child) or {}
        except Exception as e:  # noqa: BLE001
            return {'available': False, 'busy': True, 'free_mb': 0, 'connections': [],
                    'skills': {}, 'reason': str(e)[:200]}
        p.setdefault('free_mb', 0)
        p.setdefault('skills', {})
        p.setdefault('connections', [])
        return p

    def _behavior_check(self, run_id, rel, child, manifest) -> bool:
        """Безопасный пример: проверки пакета описывают ожидаемый результат.

        Живой прогон поведения делает отдельный исполнитель; здесь фиксируем,
        что техническая проверка пройдена, а поведенческая — по наличию проверок.
        """
        checks = manifest.get('checks') or []
        if not checks:
            return False
        self.store.journal('проверка сценария', 'ожидает', run_id=run_id,
                           release_id=manifest['release_id'], child_id=child.get('id') or child.get('slug'),
                           detail=json.dumps(checks, ensure_ascii=False)[:500])
        return bool(getattr(self.ex, 'supports_behavior_check', False))

    def _set_rec(self, run_id, cid, state, step, error=None, behavior=None, new_version=None):
        with self.store.con() as con:
            con.execute('UPDATE recipients SET state=?, step=?, error=?, updated_at=?, '
                        'behavior=COALESCE(?, behavior), '
                        'new_version=COALESCE(?, new_version) WHERE run_id=? AND child_id=?',
                        (state, step, error, now_utc(), behavior, new_version, run_id, cid))
        self.store.journal('шаг', state, run_id=run_id, child_id=cid, reason=error or '')

    def _fail_run(self, run_id: str, reason: str):
        with self.store.con() as con:
            con.execute("UPDATE runs SET state='failed', finished_at=?, note=? WHERE run_id=?",
                        (now_utc(), reason, run_id))
            con.execute("UPDATE recipients SET state='error', step='остановлено', error=?, "
                        "updated_at=? WHERE run_id=? AND state NOT IN "
                        "('installed','rolled_back')", (reason, now_utc(), run_id))
        self.store.journal('остановка', 'отказ', run_id=run_id, reason=reason)

    # ---------- обращения
    def open_issue(self, *, child_id: str, body: str, category: str = 'проблема',
                   release_id: str | None = None, version: str = '', context: str = '') -> dict:
        with self.store.con() as con:
            cur = con.execute('INSERT INTO issues(created_at, child_id, category, body, status, '
                              'release_id, version, updated_at, context) VALUES (?,?,?,?,?,?,?,?,?)',
                              (now_utc(), child_id, category, body[:2000], 'new', release_id,
                               version, now_utc(), context[:2000]))
            iid = int(cur.lastrowid or 0)
        self.store.journal('обращение', 'новое', release_id=release_id, child_id=child_id,
                           detail=f'#{iid} {category}')
        return self.issue(iid)

    def issue(self, iid: int) -> dict:
        with self.store.con() as con:
            row = con.execute('SELECT * FROM issues WHERE id=?', (iid,)).fetchone()
        if not row:
            raise ReleaseError('no_issue', 'обращения нет', 404)
        return dict(row)

    def issues(self, status: str | None = None) -> list[dict]:
        q, args = 'SELECT * FROM issues', ()
        if status:
            q += ' WHERE status=?'
            args = (status,)
        with self.store.con() as con:
            return [dict(r) for r in con.execute(q + ' ORDER BY id DESC', args)]

    def set_issue(self, iid: int, status: str, release_id: str | None = None,
                  ask_verify: bool = False) -> dict:
        if status not in ISSUE_STATES:
            raise ReleaseError('bad_status', 'неизвестное состояние обращения')
        with self.store.con() as con:
            con.execute('UPDATE issues SET status=?, release_id=COALESCE(?, release_id), '
                        'updated_at=? WHERE id=?', (status, release_id, now_utc(), iid))
        self.store.journal('обращение', status, release_id=release_id, detail=f'#{iid}')
        if ask_verify and release_id:
            recs = [r['child_id'] for r in self.run_recipients_for(release_id)]
            ann = {'text': 'Исправили: проверьте, пожалуйста, снова.'}
            self._queue_announcements(release_id, recs or [self.issue(iid)['child_id']], ann)
        return self.issue(iid)

    def run_recipients_for(self, release_id: str) -> list[dict]:
        with self.store.con() as con:
            return [dict(r) for r in con.execute(
                'SELECT DISTINCT r.child_id FROM recipients r JOIN runs u USING(run_id) '
                'WHERE u.release_id=?', (release_id,))]

    # ---------- карточка ребёнка
    def child_summary(self, child_ids: list[str]) -> dict:
        out: dict[str, dict] = {}
        with self.store.con() as con:
            for cid in child_ids:
                skills = [dict(r) for r in con.execute(
                    'SELECT skill_id, version, release_id, installed_at FROM child_skills '
                    'WHERE child_id=?', (cid,))]
                last = con.execute("SELECT u.release_id, u.kind, u.state, r.state, r.step, "
                                   "r.updated_at FROM recipients r JOIN runs u USING(run_id) "
                                   "WHERE r.child_id=? ORDER BY r.updated_at DESC LIMIT 1",
                                   (cid,)).fetchone()
                issues = con.execute("SELECT count(*) FROM issues WHERE child_id=? AND status!='closed'",
                                     (cid,)).fetchone()[0]
                ann = con.execute('SELECT state FROM announcements WHERE child_id=? '
                                  'ORDER BY updated_at DESC LIMIT 1', (cid,)).fetchone()
                lock = con.execute('SELECT run_id FROM child_locks WHERE child_id=?',
                                   (cid,)).fetchone()
                out[cid] = {
                    'skills': skills,
                    'last_op': dict(last) if last else None,
                    'issues_open': issues,
                    'last_announcement': ann[0] if ann else None,
                    'operation': lock[0] if lock else None,
                }
        return out


def _age_s(ts: str) -> float:
    try:
        t = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return 0.0
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds()

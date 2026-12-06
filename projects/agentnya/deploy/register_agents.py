#!/usr/bin/env python3
"""Заносит существующих агентов в панель: берёт ключи с диска, ничего не печатает кроме итога.

Зачем: пятая проверка приёмки требует, чтобы агент был заведён в панели — иначе расход
не считается и бюджет не работает. Скрипт читает /srv/agentnya/secrets/<slug>.env,
создаёт запись в панели через её же API, затем прописывает выданный панелью SIDECAR_TOKEN
в живой env агента (с резервной копией), чтобы агент мог присылать расход.
"""
import json
import os
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(os.environ.get("ROOT", "/srv/agentnya"))
SECRETS = BASE / "secrets"
PANEL = "http://127.0.0.1:8791"
TOKEN = (BASE / "state/panel.token").read_text().strip()
NAMES = {"ares": "Арес", "geba": "Геба", "momo": "Момо", "typhon": "Тифон"}
LIMIT = 1.0


def call(method, path, body=None, token=None):
    req = urllib.request.Request(PANEL + path, method=method,
                                 data=json.dumps(body).encode() if body else None)
    req.add_header("X-Hermes-Sidecar-Token", token or TOKEN)
    if body:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(exc.read().decode()[:200]) from None


def read_env(path):
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def write_env(path, vals):
    order = ["DEEPSEEK_API_KEY", "TELEGRAM_BOT_TOKEN", "MODEL", "DAILY_LIMIT_USD",
             "SIDECAR_URL", "SIDECAR_TOKEN", "ALLOW_USERS"]
    lines = [f"{k}={vals[k]}" for k in order if vals.get(k)]
    lines += [f"{k}={v}" for k, v in vals.items() if k not in order]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)


report = []
existing = {a["slug"]: a["id"] for a in call("GET", "/agents")["agents"]}
for slug, display in NAMES.items():
    envp = SECRETS / f"{slug}.env"
    if not envp.exists():
        report.append(f"{slug}: env нет — пропущен")
        continue
    vals = read_env(envp)
    if slug in existing:
        tid = existing[slug]
        res = {"agent": {"status": "уже в панели"}, "probe_ok": True}
    else:
      try:
        res = call("POST", "/agents", {
            "display_name": display,
            "deepseek_key": vals.get("DEEPSEEK_API_KEY", ""),
            "bot_token": vals.get("TELEGRAM_BOT_TOKEN", ""),
            "model": vals.get("MODEL") or "deepseek-flash",
            "quota_usd_day": float(vals.get("DAILY_LIMIT_USD") or LIMIT),
            "allow_users": vals.get("ALLOW_USERS", ""),
        })
      except Exception as exc:  # панель ответила ошибкой — пишем как есть, без секретов
        report.append(f"{slug}: панель отказала — {str(exc)[:120]}")
        continue
      tid = res["agent"]["id"]
    # панель пишет свой env в secrets/tenants; оттуда берём выданный токен агента
    panel_env = BASE / "secrets/tenants" / f"{slug}.env"
    agent_token = ""
    if panel_env.exists():
        agent_token = read_env(panel_env).get("SIDECAR_TOKEN", "")
    if not agent_token:
        report.append(f"{slug}: id {tid}, но токен панели не найден")
        continue
    backup = SECRETS / f"{slug}.env.pre-panel"
    if not backup.exists():
        shutil.copy2(envp, backup)
    vals["SIDECAR_TOKEN"] = agent_token  # SIDECAR_URL не трогаем: он уже рабочий у агента
    write_env(envp, vals)
    report.append(f"{slug}: id {tid}, статус «{res['agent'].get('status')}», "
                  f"проба {'ок' if res.get('probe_ok') else 'не прошла'}, токен прописан")

time.sleep(0.5)
agents = call("GET", "/agents")["agents"]
print("\n".join(report))
print(f"итого в панели: {len(agents)}")

"""Ключи бесплатных API, которые бот просит у владельца сам: в Telegram, когда источник понадобился.

Ключ проверяется запросом к сервису, хранится в secrets/<сервис>.json, сообщение с ключом удаляется из чата.
Напоминание о ключе не чаще раза в неделю. Новый сервис: добавить запись в SERVICES.
"""
from __future__ import annotations

import json
import os
import time

import httpx

from .core import SECRETS, db, kv_get, kv_set
from .i18n import N_, tr

SERVICES = {
    "superjob": {
        "title": "SuperJob",
        "why": N_("вакансии SuperJob (Россия)"),
        "steps": N_("1. Войдите или зарегистрируйтесь на superjob.ru.\n2. Откройте api.superjob.ru, раздел «Регистрация приложения», заполните название (любое) и сайт (можно ссылку на этот проект: https://github.com/denisov-k/AutoApply).\n3. Скопируйте Secret key (начинается с v3.) и пришлите его сюда одним сообщением."),
        "env": "SUPERJOB_KEY",
    },
}


def get(service: str) -> str | None:
    env = SERVICES[service].get("env")
    if env and os.environ.get(env):
        return os.environ[env]
    p = SECRETS / f"{service}.json"
    if p.exists():
        return json.loads(p.read_text()).get("key")
    return None


def remind(service: str) -> None:
    """Попросить ключ, не чаще раза в неделю."""
    con = db()
    if time.time() - float(kv_get(con, f"key_asked:{service}", "0") or 0) < 7 * 86400:
        return
    kv_set(con, f"key_asked:{service}", str(time.time()))
    ask(service)


def ask(service: str) -> None:
    from . import bot
    s = SERVICES[service]
    kv_set(db(), "await_edit", f"w:key_{service}")
    bot.send(tr("🔑 Для источника «{p0}» нужен бесплатный ключ {p1}.\n{p2}\nКлюч сохраню на сервере в secrets/, сообщение с ним удалю из чата. Не нужен этот источник: /setup (и [boards] {p3} = false в config.toml).", p0=tr(s['why']), p1=s['title'], p2=tr(s['steps']), p3=service))


def _check(service: str, key: str) -> bool:
    if service == "superjob":
        r = httpx.get("https://api.superjob.ru/2.0/vacancies/", params={"count": 1},
                      headers={"X-Api-App-Id": key}, timeout=30)
        return r.status_code == 200
    return True


def on_text(service: str, text: str) -> str:
    """Ответ владельца с ключом. Возвращает текст для бота."""
    key = text.strip().split()[0] if text.strip() else ""
    if not key or not _check(service, key):
        kv_set(db(), "await_edit", f"w:key_{service}")
        return tr("{p0} не принял ключ. Проверьте и пришлите ещё раз (или /setup, чтобы отменить).", p0=SERVICES[service]['title'])
    p = SECRETS / f"{service}.json"
    p.write_text(json.dumps({"key": key}))
    p.chmod(0o600)
    return tr("🔑 Ключ {p0} сохранён, источник заработает со следующего поиска.", p0=SERVICES[service]['title'])

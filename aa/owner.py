"""Вопросы владельцу из форм на сайтах: через бот, с запоминанием ответов в profile/answers.md.

Сервер заполняет форму, встречает вопрос без ответа в facts.md / answers.md (или капчу) и вызывает
`python scripts/ask_owner.py`. Бот присылает вопрос, владелец отвечает текстом (реплаем или сразу).
Ответ на вопрос (не на капчу) дописывается в answers.md и дальше используется без вопросов.
Ответ, пришедший позже ожидания (реплаем на вопрос), тоже сохраняется: форма дозаполнится в следующий раз.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date

from .core import ROOT, db, kv_get, kv_set
from .i18n import tr

ANSWERS = ROOT / "profile" / "answers.md"
SKIP_RE = re.compile(r"^\s*(пропусти\w*|skip|не отвеча\w*|не знаю)\s*\.?\s*$", re.I)
HEADER = ("# Ответы на вопросы из форм\n\nClaude берёт ответ отсюда, если вопрос в форме тот же по смыслу. В квадратных скобках область:\n[везде], страна ([США], [Германия]) или тип вакансии. Ответ действует только в своей области.\nФайл можно править руками.\n\n")


def remember(question: str, answer: str, scope: str = tr("везде")) -> None:
    if not ANSWERS.exists():
        ANSWERS.write_text(HEADER, encoding="utf-8")
    q = " ".join(question.split())
    a = " ".join(answer.split())
    with ANSWERS.open("a", encoding="utf-8") as f:
        f.write(f"- [{scope or tr("везде")}] {q} → {a} ({date.today().isoformat()})\n")


def ask(question: str, form: str = "", photo: bytes | None = None, save: bool = True,
        scope: str = tr("везде"), timeout: int = 540) -> str | None:
    """Спросить владельца и ждать ответ до timeout секунд. None: ответа нет (вопрос остаётся открытым,
    поздний ответ реплаем всё равно запишется). "SKIP": владелец сказал пропустить форму."""
    from . import bot
    head = tr("❓ <b>Вопрос из формы</b>{p0}\n\n", p0=': ' + bot._e(form) if form else '')
    tail = (tr("\n\n<i>Ответьте текстом. Запомню и больше не спрошу. «пропусти»: пропустить эту форму.</i>") if save
            else tr("\n\n<i>Ответьте текстом в течение нескольких минут. «пропусти»: пропустить форму.</i>"))
    body = head + bot._e(question) + tail
    mid = bot.send_photo(photo, body, html_caption=True) if photo else bot.send(body)
    if not mid:
        return None
    con = db()
    kv_set(con, f"owner_q:{mid}", json.dumps({"q": question, "scope": scope, "save": save, "form": form,
                                              "at": time.time()}, ensure_ascii=False))
    kv_set(con, "owner_wait", str(mid))
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            time.sleep(3)
            ans = kv_get(db(), f"owner_a:{mid}", "")
            if ans:
                kv_set(db(), f"owner_a:{mid}", "")
                return ans
    finally:
        if kv_get(db(), "owner_wait", "") == str(mid):
            kv_set(db(), "owner_wait", "")
    if not save:   # капча через несколько минут уже бесполезна
        kv_set(db(), f"owner_q:{mid}", "")
    return None


def take_reply(con, reply_to: int | None, text: str) -> str | None:
    """Сообщение владельца в бот. Если это ответ на вопрос из формы, сохраняем и возвращаем подтверждение,
    иначе None (сообщение обрабатывается как обычно)."""
    mid = str(reply_to) if reply_to and kv_get(con, f"owner_q:{reply_to}", "") else kv_get(con, "owner_wait", "")
    raw = kv_get(con, f"owner_q:{mid}", "") if mid else ""
    if not raw:
        return None
    q = json.loads(raw)
    kv_set(con, f"owner_q:{mid}", "")
    if kv_get(con, "owner_wait", "") == mid:
        kv_set(con, "owner_wait", "")
    if SKIP_RE.match(text):
        kv_set(con, f"owner_a:{mid}", "SKIP")
        return tr("Ок, эту форму пропускаю.")
    kv_set(con, f"owner_a:{mid}", text)
    if q.get("save"):
        remember(q["q"], text, q.get("scope") or tr("везде"))
        return tr("✅ Записал в answers.md, дальше отвечу сам.")
    return tr("Принял.")

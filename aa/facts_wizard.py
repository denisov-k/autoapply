"""Факты о себе (profile/facts.md) через бота: из резюме файлом или текстом.

/facts или кнопка в /setup: пользователь присылает резюме (PDF или текстовый файл) или пишет о себе сообщением.
Claude читает его и составляет facts.md по образцу profile/facts.example.md: только то, что есть в резюме, без
выдумок. Если важного не хватает (результаты с цифрами, что нельзя разглашать), бот задаёт до трёх вопросов.
Итог: «Сохранить», «Поправить», «Отмена». PDF-резюме можно сохранить для отправки работодателям, если резюме на
этом языке у бота ещё нет. Загруженный файл удаляется после разбора (кроме сохранённого резюме).
"""
from __future__ import annotations

import html
import logging
import os
import re
import shutil
import threading

import httpx

from .core import PROFILE, WORK_DIR, db, kv_get, kv_set
from .i18n import tr

log = logging.getLogger("aa.facts")
UPLOAD = WORK_DIR / "cv_upload"
MAX_BYTES = 15 * 1024 * 1024
COMPOSE = """Составь файл facts.md для бота поиска работы: это единственный источник фактов о кандидате для писем
работодателям. Источник: резюме кандидата в файле {path} (прочитай его) {extra}.

Пиши по-русски, по образцу ниже: те же разделы, списками, коротко и конкретно, с цифрами там, где они есть в
резюме. Только то, что есть в источнике, ничего не выдумывай и не приукрашивай. Раздел без данных оставь с одной
строкой «- не указано». Телефон, почту и адрес не переписывай: контакты бот берёт из настроек.
В «Чего НЕТ» ничего не придумывай: оставь «- не указано», если кандидат сам не написал.

Ответь только JSON:
{{"facts": "<текст файла markdown>", "lang": "<язык резюме: ru, en, de...>",
  "questions": ["<до 3 коротких вопросов о самом важном, чего не хватает для сильных писем: результаты с цифрами,
                 что нельзя разглашать (NDA, текущий работодатель), право на работу; пусто, если всё есть>"]}}

===== Образец =====
{example}
{fix}"""


def _send(text: str, buttons=None):
    from . import bot
    return bot.send(text, buttons)


def facts_is_example() -> bool:
    p, ex = PROFILE / "facts.md", PROFILE / "facts.example.md"
    return not p.exists() or (ex.exists() and p.read_text(encoding="utf-8") == ex.read_text(encoding="utf-8"))


def start() -> None:
    kv_set(db(), "await_edit", "w:fx_cv")
    _send(tr("👤 <b>О себе</b>. Пришлите резюме файлом (PDF или текст) или напишите о себе одним сообщением: где и кем работали, чем занимались, результаты с цифрами, навыки, языки, образование.\nИз этого бот составит факты для писем работодателям. Ничего не придумывает: только то, что вы прислали.\n\nОтменить: /setup"))


def on_document(m: dict) -> None:
    """Файл с резюме: скачать из Telegram и разобрать в фоне."""
    from . import bot
    doc = m.get("document") or {}
    name = re.sub(r"[^\w.\- ]", "_", doc.get("file_name") or "resume")[:80]
    if (doc.get("file_size") or 0) > MAX_BYTES:
        kv_set(db(), "await_edit", "w:fx_cv")
        _send(tr("Файл больше 15 МБ. Пришлите поменьше или текстом."))
        return
    if not name.lower().endswith((".pdf", ".txt", ".md")):
        kv_set(db(), "await_edit", "w:fx_cv")
        _send(tr("Пока понимаю PDF и текстовые файлы (.txt, .md). Сохраните резюме в PDF или пришлите текстом."))
        return
    info = bot._api("getFile", file_id=doc["file_id"])
    UPLOAD.mkdir(parents=True, exist_ok=True)
    dst = UPLOAD / name
    r = httpx.get(f"https://api.telegram.org/file/bot{os.environ['TG_BOT_TOKEN']}/{info['file_path']}", timeout=120)
    r.raise_for_status()
    dst.write_bytes(r.content)
    kv_set(db(), "setup_facts_src", str(dst))
    threading.Thread(target=_compose, args=(dst, ""), daemon=True).start()


def on_text(step: str, text: str) -> None:
    con = db()
    if step == "fx_cv":
        UPLOAD.mkdir(parents=True, exist_ok=True)
        dst = UPLOAD / "about.txt"
        dst.write_text(text, encoding="utf-8")
        kv_set(con, "setup_facts_src", str(dst))
        threading.Thread(target=_compose, args=(dst, ""), daemon=True).start()
    elif step == "fx_fix":
        src = kv_get(con, "setup_facts_src", "")
        if not src or not os.path.exists(src):
            _send(tr("Исходник уже удалён, начните заново: /facts"))
            return
        threading.Thread(target=_compose, args=(src, text), daemon=True).start()


def _compose(src, fix: str) -> None:
    from . import brain
    _send(tr("⏳ Читаю и составляю факты, это до двух минут."))
    con = db()
    example = (PROFILE / "facts.example.md").read_text(encoding="utf-8")
    prev = kv_get(con, "setup_facts_draft", "") or ""
    extra = (tr("\n===== Предыдущий вариант =====\n{p0}\n\n===== Ответ или поправка кандидата =====\n{p1}\nУчти это (ответы на вопросы — тоже факты), остальное оставь как было.", p0=prev, p1=fix) if fix else "")
    try:
        data = brain._extract_json(brain._claude(
            COMPOSE.format(path=src, extra="", example=example, fix=extra), "facts", timeout=600, tools="Read"))
        text = (data or {}).get("facts", "").strip()
        if not text:
            raise ValueError("пустой ответ")
    except Exception as e:  # noqa: BLE001
        _send(tr("❌ Не получилось составить факты ({p0}). Попробуйте ещё раз: /facts", p0=type(e).__name__))
        return
    kv_set(con, "setup_facts_draft", text)
    kv_set(con, "setup_facts_lang", (data.get("lang") or "")[:2].lower())
    qs = [q for q in data.get("questions") or [] if isinstance(q, str) and q.strip()][:3]
    tail = (tr("\n\n<b>Чтобы письма были сильнее</b> (необязательно), ответьте через «Поправить»:\n")
            + "\n".join(f"• {html.escape(q)}" for q in qs)) if qs else ""
    _send(tr("👤 <b>Факты для писем</b> (profile/facts.md):\n\n<pre>") + html.escape(text[:3300]) + "</pre>" + tail,
          [[(tr("✅ Сохранить"), "w:fx_save:"), (tr("✏️ Поправить"), "w:fx_fix:"), (tr("Отмена"), "w:fx_cancel:")]])


def on_button(action: str) -> str:
    con = db()
    if action == "fx_fix":
        kv_set(con, "await_edit", "w:fx_fix")
        _send(tr("✏️ Напишите поправку или ответы на вопросы одним сообщением."))
        return ""
    if action == "fx_cancel":
        kv_set(con, "setup_facts_draft", "")
        _cleanup(con)
        return tr("отменено, факты не изменились")
    if action == "fx_save":
        draft = kv_get(con, "setup_facts_draft", "")
        if not draft:
            return tr("черновик уже не действует: /facts")
        p = PROFILE / "facts.md"
        if p.exists():
            p.with_suffix(".md.bak").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        p.write_text(draft.rstrip() + "\n", encoding="utf-8")
        kv_set(con, "setup_facts_draft", "")
        from . import profiles
        profiles.save_active(con)
        note = _offer_resume(con)
        _send(tr("✅ Факты сохранены: письма работодателям бот пишет только по ним.") + note)
        return tr("сохранено")
    if action == "fx_resume":
        src, lang = kv_get(con, "setup_facts_src", ""), kv_get(con, "setup_facts_lang", "") or "ru"
        if src and os.path.exists(src) and src.lower().endswith(".pdf"):
            dst = PROFILE / ("resume.pdf" if lang == "ru" else f"resume_{lang}.pdf")
            shutil.copy2(src, dst)
            _cleanup(con)
            _send(tr("📎 Резюме сохранено как profile/{p0}: его бот прикладывает к письмам на этом языке.", p0=dst.name))
            return tr("сохранено")
        return tr("файл уже удалён")
    return ""


def _offer_resume(con) -> str:
    """PDF есть, а резюме на этом языке у бота нет: предложить сохранить. Иначе файл удаляется."""
    from .tg_dm import resume_files
    src, lang = kv_get(con, "setup_facts_src", ""), kv_get(con, "setup_facts_lang", "") or "ru"
    if src.lower().endswith(".pdf") and os.path.exists(src) and lang not in resume_files():
        _send(tr("У бота нет резюме на этом языке ({p0}). Прикладывать этот PDF к письмам и формам?", p0=lang),
              [[(tr("📎 Да, сохранить"), "w:fx_resume:"), (tr("Нет"), "w:fx_cancel:")]])
        return ""
    _cleanup(con)
    return ""


def _cleanup(con) -> None:
    src = kv_get(con, "setup_facts_src", "")
    if src and os.path.exists(src) and str(UPLOAD) in src:
        os.remove(src)
    kv_set(con, "setup_facts_src", "")


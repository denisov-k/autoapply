"""Автоотклики в Telegram: личное сообщение рекрутеру с аккаунта владельца (Telethon).

Безопасность аккаунта: только контакт из самого поста, одному человеку не чаще раза в 14 дней,
темп dm_per_hour / dm_per_day, только в рабочие часы, при PeerFlood/FloodWait — пауза на сутки.
"""
from __future__ import annotations

import json

import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .core import ROOT, SECRETS, db, kv_get, kv_set, now_iso, set_status
from .i18n import tr

log = logging.getLogger("aa.tg_dm")
MSK = timezone(timedelta(hours=3))
SESSION = SECRETS / "tg_user"
RESUME_PDF = ROOT / "profile" / "resume.pdf"   # PDF-резюме на русском
RESUME_PDF_EN = ROOT / "profile" / "resume_en.pdf"   # на английском; другие языки: profile/resume_<код>.pdf (resume_nl.pdf)


def lang_code(lang: str | None) -> str:
    """Код языка письма: ru, en, nl, de... Пусто = ru (как было до мультиязычности)."""
    return ((lang or "ru").strip().lower()[:2]) or "ru"


def resume_files() -> dict[str, Path]:
    """Все резюме по языкам: {'ru': resume.pdf, 'en': resume_en.pdf, 'nl': resume_nl.pdf, ...}."""
    out = {}
    if RESUME_PDF.exists():
        out["ru"] = RESUME_PDF
    for p in sorted((ROOT / "profile").glob("resume_*.pdf")):
        out[p.stem.split("_", 1)[1].lower()[:2]] = p
    return out


def resume_for(lang: str):
    """Файл резюме под язык письма и имя, под которым его отправить. (None, None), если файла нет.
    Нет резюме на этом языке: английское, иначе русское."""
    code, files = lang_code(lang), resume_files()
    if code in files:
        pick = code
    elif code != "ru" and "en" in files:
        pick = "en"
    else:
        pick = "ru" if "ru" in files else next(iter(files), None)
    if not pick:
        return None, None
    # имя файла, которое видит работодатель: RESUME_NAME_<КОД> в .env (RESUME_NAME_RU, RESUME_NAME_NL),
    # иначе по SMTP_NAME_RU для русского и SMTP_NAME_EN для остальных
    named = os.environ.get(f"RESUME_NAME_{pick.upper()}")
    if named:
        return files[pick], named
    if pick == "ru":
        return files[pick], f"{os.environ.get('SMTP_NAME_RU') or 'Резюме'}.pdf"
    return files[pick], f"{os.environ.get('SMTP_NAME_EN') or 'Resume'} CV.pdf"
# @username не внутри email (перед @ нет буквы/точки), либо ссылка t.me/username
USER_RE = re.compile(r"(?:(?<![\w.])@|t\.me/)([A-Za-z][A-Za-z0-9_]{4,31})\b")
CHANNEL_LIKE = re.compile(r"(jobs?|vacanc\w*|vakans\w*|_it|it_|feed|career|channel|chat|news|hr_?bot|rabota|work|remote\w*|proglib\w*|relocat\w*)$", re.I)


def _known_channels() -> set[str]:
    from .core import ROOT
    p = ROOT / "channels.txt"
    if not p.exists():
        return set()
    return {l.split("#", 1)[0].strip().lstrip("@").lower() for l in p.read_text(encoding="utf-8").splitlines() if l.split("#", 1)[0].strip()}


def configured() -> bool:
    return bool(os.environ.get("TG_API_ID") and os.environ.get("TG_API_HASH"))


def client():
    from telethon.sync import TelegramClient
    return TelegramClient(str(SESSION), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])


def recruiter_username(contact: str, channel: str) -> str | None:
    """Первый @username из поста, который похож на человека (не канал, не бот)."""
    known = _known_channels() | {(channel or "").lower()}
    for m in USER_RE.finditer(contact or ""):
        u = m.group(1)
        low = u.lower()
        if (low in known or low.endswith("bot") or low in ("joinchat", "share", "addlist", "s")
                or CHANNEL_LIKE.search(low)):
            continue
        if not _is_person(u):
            continue
        return u
    return None


def _is_person(username: str) -> bool:
    """Личный аккаунт или канал/группа? Смотрим публичную страницу t.me/<username>, ответ запоминаем в kv."""
    from .core import db, kv_get, kv_set
    con = db()
    key = f"tg_kind:{username.lower()}"
    kind = kv_get(con, key, "")
    if not kind:
        try:
            import httpx
            page = httpx.get(f"https://t.me/{username}", timeout=15, follow_redirects=True,
                             headers={"User-Agent": "Mozilla/5.0"}).text
        except Exception:  # noqa: BLE001
            return True  # сеть недоступна: не запоминаем, считаем человеком
        extra = re.search(r'tgme_page_extra">([^<]*)<', page)
        counts = (extra.group(1) if extra else "").lower()
        if re.search(r"subscriber|member|подписчик|участник", counts) or "tgme_page_context_link" in page:
            kind = "channel"
        elif "tgme_page_title" not in page:
            kind = "missing"
        else:
            kind = "user"
        kv_set(con, key, kind)
    return kind == "user"


def queue_dm(con, row) -> str:
    """Кнопка «Написать» в меню: ставит вакансию в очередь на сообщение рекрутёру.
    Само сообщение отправляет send_pending (каждые 15 минут, в dm_hours, с лимитами)."""
    if not configured() or not SESSION.with_suffix(".session").exists():
        return tr("❌ бот не вошёл в Telegram-аккаунт")
    extra = json.loads(row["extra"] or "{}")
    brain = json.loads(row["brain"] or "{}")
    user = recruiter_username(f"{row['contact'] or ''} {brain.get('contact') or ''}", extra.get("channel", ""))
    if not user:
        return tr("❌ в посте нет личного контакта рекрутёра")
    last = kv_get(con, f"dm_user:{user.lower()}", "")
    more = bool(last and time.time() - float(last) < 14 * 86400)
    if more and int(kv_get(con, f"dm_more:{user.lower()}", "0") or 0) >= MAX_FOLLOWUPS:
        return tr("❌ @{p0} уже писали по {p1} вакансиям, дальше лучше вручную", p0=user, p1=MAX_FOLLOWUPS + 1)
    extra["dm_user"] = user
    extra["dm_followup"] = more
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), row["id"]))
    set_status(con, row["id"], "tg_auto", f"в очереди на {'дополнение' if more else 'сообщение'} @{user}")
    con.commit()
    return tr("✈️ в очереди: короткое дополнение в чат с @{p0}, ему уже писали", p0=user) if more else tr("✈️ в очереди: @{p0}", p0=user)


# Вторая вакансия у того же рекрутёра: короткое дополнение в тот же чат, без резюме и без рассказа о себе
MAX_FOLLOWUPS = 2
FOLLOWUP = {
    "en": "I also saw your {title} role. It fits me as well: {why} My CV is the same as above. "
          "If it's easier to consider me for just one of the two, let me know which.",
    "ru": "Увидел у вас ещё вакансию {title}. Она мне тоже подходит: {why} Резюме то же, что отправил выше. "
          "Если удобнее рассматривать меня на одну из двух, скажите, на какую.",
}


def followup_text(row, days_since: float) -> str:
    """Текст дополнения. Причину «почему подхожу» пишет Claude одной фразой и только из facts.md."""
    from . import brain
    en = lang_code(row["lang"]) != "ru"   # шаблоны дополнения: русский и английский (для остальных языков тоже)
    lang_name = "английском" if en else "русском"
    title = (json.loads(row["brain"] or "{}").get("title") or row["title"] or "").strip()
    prompt = (
        f"{brain._profile()}\n\n===== Вакансия =====\n{title}\n{(row['description'] or '')[:4000]}\n\n"
        "Кандидат уже написал этому рекрутёру по другой вакансии и теперь коротко добавляет, что ему подходит и эта. "
        f"Напиши ОДНУ фразу на {lang_name} языке, почему он подходит на эту вакансию. "
        "Она продолжает предложение после двоеточия, поэтому начинается со строчной буквы (кроме английского I) "
        "и заканчивается точкой. До 25 слов. Только факты из facts.md, ничего из раздела «Не разглашать», "
        "без тире, стрелок и кавычек-ёлочек, без общих слов про мотивацию. Ответь только этой фразой.")
    why = brain._human_text(brain._claude(prompt, "dm_followup", timeout=300)).strip().strip('"').strip()
    if "\n" in why or not 15 <= len(why) <= 300:
        raise RuntimeError("фраза для дополнения не получилась")
    if why[-1] not in ".!?":
        why += "."
    text = FOLLOWUP["en" if en else "ru"].format(title=title, why=why)
    if days_since >= 1:   # в тот же день второе приветствие не нужно
        text = ("Hello! " if en else "Добрый день! ") + text
    return text


def _sent_times(con) -> list[float]:
    raw = kv_get(con, "dm_times", "") or ""
    return [float(x) for x in raw.split(",") if x]


def _can_send(con, cfg: dict) -> tuple[bool, str]:
    tg = cfg["telegram"]
    pause = float(kv_get(con, "dm_pause_until", "0") or 0)
    if time.time() < pause:
        return False, tr("пауза после ограничения Telegram")
    start, end = (int(x) for x in tg.get("dm_hours", "11-19").split("-"))
    hour = datetime.now(MSK).hour
    if not (start <= hour < end):
        return False, tr("вне рабочих часов")
    times = [t for t in _sent_times(con) if time.time() - t < 86400]
    if len(times) >= tg.get("dm_per_day", 25):
        return False, tr("дневной лимит")
    if len([t for t in times if time.time() - t < 3600]) >= tg.get("dm_per_hour", 5):
        return False, tr("часовой лимит")
    return True, ""


def SKIPPABLE(tge) -> tuple:
    names = ("UsernameInvalidError", "UsernameNotOccupiedError", "UserPrivacyRestrictedError",
             "PrivacyPremiumRequiredError", "UserIsBlockedError", "InputUserDeactivatedError",
             "ChatWriteForbiddenError", "ChatAdminRequiredError", "ChannelPrivateError", "PeerIdInvalidError")
    return (ValueError,) + tuple(getattr(tge, n) for n in names if hasattr(tge, n))


def send_pending(cfg: dict, stats: dict, errors: list[str], max_now: int = 2) -> None:
    """Отправляет до max_now сообщений из очереди 'tg_auto' (вызывается из watch каждые 15 мин)."""
    if not configured() or not SESSION.with_suffix(".session").exists():
        return
    from telethon import errors as tge

    con = db()
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='tg_auto' ORDER BY score DESC").fetchall()
    pings = _ping_candidates(con, cfg)
    talks = _talk_rows(con)
    if not rows and not pings and not talks:
        return
    # run и watch вызывают отправку одновременно — без замка оба брали одну очередь и писали
    # рекрутеру дважды (29.10). Замок на весь проход + атомарный захват строки ниже.
    lock = SECRETS.parent / "work" / "tg_dm.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 3600:
        stats["dm_wait"] = "отправка уже идёт в другом процессе"
        return
    lock.write_text(str(os.getpid()))
    try:
        with client() as c:
            _send_rows(c, con, rows, cfg, stats, errors, max_now, tge)
            _send_pings(c, con, pings, cfg, stats, errors, tge)
            _reply_incoming(c, con, talks, cfg, stats, errors)
    finally:
        lock.unlink(missing_ok=True)


def _send_rows(c, con, rows, cfg: dict, stats: dict, errors: list[str], max_now: int, tge) -> None:
    sent = 0
    for r in rows:
        ok, why = _can_send(con, cfg)
        if not ok or sent >= max_now:
            stats["dm_wait"] = why or "лимит тика"
            break
        extra = json.loads(r["extra"] or "{}")
        user = extra.get("dm_user")
        last = kv_get(con, f"dm_user:{user.lower()}", "") if user else ""
        recent = bool(last and time.time() - float(last) < 14 * 86400)
        more = recent and bool(extra.get("dm_followup"))
        if not user or (recent and not more):
            set_status(con, r["id"], "queued", "уже писали этому рекрутеру — проверьте вручную" if user else "нет контакта")
            continue
        # Писать только человеку: в постах бывают каналы (@updatemycv) и боты
        try:
            ent = c.get_entity(user)
        except Exception:  # noqa: BLE001
            ent = None
        if ent is None or type(ent).__name__ != "User" or getattr(ent, "bot", False):
            set_status(con, r["id"], "queued", f"@{user} — не человек (канал/бот/нет такого), писать некому")
            continue
        # Захват строки: если её уже забрал другой процесс — пропускаем
        cur = con.execute("UPDATE vacancies SET status='tg_sending' WHERE id=? AND status='tg_auto'", (r["id"],))
        con.commit()
        if cur.rowcount == 0:
            continue
        try:
            # Письмо — подписью к PDF-резюме, одним сообщением: без резюме рекрутер переспрашивает или пропускает
            pdf, pdf_name = resume_for(r["lang"])
            if more:
                c.send_message(user, followup_text(r, (time.time() - float(last)) / 86400))
            elif pdf:
                from telethon.tl.types import DocumentAttributeFilename
                c.send_file(user, str(pdf), caption=r["letter"], attributes=[DocumentAttributeFilename(pdf_name)])
            else:
                c.send_message(user, r["letter"])
        except (tge.PeerFloodError, tge.FloodWaitError) as e:
            set_status(con, r["id"], "tg_auto", r["status_reason"] or "")
            kv_set(con, "dm_pause_until", str(time.time() + 86400))
            errors.append(f"Telegram ограничил отправку ({type(e).__name__}) — автоотклики в TG на паузе 24 ч")
            from . import bot
            bot.send(tr("⚠️ Telegram ограничил отправку сообщений ({p0}). Автоотклики в TG на паузе 24 часа.", p0=type(e).__name__))
            break
        except SKIPPABLE(tge) as e:
            set_status(con, r["id"], "queued", f"не удалось написать @{user}: {type(e).__name__}")
            continue
        except Exception as e:  # noqa: BLE001 — не оставляем строку висеть в tg_sending
            set_status(con, r["id"], "queued", f"ошибка отправки @{user}: {type(e).__name__}: {e}"[:300])
            errors.append(f"TG @{user}: {type(e).__name__}")
            continue
        now = time.time()
        kv_set(con, "dm_times", ",".join(str(t) for t in (_sent_times(con) + [now])[-200:]))
        if more:   # отдельная причина: напоминания и разбор ответов идут по первой вакансии, чат один
            kv_set(con, f"dm_more:{user.lower()}", str(int(kv_get(con, f"dm_more:{user.lower()}", "0") or 0) + 1))
            set_status(con, r["id"], "applied", f"дополнил @{user} в Telegram", applied_at=now_iso())
        else:
            kv_set(con, f"dm_user:{user.lower()}", str(now))
            kv_set(con, f"dm_more:{user.lower()}", "0")
            set_status(con, r["id"], "applied", f"написал @{user} в Telegram", applied_at=now_iso())
        sent += 1
        try:
            from . import bot
            title = (json.loads(r["brain"] or "{}").get("title") or r["title"] or "")[:100]
            bot.send(tr("✈️ {p0} @{p1} в Telegram: {p2}", p0=tr('Дополнил в чате с') if more else tr('Написал'), p1=bot._e(user), p2=bot._e(title)))
        except Exception:  # noqa: BLE001
            pass
        time.sleep(random.uniform(20, 60))
    stats["dm_sent"] = stats.get("dm_sent", 0) + sent


# ---------------------------------------------------------------- пинг без ответа

PING_DAYS = (3, 7)   # напоминания рекрутёру на 3-й и 7-й день после сообщения, не больше двух (как на hh)
PINGS = [
    "Здравствуйте! Подскажите, удалось посмотреть моё резюме по вакансии {title}? Буду рад созвониться в удобное время.",
    "Здравствуйте! Напомню о себе по вакансии {title}, актуален ли ещё поиск? Готов созвониться, когда вам удобно.",
    "Добрый день! Возвращаюсь к вакансии {title}. Если позиция открыта, буду рад коротко пообщаться.",
    "Здравствуйте! Есть ли новости по вакансии {title}? Могу ответить на вопросы здесь или созвониться.",
    "Добрый день! Мне очень интересна вакансия {title}. Если нужно что-то дополнительно рассказать, напишите, отвечу сразу.",
    "Здравствуйте! Подскажите, на каком этапе рассмотрение моего резюме по вакансии {title}? Буду благодарен за любую обратную связь.",
    "Добрый день! Напоминаю о себе по вакансии {title}. Готов пройти тестовое или показать примеры проектов, если это поможет.",
]
PING_PREFIXES = tuple(p.split("{title}")[0][:30] for p in PINGS)


def _ping_state(con, rid) -> dict:
    raw = kv_get(con, f"dm_ping:{rid}") or ""
    if raw in ("replied", "manual", "failed"):
        return {"stop": raw}
    if raw.startswith("{"):
        return json.loads(raw)
    if raw and raw != "sending":   # старый формат: дата единственного пинга
        return {"n": 1, "last": raw[:10]}
    return {}


def _ping_candidates(con, cfg: dict) -> list:
    """Наши сообщения в Telegram старше ping_after_days без пинга (ответ проверяется при отправке)."""
    days = cfg["telegram"].get("ping_after_days", 1)
    rows = con.execute(
        "SELECT * FROM vacancies WHERE source='tg' AND status='applied' AND status_reason LIKE 'написал @% в Telegram' "
        "AND applied_at < ? AND applied_at > ?",
        ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"),
         (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds"))).fetchall()
    today = datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")
    out = []
    for r in rows:
        st = _ping_state(con, r["id"])
        n = st.get("n", 0)
        if st.get("stop") or n >= len(PING_DAYS) or st.get("last") == today:
            continue
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(r["applied_at"])).days
        if age >= PING_DAYS[n]:
            out.append(r)
    return out


def _send_pings(c, con, rows, cfg: dict, stats: dict, errors: list[str], tge) -> None:
    """Один короткий пинг, если рекрутер не ответил ни на что после нашего сообщения."""
    for r in rows:
        ok, why = _can_send(con, cfg)
        if not ok:
            stats["ping_wait"] = why
            break
        user = re.search(r"@(\w+)", r["status_reason"]).group(1)
        sent_at = datetime.fromisoformat(r["applied_at"])
        msgs = c.get_messages(user, limit=30)
        if any(not m.out and m.date >= sent_at for m in msgs):
            kv_set(con, f"dm_ping:{r['id']}", "replied")   # ответил — дальше переписку ведёт _reply_incoming
            continue
        if any(m.out and m.date > sent_at + timedelta(minutes=5) and not (m.message or "").startswith(PING_PREFIXES)
               for m in msgs):
            kv_set(con, f"dm_ping:{r['id']}", "manual")    # владелец дописал сам — не вмешиваемся
            continue
        st = _ping_state(con, r["id"])
        # r["title"] у Telegram — сырая первая строка поста (#город, эмодзи); нормальное название даёт ИИ
        title = (json.loads(r["brain"] or "{}").get("title") or "").split(" (")[0].strip()
        text = PINGS[st.get("n", 0) % len(PINGS)].format(title=f"«{title}»" if title else "из вашего поста")
        try:
            c.send_message(user, text)
        except (tge.PeerFloodError, tge.FloodWaitError) as e:
            kv_set(con, "dm_pause_until", str(time.time() + 86400))
            errors.append(f"Telegram ограничил отправку ({type(e).__name__}): пинги на паузе 24 ч")
            break
        except SKIPPABLE(tge):
            kv_set(con, f"dm_ping:{r['id']}", "failed")
            continue
        now = time.time()
        today = datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")
        kv_set(con, f"dm_ping:{r['id']}", json.dumps({"n": st.get("n", 0) + 1, "last": today}))
        kv_set(con, "dm_times", ",".join(str(t) for t in (_sent_times(con) + [now])[-200:]))
        stats["dm_pinged"] = stats.get("dm_pinged", 0) + 1
        time.sleep(random.uniform(20, 60))


# ---------------------------------------------------------------- ответы рекрутерам

def _talk_rows(con) -> list:
    """Наши TG-отклики за 30 дней — в них ищем новые входящие от рекрутера."""
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    return con.execute(
        "SELECT * FROM vacancies WHERE source='tg' AND status IN ('applied','interview') "
        "AND status_reason LIKE 'написал @% в Telegram' AND applied_at > ?", (since,)).fetchall()


def _reply_incoming(c, con, rows, cfg: dict, stats: dict, errors: list[str]) -> None:
    """Рекрутер ответил — отвечаем сами по профилю, владельцу уведомление.
    Оффер, документы, большое тестовое — только алерт. Последнее слово наше — ничего не делаем."""
    import json
    from . import bot, brain
    from .core import in_work_hours
    ok, why = _can_send(con, cfg)
    if not ok and why == tr("вне рабочих часов") and not in_work_hours(cfg, "chat_hours_msk"):
        return   # отвечаем рекрутерам в часы ответов HR (9-21 МСК), первые сообщения — в dm_hours
    chats = []
    for r in rows:
        user = re.search(r"@(\w+)", r["status_reason"]).group(1)
        try:
            msgs = list(reversed(c.get_messages(user, limit=15)))
        except Exception:  # noqa: BLE001
            continue
        if not msgs or msgs[-1].out:
            continue
        last = msgs[-1]
        key = f"dm_reply:{user.lower()}:{last.id}"
        if kv_get(con, key):
            continue
        hist = "\n".join(f"{'Я' if m.out else 'Рекрутер'}: {m.message or '[файл]'}" for m in msgs)
        title = (json.loads(r["brain"] or "{}").get("title") or r["title"] or "")[:120]
        chats.append({"chat_id": user, "message_id": last.id, "is_bot": False, "vacancy": title,
                      "company": json.loads(r["brain"] or "{}").get("company") or "", "history": hist[-6000:], "_key": key})
    if not chats:
        return
    try:
        answers = {str(a.get("chat_id")): a for a in brain.answer_chats(
            [{k: v for k, v in ch.items() if k != "_key"} for ch in chats])}
    except Exception as e:  # noqa: BLE001
        errors.append(f"ИИ-ответы рекрутерам TG: {e}")
        return
    for ch in chats:
        a = answers.get(ch["chat_id"]) or {}
        answer = (a.get("answer") or "").strip()
        last_in = ch["history"].rsplit("\n", 1)[-1][-600:]
        if a.get("needs_human"):
            kv_set(con, ch["_key"], "alerted")
            bot.send(tr("🙋 <b>Рекрутер @{p0} — нужен ваш ответ</b>: {p1}\n{p2}\n\n<i>{p3}</i>", p0=bot._e(ch['chat_id']), p1=bot._e(a.get('why') or ''), p2=bot._e(ch['vacancy']), p3=bot._e(last_in)))
            continue
        if not answer:
            kv_set(con, ch["_key"], "noreply")
            continue
        if not cfg.get("chats", {}).get("auto_reply", True):
            kv_set(con, ch["_key"], "drafted")
            bot.send(tr("✋ <b>Рекрутёр @{p0} ответил в Telegram</b>: {p1}\n\n<i>{p2}</i>\n\nЧерновик ответа (отправьте сами в чате с рекрутёром):\n<pre>{p3}</pre>", p0=bot._e(ch['chat_id']), p1=bot._e(ch['vacancy']), p2=bot._e(last_in), p3=bot._e(answer[:1500])))
            continue
        try:
            c.send_message(ch["chat_id"], answer)
        except Exception as e:  # noqa: BLE001
            errors.append(f"TG ответ @{ch['chat_id']}: {type(e).__name__}")
            continue
        kv_set(con, ch["_key"], now_iso())
        stats["dm_replied"] = stats.get("dm_replied", 0) + 1
        bot.send(tr("🤖 <b>Ответил рекрутеру @{p0}</b>: {p1}\n\n<i>{p2}</i>\n\n➡️ {p3}", p0=bot._e(ch['chat_id']), p1=bot._e(ch['vacancy']), p2=bot._e(last_in), p3=bot._e(answer[:900])))
        time.sleep(random.uniform(20, 60))

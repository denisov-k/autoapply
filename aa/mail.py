"""Отклики на почту: письмо из карточки с PDF-резюме, с почтового ящика владельца (SMTP).

Настройка: scripts/mail_setup.py (спрашивает адрес и пароль приложения, пишет в .env).
Если в config.toml [mail] auto_send = true (по умолчанию), вакансии, где отклик только по почте, уходят сами:
Telegram-посты с одной почтой и сайты, где сервер не нашёл формы, но нашёл адрес. Иначе письмо уходит
после кнопки «Отправить письмо» в меню бота. Отправка в любое время суток, не больше 3 писем за 15 минут.
"""
from __future__ import annotations

import imaplib
import json
import logging
import os
import re
import smtplib
import ssl
import time
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from .core import EMAIL_RE, apply_route, db, now_iso, set_status
from .i18n import tr

log = logging.getLogger("aa.mail")
MAX_PER_TICK = 3  # писем за один проход watch (каждые 15 минут)


def configured() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"))


def _connect() -> smtplib.SMTP:
    host, port = os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=40)
    else:
        s = smtplib.SMTP(host, port, timeout=40)
        s.starttls(context=ctx)
    s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    return s


def imap() -> imaplib.IMAP4_SSL:
    """Вход в тот же ящик по IMAP: адрес и пароль приложения из SMTP, сервер IMAP_HOST или smtp.* → imap.*."""
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    host = os.environ.get("IMAP_HOST") or re.sub(r"^smtp\.", "imap.", os.environ.get("SMTP_HOST", ""))
    if not (user and pw and host):
        raise RuntimeError("нет почты: SMTP_USER / SMTP_PASSWORD / SMTP_HOST в .env (scripts/mail_setup.py)")
    im = imaplib.IMAP4_SSL(host, 993, timeout=40)
    im.login(user, pw)
    return im


def folders(im) -> list[str]:
    """Входящие и спам: папка с флагом Junk (имя у каждого почтовика своё) или с именем Junk / Spam."""
    out = ["INBOX"]
    for line in im.list()[1] or []:
        line = line.decode(errors="replace")
        m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
        name = m.group(1) if m else ""
        if name and name != "INBOX" and (r"\Junk" in line or name.split("/")[-1].lower() in ("junk", "spam")):
            out.append(f'"{name}"')
    return out


def hdr(msg, name: str) -> str:
    try:
        return str(make_header(decode_header(msg.get(name, "") or "")))
    except Exception:  # noqa: BLE001
        return str(msg.get(name, "") or "")


def msg_text(msg) -> str:
    """Текст письма: сначала text/plain, иначе HTML без стилей, скриптов и тегов (ссылки из href сохраняются)."""
    plain, html = [], []
    for p in msg.walk():
        ct = p.get_content_type()
        if ct not in ("text/plain", "text/html") or p.get_filename():
            continue
        body = (p.get_payload(decode=True) or b"").decode(p.get_content_charset() or "utf-8", "replace")
        (plain if ct == "text/plain" else html).append(body)
    if plain:
        return "\n".join(plain)
    h = "\n".join(html)
    h = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", " ", h)
    links = " ".join(re.findall(r'href="(https://[^"]+)"', h))
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", h)
    import html as _html
    return _html.unescape(re.sub(r"<[^>]+>", " ", h)) + " " + links


def save_sent(msg) -> None:
    """Копия отправленного письма в «Отправленные» по IMAP: SMTP сам её туда не кладёт.
    Раньше копия шла скрытой копией себе и падала во «Входящие»."""
    try:
        with imap() as im:
            box = None
            for raw in im.list()[1] or []:
                line = raw.decode(errors="replace")
                m = re.search(r'"([^"]+)"\s*$', line)
                if r"\Sent" in line and m:
                    box = f'"{m.group(1)}"'
                    break
            if box:
                im.append(box, r"(\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
    except Exception as e:  # noqa: BLE001
        log.warning("копия в «Отправленные» не сохранилась: %s", e)


def check_login() -> None:
    """Проверка адреса и пароля без отправки письма. Бросает исключение, если вход не удался."""
    _connect().quit()


def recipient(row) -> str | None:
    """Адрес из поста: первый e-mail в контактах вакансии."""
    brain = json.loads(row["brain"] or "{}")
    m = EMAIL_RE.search(f"{row['contact'] or ''} {brain.get('contact') or ''}")
    return m.group(0).rstrip(".,;") if m else None


def build(row, to: str) -> EmailMessage:
    from .tg_dm import resume_for
    from .tg_dm import lang_code
    en = lang_code(row["lang"]) != "ru"   # тема и имя отправителя: русские только для русских писем
    brain = json.loads(row["brain"] or "{}")
    title = (brain.get("title") or row["title"] or "").strip()[:120]
    sender = os.environ.get("SMTP_FROM") or os.environ["SMTP_USER"]
    name = os.environ.get("SMTP_NAME_EN" if en else "SMTP_NAME_RU") or ""
    msg = EmailMessage()
    msg["From"] = formataddr((name, sender))
    msg["To"] = to
    msg["Subject"] = (f"Application: {title}" if en else f"Отклик на вакансию: {title}") if title else ("Job application" if en else "Отклик на вакансию")
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(row["letter"] or "")
    pdf, pdf_name = resume_for(row["lang"])
    if pdf:
        msg.add_attachment(pdf.read_bytes(), maintype="application", subtype="pdf", filename=pdf_name)
    return msg


def auto_send(cfg: dict) -> bool:
    return configured() and bool(cfg.get("mail", {}).get("auto_send", True))


def queue(con, row, to: str | None = None) -> str:
    """Ставит вакансию в очередь на отправку почтой (кнопка «Отправить письмо» или сервер сам)."""
    if not configured():
        return tr("❌ почта не настроена (scripts/mail_setup.py)")
    to = to or recipient(row)
    if not to:
        return tr("❌ в посте нет адреса почты")
    if not (row["letter"] or "").strip():
        return tr("❌ у вакансии нет письма")
    extra = json.loads(row["extra"] or "{}")
    extra["mail_to"] = to
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), row["id"]))
    set_status(con, row["id"], "mail_auto", f"в очереди на письмо {to}")
    con.commit()
    return tr("📧 в очереди: {p0}", p0=to)


def queue_email_only(con, cfg: dict) -> int:
    """auto_send: вакансии из очереди, где отклик только по почте, ставятся на отправку без кнопки."""
    if not auto_send(cfg):
        return 0
    n = 0
    for r in con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh'").fetchall():
        if apply_route(r) == "email" and (r["letter"] or "").strip() and recipient(r):
            queue(con, r)
            n += 1
    return n


def send_pending(cfg: dict, stats: dict, errors: list[str]) -> None:
    """Отправляет письма из очереди 'mail_auto' (вызывается из watch и run). Часы не ограничены: почта никого не будит."""
    if not configured():
        return
    con = db()
    queue_email_only(con, cfg)
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='mail_auto' ORDER BY score DESC LIMIT ?", (MAX_PER_TICK,)).fetchall()
    if not rows:
        return
    from . import bot
    try:
        smtp = _connect()
    except Exception as e:  # noqa: BLE001
        errors.append(f"почта: вход не удался ({type(e).__name__})")
        bot.alert_once("smtp_login", tr("⚠️ Не удалось войти в почту для отправки откликов. Проверьте пароль приложения: scripts/mail_setup.py"))
        return
    bot.alert_clear("smtp_login")
    sent = 0
    try:
        for r in rows:
            to = json.loads(r["extra"] or "{}").get("mail_to") or recipient(r)
            # захват строки: watch и run могут идти одновременно
            cur = con.execute("UPDATE vacancies SET status='mail_sending' WHERE id=? AND status='mail_auto'", (r["id"],))
            con.commit()
            if cur.rowcount == 0 or not to:
                continue
            try:
                m = build(r, to)
                smtp.send_message(m)
                save_sent(m)
                ex = json.loads(r["extra"] or "{}")
                ex["mail_msgid"] = m["Message-ID"]   # по нему узнаём ответ работодателя (aa/inbox.py)
                con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(ex, ensure_ascii=False), r["id"]))
            except Exception as e:  # noqa: BLE001
                set_status(con, r["id"], "queued", f"письмо на {to} не ушло: {type(e).__name__}: {e}"[:300])
                errors.append(f"почта {to}: {type(e).__name__}")
                continue
            set_status(con, r["id"], "applied", f"написал на почту {to}", applied_at=now_iso())
            sent += 1
            title = (json.loads(r["brain"] or "{}").get("title") or r["title"] or "")[:100]
            bot.send(tr("📧 Отправил письмо на {p0}: {p1}", p0=bot._e(to), p1=bot._e(title)))
            time.sleep(5)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001
            pass
    stats["mail_sent"] = stats.get("mail_sent", 0) + sent

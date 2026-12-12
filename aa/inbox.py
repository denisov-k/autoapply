"""Ответы работодателей на почту: письма из ящика владельца (IMAP) → в бот.

Раз в 15 минут (из watch) читаем новые письма во входящих и в спаме. Письмо привязываем к вакансии, на которую
откликались не через hh: ответ на наше письмо (In-Reply-To), домен отправителя или название компании.
Claude разбирает письмо: приглашение, отказ, тестовое, вопрос, автоответ. Приглашение, тестовое и вопрос
приходят в бот со сводкой и черновиком ответа (Отправить / Править / Пропустить), отказ: короткой строкой.
Рассылки и автоответы «мы получили ваш отклик» не беспокоят. Письма hh.ru здесь не разбираются (их видит watch через API).
"""
from __future__ import annotations

import email
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from urllib.parse import urlparse

from . import mail
from .core import Vacancy, db, kv_get, kv_set, now_iso, upsert_vacancy
from .i18n import tr

log = logging.getLogger("aa.inbox")
MAX_SCAN = 300          # писем за проход: просмотр заголовков дешёвый
MAX_CLAUDE = 10         # писем за проход, которые разбирает Claude (остальные в следующий раз)
FIRST_DAYS = 14          # первый запуск: разобрать письма за две недели
SCHEMA = """CREATE TABLE IF NOT EXISTS mail_replies (
  key TEXT PRIMARY KEY, msgid TEXT, from_addr TEXT, subject TEXT, vacancy_id TEXT, kind TEXT,
  summary TEXT, body TEXT, answer TEXT, status TEXT, created_at TEXT, refs TEXT)"""

# Домены, по которым нельзя узнать компанию: почтовые сервисы, площадки, ATS
GENERIC = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com", "me.com",
           "mail.ru", "yandex.ru", "ya.ru", "bk.ru", "inbox.ru", "list.ru", "proton.me", "protonmail.com",
           "ycombinator.com", "t.me", "telegram.org", "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com",
           "getmatch.ru", "habr.com", "wantapply.com", "linkedin.com", "remotive.com", "remoteok.com", "himalayas.app",
           "weworkremotely.com", "cryptojobslist.com", "hh.ru", "hh.kz", "headhunter.ru", "smartrecruiters.com",
           "bamboohr.com", "recruitee.com", "teamtailor.com", "personio.de", "breezy.hr", "jobvite.com", "workday.com",
           "myworkdayjobs.com", "icims.com", "huntflow.ru", "potok.io", "notion.so", "notion.site", "google.com",
           "forms.gle", "typeform.com", "teletype.in", "github.com", "geekjob.ru"}
SKIP_SENDERS = re.compile(r"hh\.ru|headhunter|getmatch\.ru$|apple\.com|icloud\.com|github\.com|google\.com|telegram", re.I)
JOB_RE = re.compile(r"interview|application|applied|candida|position|role|offer|assessment|assignment|recruit|hiring|"
                    r"собеседован|отклик|вакан|кандидат|оффер|тестов|резюме|созвон|рекрут", re.I)
# Автоответ «получили отклик» по теме письма: без Claude
ACK_RE = re.compile(r"thanks? (you )?for (applying|your (job )?application|your interest)|application (was )?received|"
                    r"received your (application|resume|cv)|got your application|we got it|"
                    r"благодарим за отклик|спасибо за отклик|ваш отклик получен|получили ваш отклик", re.I)

# Рассылки вакансий с сайтов (подписка владельца на его почту): вакансии из них уходят в обычный поиск.
ALERT_SENDERS = re.compile(r"(^|\.)(indeed\.[a-z.]+|linkedin\.com|stepstone\.[a-z.]+|glassdoor\.[a-z.]+|adzuna\.[a-z.]+|"
                           r"totaljobs\.com|reed\.co\.uk|monster\.[a-z.]+|xing\.com|werk\.nl|nationalevacaturebank\.nl|"
                           r"jooble\.[a-z.]+|careerjet\.[a-z.]+|welcometothejungle\.com|randstad\.[a-z.]+|tempo-team\.[a-z.]+|"
                           r"arbeitsagentur\.de|europa\.eu|jobbird\.com|indeedemail\.com)$", re.I)
# Тема письма-рассылки на основных языках (вакансии, работа, предложения): en, nl, de, fr, es, it, pt, pl, cs, sv, fi, ru, uk
ALERT_RE = re.compile(r"\bjobs?\b|vacature|vacanc|vakatur|stellen|job ?alert|jobagent|\bemplois?\b|offres? d|empleo|"
                      r"ofertas?|lavoro|offert[ae]|\bvagas?\b|oferty|ofert\b|prac[ay]\b|pozic|nabídk|\bjobb|työpaik|"
                      r"ваканси|подборк|работ[аы]|робот[аи]", re.I)
ALERT_PROMPT = """Это письмо-рассылка вакансий с сайта {site}. Выпиши из него все вакансии.
Ниже текст письма и пронумерованные ссылки. Для каждой вакансии укажи номер ссылки, которая ведёт на неё
(не на отписку, настройки или общий поиск). Ответь только JSON-массивом:
[{{"title": "<должность>", "company": "<компания или ''>", "location": "<город, страна или ''>",
   "salary": "<как в письме или ''>", "snippet": "<что ещё сказано о вакансии, до 300 символов>", "link": <номер>}}]
Если вакансий нет: [].

===== Текст =====
{text}

===== Ссылки =====
{links}
"""

PROMPT = """Ты помогаешь кандидату с поиском работы. Пришло письмо на его почту. Разбери его.

Вакансии, на которые кандидат откликался (id, компания, должность):
{vacancies}
{hint}
Письмо:
От: {sender}
Тема: {subject}
-----
{body}
-----

Ответь ТОЛЬКО JSON:
{{"kind": "invite|test|question|reject|ack|other|not_job",
  "vacancy": "id вакансии из списка или null",
  "summary": "1-2 предложения по-русски: кто пишет и что хочет (дата и время созвона, срок тестового, если есть)",
  "answer": "черновик ответа или пустая строка"}}

kind: invite: зовут на созвон или собеседование; test: прислали тестовое или анкету; question: задают вопрос или
просят что-то прислать; reject: отказ; ack: автоматическое «получили ваш отклик, ответим позже»; other: другое письмо
по откликам; not_job: письмо не про работу (рассылка, реклама, уведомление сервиса, коды входа).
answer: только для invite, test, question, other. На языке письма, коротко, от имени кандидата, по фактам из профиля.
Приглашение: согласиться, если время не указано, предложить ответить удобным слотом (без выдуманных дат).
Нельзя обещать то, чего нет в профиле; если нужен ответ, которого в профиле нет, напиши вопрос кандидату в summary
и оставь answer пустым.

===== ПРОФИЛЬ =====
{profile}
"""


def _domain(host: str) -> str:
    host = (host or "").lower().split(":")[0].strip(".")
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _norm(s: str) -> str:
    s = re.sub(r"\(.*?\)|\b(inc|llc|ltd|gmbh|ооо|ao|corp|labs?|technologies|group)\b\.?", " ", (s or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^\w ]", " ", s)).strip()


def _candidates(con) -> list:
    since = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    return con.execute("SELECT rowid,* FROM vacancies WHERE source!='hh' AND applied_at IS NOT NULL AND applied_at>? "
                       "ORDER BY applied_at DESC LIMIT 300", (since,)).fetchall()


def _match(rows, msg, sender: str, subject: str, body: str):
    """Вакансия по письму: ответ на наше письмо, домен отправителя, название компании."""
    refs = f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}"
    sdom = _domain(sender.rsplit("@", 1)[-1])
    head = _norm(f"{mail.hdr(msg, 'From')} {subject}")
    text = _norm(body[:3000])
    by_name = None
    for r in rows:
        ex = json.loads(r["extra"] or "{}")
        if ex.get("mail_msgid") and ex["mail_msgid"] in refs:
            return r
        doms = {_domain(urlparse(u).hostname or "") for u in (r["url"], ex.get("apply_url"), ex.get("form_url")) if u}
        if ex.get("mail_to"):
            doms.add(_domain(ex["mail_to"].rsplit("@", 1)[-1]))
        if sdom not in GENERIC and sdom in doms - GENERIC:
            return r
        name = _norm(r["company"])
        if by_name is None and len(name) >= 3 and (re.search(rf"\b{re.escape(name)}\b", head) or
                                                    (len(name) >= 5 and re.search(rf"\b{re.escape(name)}\b", text))):
            by_name = r
    return by_name


def _clean(body: str) -> str:
    """Без цитаты нашего письма и лишних пустых строк."""
    out = []
    for line in body.splitlines():
        if re.match(r"\s*(On .{5,80} wrote:|.{0,60}\d{4}.{0,40}пишет:|-----Original Message|From: )", line):
            break
        if not line.lstrip().startswith(">"):
            out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()[:4000]


def _classify(rows, vac, sender: str, subject: str, body: str) -> dict:
    from .brain import HUMAN_RULE, _claude, _extract_json, _profile
    lst = "\n".join(f"v{r['rowid']} | {r['company']} | {r['title']}" for r in rows[:40])
    hint = tr("\nСкорее всего письмо по вакансии v{p0} ({p1}).\n", p0=vac['rowid'], p1=vac['company']) if vac else ""
    prompt = PROMPT.format(vacancies=lst or "(нет)", hint=hint, sender=sender, subject=subject, body=body,
                           profile=_profile()) + HUMAN_RULE
    data = _extract_json(_claude(prompt, "inbox", timeout=600))
    return data if isinstance(data, dict) else {}


def card(row) -> tuple[str, list]:
    from .bot import _e
    icon = {"invite": "📅", "test": "🧪", "question": "❓"}.get(row["kind"], "✉️")
    text = (tr("{p0} <b>Письмо: {p1}</b>\nОт: {p2}\n{p3}\n\n<blockquote expandable>{p4}</blockquote>", p0=icon, p1=_e(row['subject'] or '')[:150], p2=_e(row['from_addr']), p3=_e(row['summary'] or ''), p4=_e((row['body'] or '')[:1800])))
    buttons = []
    if (row["answer"] or "").strip():
        text += tr("\n\nЧерновик ответа:\n<pre>{p0}</pre>", p0=_e(row['answer']))
        buttons = [[(tr("✅ Отправить"), f"e:send:{row['key']}"), (tr("✏️ Править"), f"e:edit:{row['key']}"),
                    ("⏭", f"e:skip:{row['key']}")]]
    else:
        buttons = [[(tr("✏️ Написать ответ"), f"e:edit:{row['key']}"), ("⏭", f"e:skip:{row['key']}")]]
    return text, buttons


def reply(row) -> None:
    """Ответ на письмо работодателя с ящика владельца (в той же цепочке)."""
    sender = os.environ.get("SMTP_FROM") or os.environ["SMTP_USER"]
    ru = bool(re.search(r"[а-яё]", row["answer"] or "", re.I))
    msg = EmailMessage()
    msg["From"] = formataddr((os.environ.get("SMTP_NAME_RU" if ru else "SMTP_NAME_EN") or "", sender))
    msg["To"] = row["from_addr"]
    subj = row["subject"] or ""
    msg["Subject"] = subj if re.match(r"(?i)re:", subj) else f"Re: {subj}"
    if row["msgid"]:
        msg["In-Reply-To"] = row["msgid"]
        msg["References"] = f"{row['refs'] or ''} {row['msgid']}".strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(row["answer"])
    smtp = mail._connect()
    try:
        smtp.send_message(msg)
        mail.save_sent(msg)
    finally:
        smtp.quit()


def _new_uids(im, folder: str, con) -> tuple[str, list[bytes]]:
    if im.select(folder, readonly=True)[0] != "OK":
        return "", []
    v = (im.response("UIDVALIDITY")[1] or [b"0"])[0]
    validity = v.decode() if isinstance(v, bytes) else str(v or "0")
    key = f"inbox:{folder}"
    saved = (kv_get(con, key, "") or "").split(":")
    if len(saved) == 2 and saved[0] == validity:
        _, data = im.uid("search", None, f"UID {int(saved[1]) + 1}:*")
        uids = [u for u in (data[0] or b"").split() if int(u) > int(saved[1])]
    else:
        day = (datetime.now(timezone.utc) - timedelta(days=FIRST_DAYS)).strftime("%d-%b-%Y")
        _, data = im.uid("search", None, f'(SINCE "{day}")')
        uids = (data[0] or b"").split()
    return validity, uids


def poll(cfg: dict, stats: dict, errors: list[str]) -> None:
    if not mail.configured() or not cfg.get("mail", {}).get("read_replies", True):
        return
    from . import bot
    con = db()
    con.execute(SCHEMA)
    me = (os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or "").lower()
    rows = _candidates(con)
    calls = [0]
    try:
        with mail.imap() as im:
            for folder in mail.folders(im):
                try:
                    validity, uids = _new_uids(im, folder, con)
                except Exception as e:  # noqa: BLE001
                    log.warning("inbox %s: %s", folder, e)
                    continue
                saved = (kv_get(con, f"inbox:{folder}", "") or "").split(":")
                last = int(saved[1]) if len(saved) == 2 and saved[0] == validity else 0
                for uid in uids[:MAX_SCAN]:
                    if calls[0] >= MAX_CLAUDE:
                        break
                    try:
                        _handle(con, im, folder, uid, rows, me, stats, calls,
                                alerts=cfg.get("mail", {}).get("job_alerts", True))
                    except Exception as e:  # noqa: BLE001
                        log.exception("inbox: письмо %s", uid)
                        errors.append(f"почта: разбор письма: {type(e).__name__}")
                        break   # письмо разберём в следующий раз (например, кончились лимиты Claude)
                    last = max(last, int(uid))
                if uids:
                    kv_set(con, f"inbox:{folder}", f"{validity}:{last}")
                    con.commit()
                if calls[0] >= MAX_CLAUDE:
                    break
        bot.alert_clear("imap_login")
    except Exception as e:  # noqa: BLE001
        errors.append(f"почта: чтение ответов: {type(e).__name__}")
        bot.alert_once("imap_login", tr("⚠️ Не удалось прочитать почту (ответы работодателей). Проверьте пароль приложения: scripts/mail_setup.py"), hours=24)


def _alert_domain(con, domain: str) -> str:
    """Отправитель рассылки вакансий: "known" (известная площадка), "suggested" (площадку подобрал бот пользователю,
    /alerts find: письма с mail.pracuj.pl считаются рассылкой, если подобран pracuj.pl) или ""."""
    if ALERT_SENDERS.search(domain):
        return "known"
    from urllib.parse import urlparse
    for x in json.loads(kv_get(con, "alert_suggestions", "") or "[]"):
        host = (urlparse(x.get("url") or "").hostname or "").lower().removeprefix("www.")
        base = ".".join(host.split(".")[-2:]) if host else ""
        if base and (domain == base or domain.endswith("." + base)):
            return "suggested"   # тему не проверяем: если в письме нет вакансий, Claude вернёт []
    return ""


def _links(msg) -> tuple[list[tuple[str, str]], str]:
    """(текст, адрес) ссылок из HTML-части письма и её текст (в рассылках он полнее текстовой части)."""
    from bs4 import BeautifulSoup
    html_part = next((p for p in msg.walk() if p.get_content_type() == "text/html"), None)
    if not html_part:
        return [], ""
    raw = html_part.get_payload(decode=True) or b""
    soup = BeautifulSoup(raw.decode(html_part.get_content_charset() or "utf-8", "replace"), "html.parser")
    for t in soup(["style", "script", "head"]):
        t.decompose()
    text = re.sub(r"\n\s*\n+", "\n", soup.get_text("\n"))
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href, label = a["href"].strip(), " ".join(a.get_text(" ").split())
        if href.startswith("http") and 3 <= len(label) <= 200 and href not in seen:
            seen.add(href)
            out.append((" ".join(a.get_text(" ").split()), href))
    return out[:120], text


def _alert(con, msg, domain: str, subject: str, stats: dict, calls: list) -> None:
    """Письмо-рассылка вакансий: Claude выписывает вакансии, они идут в обычный поиск (source alert)."""
    import hashlib

    from . import brain
    links, html_text = _links(msg)
    if not links:
        return
    calls[0] += 1
    plain = _clean(mail.msg_text(msg))
    prompt = ALERT_PROMPT.format(site=domain, text=(html_text if len(html_text) > len(plain) else plain)[:6000],
                                 links="\n".join(f"[{i}] {t}" for i, (t, _) in enumerate(links)))
    data = brain._extract_json(brain._claude(prompt, "alert", timeout=300))
    new = 0
    for it in data if isinstance(data, list) else []:
        try:
            href = links[int(it.get("link"))][1]
        except (TypeError, ValueError, IndexError):
            continue
        title, company = (it.get("title") or "").strip(), (it.get("company") or "").strip()
        if not title:
            continue
        vid = "alert:" + hashlib.sha1(f"{title.lower()}|{company.lower()}".encode()).hexdigest()[:16]
        desc = "\n".join(x for x in (it.get("salary") and tr("Зарплата: {p0}", p0=it['salary']), it.get("snippet")) if x)
        v = Vacancy(id=vid, source="alert", url=href, title=title, company=company, location=it.get("location") or "",
                    description=desc, posted_at=now_iso(),
                    extra={"apply_url": href, "alert_from": domain, "needs_details": True})
        new += bool(upsert_vacancy(con, v))
    con.commit()
    stats["alert_new"] = stats.get("alert_new", 0) + new


def _handle(con, im, folder: str, uid: bytes, rows, me: str, stats: dict, calls: list, alerts: bool = True) -> None:
    from . import bot
    _, data = im.uid("fetch", uid, "(BODY.PEEK[])")   # PEEK: письмо остаётся непрочитанным
    raw = next((d[1] for d in data if isinstance(d, tuple)), None)
    if not raw:
        return
    msg = email.message_from_bytes(raw)
    sender = parseaddr(mail.hdr(msg, "From"))[1].lower()
    if not sender or sender == me or SKIP_SENDERS.search(sender.rsplit("@", 1)[-1]):
        return
    key = f"{'in' if folder == 'INBOX' else 'sp'}{uid.decode()}"
    if con.execute("SELECT 1 FROM mail_replies WHERE key=?", (key,)).fetchone():
        return
    subject = mail.hdr(msg, "Subject")
    domain = sender.rsplit("@", 1)[-1]
    src = _alert_domain(con, domain) if alerts else ""
    if src == "suggested" or (src == "known" and ALERT_RE.search(subject)):
        _alert(con, msg, domain, subject, stats, calls)
        con.execute("INSERT OR REPLACE INTO mail_replies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, msg.get("Message-ID", ""), sender, subject, "", "alert", "", "", "", "seen", now_iso(), ""))
        con.commit()
        return
    body = _clean(mail.msg_text(msg))
    vac = _match(rows, msg, sender, subject, body)
    if not vac and (msg.get("List-Unsubscribe") or not JOB_RE.search(f"{subject}\n{body[:2000]}")):
        return   # рассылки и письма не про работу: без Claude
    if ACK_RE.search(subject):
        res = {"kind": "ack", "vacancy": f"v{vac['rowid']}" if vac else None}
    else:
        calls[0] += 1
        res = _classify(rows, vac, sender, subject, body)
    kind = res.get("kind") or "other"
    if kind == "not_job" or (kind == "ack" and not vac):
        return
    vid = str(res.get("vacancy") or (f"v{vac['rowid']}" if vac else "") or "")
    vrow = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (vid[1:],)).fetchone() if vid.startswith("v") else None
    con.execute("INSERT OR REPLACE INTO mail_replies VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, msg.get("Message-ID", ""), sender, subject, vrow["id"] if vrow else "", kind,
                 res.get("summary") or "", body, (res.get("answer") or "").strip(), "pending", now_iso(),
                 f"{msg.get('References', '')}".strip()))
    if vrow:
        ex = json.loads(vrow["extra"] or "{}")
        ex["mail_reply"] = {"kind": kind, "at": now_iso()}
        con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(ex, ensure_ascii=False), vrow["id"]))
    con.commit()
    stats[f"mail_{kind}"] = stats.get(f"mail_{kind}", 0) + 1
    what = f"{vrow['company']}, {vrow['title']}" if vrow else sender
    if kind == "ack":
        return
    if kind == "reject":
        con.execute("UPDATE mail_replies SET status='seen' WHERE key=?", (key,))
        con.commit()
        bot.send(tr("📭 Отказ по почте: {p0}", p0=bot._e(what[:120])))
        return
    row = con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone()
    text, buttons = card(row)
    bot.send(f"<b>{bot._e(what[:120])}</b>\n" + text, buttons)
    time.sleep(1)

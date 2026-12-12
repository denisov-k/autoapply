"""Telegram-бот: отчёты, очередь на подтверждение, кнопки, правка текста, команды /run /stats."""
from __future__ import annotations

import html
import json
import logging
import os
import re
import subprocess
import threading
import sys
import time

import httpx

from .i18n import N_, tr
from .core import ROOT, EMAIL_RE, apply_route, db, kv_get, kv_set, load_config, load_env, now_iso, set_env, set_status

log = logging.getLogger("aa.bot")


def _api(method: str, **params):
    token = os.environ["TG_BOT_TOKEN"]
    r = httpx.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=70)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"telegram {method}: {data}")
    return data["result"]


def chat_id() -> str | None:
    return os.environ.get("TG_CHAT_ID") or None


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
    cid = chat_id()
    if not cid:
        log.warning("TG_CHAT_ID не задан — напишите боту /start")
        return None
    params = {"chat_id": cid, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:   # тексты и подписи уже на языке пользователя: tr() при сборке сообщения (aa/i18n.py)
        params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
    try:
        return _api("sendMessage", **params)["message_id"]
    except Exception as e:  # noqa: BLE001
        log.error("send: %s", e)
        return None


def alert_once(key: str, text: str, hours: float = 6) -> None:
    """Громкое предупреждение владельцу, не чаще раза в `hours` часов на один key."""
    con = db()
    if time.time() - float(kv_get(con, f"alert:{key}", "0") or 0) < hours * 3600:
        return
    if send(text) is not None:
        kv_set(con, f"alert:{key}", str(time.time()))


def alert_clear(key: str) -> None:
    """Проблема ушла: следующее появление снова предупредит сразу."""
    con = db()
    if kv_get(con, f"alert:{key}", ""):
        kv_set(con, f"alert:{key}", "")


def send_photo(data: bytes, caption: str = "", html_caption: bool = False) -> int | None:
    token, cid = os.environ["TG_BOT_TOKEN"], chat_id()
    if not cid:
        return None
    params = {"chat_id": cid, "caption": caption[:1000]}
    if html_caption:
        params["parse_mode"] = "HTML"
    try:
        r = httpx.post(f"https://api.telegram.org/bot{token}/sendPhoto", data=params,
                       files={"photo": ("image.png", data)}, timeout=60)
        return r.json().get("result", {}).get("message_id")
    except Exception as e:  # noqa: BLE001
        log.error("send_photo: %s", e)
        return None


def _e(s) -> str:
    return html.escape(str(s or ""))


from .registry import TITLES as SOURCE_NAMES  # noqa: E402 — названия источников из реестра

def forms_howto() -> str:
    """Подсказка для форм в Chrome. AA_SSH в .env: ваша команда подключения к серверу (например ssh root@1.2.3.4)."""
    ssh = _e(os.environ.get("AA_SSH") or tr("ssh [ваш сервер]"))
    return (tr("Чтобы заполнить формы, напишите Claude на компьютере (в приложении Claude, нужен Claude in Chrome):\n<code>Заполни формы autoapply. Инструкция: {p0} cat /opt/autoapply/app/prompts/chrome_forms.md</code>\nClaude заполнит формы во вкладках Chrome. Что сервер не отправил сам, отправляете вы.", p0=ssh))


def vacancy_card(row) -> tuple[str, list]:
    b = json.loads(row["brain"] or "{}")
    sal = b.get("salary_text") or ""
    lines = [
        f"<b>{_e(b.get('title') or row['title'])}</b>",
        f"{_e(b.get('company') or row['company'])} · {SOURCE_NAMES.get(row['source'], row['source'])} · score {row['score']}",
    ]
    if sal:
        lines.append(f"💰 {_e(sal)}")
    lines.append(f"🧭 {_e(b.get('reason'))}")
    if b.get("uncovered"):
        lines.append(tr("⚠️ не покрыто: {p0}", p0=_e(', '.join(b['uncovered'][:4]))))
    if row["status_reason"]:
        lines.append(f"ℹ️ {_e(row['status_reason'])}")
    contact = b.get("contact") or row["contact"]
    extra = json.loads(row["extra"] or "{}")
    route = apply_route(row)
    lines.append(f"🔗 {_e(extra.get('post') or row['url'])}")
    if route == "dm":
        from .tg_dm import recruiter_username
        user = recruiter_username(f"{row['contact'] or ''} {b.get('contact') or ''}", extra.get("channel", ""))
        lines.append(tr("✈️ Отклик: написать в Telegram @{p0}", p0=_e(user)))
    elif route == "form":
        url = extra.get("apply_url") or row["url"]
        lines.append(tr("📝 Отклик: форма на сайте, в очереди для Chrome (/forms)"))
        if url != (extra.get("post") or row["url"]):
            lines.append(_e(url))
        if extra.get("platform_apply"):
            lines.append(tr("🏢 Отклик только на {p0}: их правила запрещают автоматический отклик, откройте ссылку и отправьте сами, письмо ниже.", p0=_e(extra['platform_apply'])))
        if extra.get("thin"):
            lines.append(tr("⚠️ Сайт не отдал описание боту: оценка только по названию, письмо общее. Проверьте вакансию по ссылке."))
    elif route == "hh":
        from .core import hh_link_id
        lines.append(tr("🤖 Отклик: бот сам откликнется на hh в рабочие часы (https://hh.ru/vacancy/{p0})", p0=hh_link_id(row)))
    elif route == "email":
        m = EMAIL_RE.search(f"{row['contact'] or ''} {b.get('contact') or ''}")
        lines.append(tr("📧 Отклик: письмо на {p0}", p0=_e(m.group(0) if m else contact)))
    elif route == "none":
        lines.append(tr("❓ Способ отклика в посте не найден, откройте пост") + (tr(" (контакты: {p0})", p0=_e(contact)) if contact else ""))
    lines.append(f"\n<pre>{_e(row['letter'])}</pre>")
    rid = row["rowid"]
    if row["source"] == "hh":
        buttons = [[(tr("✅ Откликнуться"), f"v:send:{rid}"), (tr("✏️ Править"), f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    else:
        buttons = [[(tr("✅ Отправил"), f"v:done:{rid}"), (tr("✏️ Править"), f"v:edit:{rid}"), ("⏭", f"v:skip:{rid}")]]
    return "\n".join(lines), buttons


def chat_card(row) -> tuple[str, list]:
    text = (tr("💬 <b>Чат hh: {p0}</b>\n{p1}\n\nЧерновик ответа:\n<pre>{p2}</pre>", p0=_e(row['vacancy']), p1=_e(row['question'])[-1500:], p2=_e(row['answer'])))
    key = f"{row['chat_id']}:{row['message_id']}"
    return text, [[(tr("✅ Отправить"), f"c:send:{key}"), (tr("✏️ Править"), f"c:edit:{key}"), ("⏭", f"c:skip:{key}")]]


# ------------------------------------------------------------------ меню очереди: одно сообщение, листается кнопками

# фильтр меню -> способы отклика (apply_route)
# подписи короткие: на телефоне в ряду из четырёх кнопок помещается около 8 знаков
MENU_FILTERS = {"a": (N_("Все"), None), "h": (N_("Чаты hh"), ()), "d": (N_("ЛС"), ("dm",)), "f": (N_("Формы"), ("form",)),
                "o": (N_("Иное"), ("email", "none"))}
MENU_TITLES = {"a": N_("все"), "h": N_("ответы работодателей на hh"), "d": N_("написать в личку"), "f": N_("формы на сайтах"),
               "o": N_("почта или способ не найден")}
FILTER_ROWS = (("a", "h"), ("d", "f", "o"))   # два ряда: пять кнопок в один ряд на телефоне не помещаются


def _chat_rows(con) -> list:
    """Ответы работодателей на hh, где что-то нужно от владельца: сначала «нужен ваш ответ», потом черновики."""
    return con.execute("SELECT rowid,* FROM chat_replies WHERE status IN ('alerted','pending') "
                       "ORDER BY status='alerted' DESC, created_at DESC").fetchall()


def _menu_items(con, flt: str) -> list:
    """Единая очередь: чаты hh (они срочнее) и вакансии. Элемент: ('c' | 'v', строка)."""
    chats = [("c", r) for r in _chat_rows(con)] if flt in ("a", "h") else []
    return chats + [("v", r) for r in _menu_rows(con, flt)]


def menu_chat_card(row) -> str:
    need = row["status"] == "alerted"
    q = row["question"] or ""
    lines = [tr("💬 <b>Ответ работодателя на hh</b> · {p0}", p0='нужен ваш ответ' if need else 'черновик на подтверждение'),
             f"<b>{_e(row['vacancy'])}</b>", "", f"<i>{_e(q[-900:].strip())}</i>", ""]
    links = list(dict.fromkeys(u.rstrip(".,)") for u in re.findall(r"https?://[^\s<>\"]+", q[-2500:])))
    tg = list(dict.fromkeys(re.findall(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{4,31}", q[-2500:])))
    if links:
        lines.append(tr("📝 Ссылки из сообщения: ") + " · ".join(_e(u) for u in links[:4]))
    if tg:
        lines.append(tr("✈️ Telegram из сообщения: ") + ", ".join(tg[:3]))
    lines.append(tr("🔗 <a href=\"https://hh.ru/applicant/negotiations\">Открыть отклики на hh</a>"))
    if row["answer"]:
        head = tr("Заготовка ответа (бот считает, что отвечать лучше вам):") if need else tr("Черновик ответа:")
        lines.append(f"\n{head}\n<pre>{_e(row['answer'])}</pre>")
    return "\n".join(lines)


def _menu_rows(con, flt: str) -> list:
    routes = MENU_FILTERS.get(flt, MENU_FILTERS["a"])[1]
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh' ORDER BY score DESC, rowid").fetchall()
    return [r for r in rows if routes is None or apply_route(r) in routes]


def menu_view(flt: str = "a", pos: int = 0, header: str = "") -> tuple[str, list]:
    """Текст и кнопки меню: одна вакансия из очереди + листание, фильтр по источнику, действия."""
    con = db()
    flt = flt if flt in MENU_FILTERS else "a"
    rows = _menu_items(con, flt)
    filters = [[(f"{tr(MENU_FILTERS[k][0])} {len(_menu_items(con, k))}", f"m:go:{k}:0") for k in line] for line in FILTER_ROWS]
    if not rows:
        return (header + tr("📥 <b>Очередь</b> · {p0}: пусто.", p0=tr(MENU_TITLES[flt]))).strip(), filters
    n = len(rows)
    pos = pos % n
    kind, row = rows[pos]
    nav = [("◀", f"m:go:{flt}:{pos - 1}"), (f"{pos + 1}/{n}", "noop"), ("▶", f"m:go:{flt}:{pos + 1}")]
    if kind == "c":   # ответ работодателя в чате hh
        text = tr("{p0}📥 <b>Очередь</b> · {p1} · {p2} из {p3}\n\n{p4}", p0=header, p1=tr(MENU_TITLES[flt]), p2=pos + 1, p3=n, p4=menu_chat_card(row))
        tail = f"c{row['rowid']}:{flt}:{pos}"
        first = (tr("✅ Отправить"), f"m:send:{tail}") if row["answer"] else (tr("✍️ Черновик"), f"m:draft:{tail}")
        from . import forms
        form = [[(tr("📝 Ответы на анкету"), f"m:form:{tail}")]] if forms.form_url(row["question"]) else []
        return text[:4090], [nav, *form, [first, (tr("✏️ Править"), f"m:edit:{tail}")],
                             [(tr("👌 Сделал сам"), f"m:done:{tail}"), (tr("⏭ Убрать"), f"m:skip:{tail}")], *filters]
    body, _ = vacancy_card(row)
    text = tr("{p0}📥 <b>Очередь</b> · {p1} · {p2} из {p3}\n\n{p4}", p0=header, p1=tr(MENU_TITLES[flt]), p2=pos + 1, p3=n, p4=body)
    if len(text) > 4000:  # письмо длинное: режем его, а не теги
        text = text[:3900].rsplit("<pre>", 1)[0] + tr("<i>письмо не поместилось, откройте /letter_%s</i>") % row["rowid"]
    tail = f"{row['rowid']}:{flt}:{pos}"
    buttons = [
        nav,
        [(tr("✅ Отправил"), f"m:done:{tail}"), (tr("✏️ Править"), f"m:edit:{tail}"), (tr("⏭ Убрать"), f"m:skip:{tail}")],
        *filters,
    ]
    route = apply_route(row)
    if route == "dm":  # есть рекрутёр: бот сам напишет ему с аккаунта владельца
        buttons.insert(1, [(tr("✈️ Написать рекрутёру"), f"m:dm:{tail}")])
    elif route == "email":  # в посте только почта: бот отправит письмо с резюме с ящика владельца
        from . import mail
        if mail.configured():
            buttons.insert(1, [(tr("📧 Отправить письмо"), f"m:mail:{tail}")])
    return text, buttons


def send_menu(header: str = "") -> int | None:
    text, buttons = menu_view("a", 0, header)
    return send(text, buttons)


def _menu_chat_action(con, action: str, rid: str) -> str:
    """Кнопки под ответом работодателя в очереди. Возвращает подпись для всплывающего уведомления."""
    row = con.execute("SELECT rowid,* FROM chat_replies WHERE rowid=?", (rid,)).fetchone()
    if not row or row["status"] not in ("alerted", "pending"):
        return tr("уже разобрано")
    where = (row["chat_id"], row["message_id"])

    def mark(status: str) -> None:
        con.execute("UPDATE chat_replies SET status=? WHERE chat_id=? AND message_id=?", (status,) + where)
        con.commit()

    if action == "skip":
        mark("skipped")
        return tr("⏭ убрано")
    if action == "done":
        mark("done")
        return tr("👌 отмечено: ответили сами")
    if action == "edit":
        kv_set(con, "await_edit", f"c:{row['chat_id']}:{row['message_id']}")
        return tr("✏️ пришлите новый текст ответа следующим сообщением")
    if action == "draft":
        from . import brain
        vac, _, comp = (row["vacancy"] or "").partition(" — ")
        try:
            res = brain.answer_chats([{"chat_id": row["chat_id"], "message_id": row["message_id"], "is_bot": False,
                                       "vacancy": vac, "company": comp, "history": row["question"]}])
        except Exception as e:  # noqa: BLE001
            return tr("❌ черновик не получился: {p0}", p0=e)[:190]
        answer = ((res or [{}])[0].get("answer") or "").strip()
        if not answer:
            return tr("❌ черновик не получился")
        con.execute("UPDATE chat_replies SET answer=? WHERE chat_id=? AND message_id=?", (answer,) + where)
        con.commit()
        return tr("✍️ черновик готов")
    if action == "send":
        if not row["answer"]:
            return tr("❌ нет текста ответа")
        from . import hh
        try:
            cid = row["chat_id"]
            hh.send_chat(hh.tool(), cid if str(cid).startswith("n") else int(cid), row["answer"])
        except Exception as e:  # noqa: BLE001
            return tr("❌ не отправилось: {p0}", p0=e)[:190]
        mark("sent")
        return tr("✅ ответ отправлен в чат hh")
    return ""


def form_view(rid: str, flt: str, pos: int, page: int = 0, fresh: bool = False) -> tuple[str, list]:
    """Черновик ответов на анкету от HR: страницы с вопросами и ответами. Отправляет форму владелец сам."""
    from . import forms
    con = db()
    row = con.execute("SELECT rowid,* FROM chat_replies WHERE rowid=?", (rid,)).fetchone()
    back = [(tr("↩️ К сообщению работодателя"), f"m:go:{flt}:{pos}")]
    if not row:
        return tr("Чат не найден."), [back]
    d = forms.draft(con, row, fresh)
    title = tr("📝 <b>Черновик анкеты</b> · {p0}", p0=_e(row['vacancy']))
    if d.get("error"):
        return f"{title}\n\n❌ {_e(d['error'])}" + (f"\n{_e(d['url'])}" if d.get("url") else ""), [back]
    pgs = forms.pages(d)
    page %= len(pgs)
    check = sum(1 for i in d["items"] if i["check"])
    head = tr("{p0}\nВопросов: {p1}, из них проверить: {p2} (помечены ⚠️)", p0=title, p1=len(d['items']), p2=check)
    if d.get("note") and page == 0:
        head += f"\n\n❗ {_e(d['note'])}"
    foot = tr("\n\n🔗 {p0}\nФорму отправляете вы. Правка: кнопка ниже, затем сообщение вида «7: новый ответ».", p0=_e(d['url']))
    tail = f"c{rid}:{flt}:{pos}"
    buttons = []
    if len(pgs) > 1:
        buttons.append([("◀", f"m:form:{tail}:{page - 1}"), (tr("стр. {p0}/{p1}", p0=page + 1, p1=len(pgs)), "noop"), ("▶", f"m:form:{tail}:{page + 1}")])
    buttons += [[(tr("✏️ Править ответ"), f"m:fedit:{tail}:{page}"), (tr("🔄 Заново"), f"m:fnew:{tail}")], back]
    return f"{head}\n\n{pgs[page]}{foot}", buttons


def _menu_edit(msg: dict, text: str, buttons: list) -> None:
    try:
        _api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text[:4096], parse_mode="HTML",
             disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in buttons]})
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e):
            log.warning("menu edit: %s", e)


def _menu_callback(cb: dict, action: str, key: str) -> None:
    msg = cb.get("message") or {}
    con = db()
    note = ""
    parts = key.split(":")
    if action in ("form", "fedit", "fnew"):   # черновик анкеты от HR
        from . import forms
        rid, flt, pos = parts[0][1:], parts[1], int(parts[2] or 0)
        page = int(parts[3]) if len(parts) > 3 and parts[3].lstrip("-").isdigit() else 0
        if action == "fedit":
            kv_set(con, "await_edit", f"f:{rid}")
            note = tr("✏️ Пришлите сообщение вида «7: новый ответ». Для вариантов: текст варианта, несколько через точку с запятой.")
        elif action == "fnew" or forms.get(con, rid) is None:
            note = tr("📝 Читаю анкету и пишу ответы, это около минуты.")
        try:
            _api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190], show_alert=bool(note))
        except Exception as e:  # noqa: BLE001
            log.warning("menu answer: %s", e)
        if msg:
            _menu_edit(msg, *form_view(rid, flt, pos, page, fresh=action == "fnew"))
        return
    if action == "go":
        flt, pos = parts[0], int(parts[1] or 0)
    elif parts[0].startswith("c"):   # ответ работодателя в чате hh
        flt, pos = parts[1], int(parts[2] or 0)
        note = _menu_chat_action(con, action, parts[0][1:])
    else:
        rid, flt, pos = parts[0], parts[1], int(parts[2] or 0)
        row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (rid,)).fetchone()
        if not row or row["status"] != "queued":
            note = tr("уже разобрано")
        elif action == "skip":
            set_status(con, row["id"], "skipped", "пропущено вручную")
            note = tr("⏭ пропущено")
        elif action == "done":
            set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
            note = tr("✅ отмечено как отправленное")
        elif action == "edit":
            kv_set(con, "await_edit", f"v:{rid}")
            note = tr("✏️ пришлите новый текст письма следующим сообщением")
        elif action == "dm":
            from . import tg_dm
            note = tg_dm.queue_dm(con, row)
            if note.startswith("✈️"):
                note += tr(". Сообщение уйдёт в рабочие часы (11-19 МСК), о доставке напишу.")
        elif action == "mail":
            from . import mail
            note = mail.queue(con, row)
            if note.startswith("📧"):
                note += tr(". Письмо с резюме уйдёт в течение 15 минут, об отправке напишу.")
    try:
        _api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190], show_alert=action in ("dm", "mail", "send"))
    except Exception as e:  # noqa: BLE001
        log.warning("menu answer: %s", e)
    if not msg:
        return
    text, buttons = menu_view(flt, pos)
    try:
        _api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=text[:4096], parse_mode="HTML",
             disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in buttons]})
    except Exception as e:  # noqa: BLE001
        if "not modified" not in str(e):
            log.warning("menu edit: %s", e)


# ------------------------------------------------------------------ маршрутизация: команды, ожидания ответа, кнопки
#
# COMMANDS: префикс команды -> обработчик (m, text, con). Порядок важен: длинные префиксы раньше (/profiles до /profile).
# AWAITS: вид ожидания ответа (первая часть kv await_edit «вид:ключ») -> Await(обработчик(m, key, text, con), ...).
# CALLBACKS: вид кнопки (первая часть callback_data «вид:действие:ключ») -> обработчик(cb, action, key, con) -> заметка.
# Новая команда, анкета или кнопка: функция и одна запись в таблице, без правки _handle_text/_handle_callback.

from dataclasses import dataclass  # noqa: E402
from typing import Callable  # noqa: E402

COMMANDS: list[tuple[str, Callable]] = []
CALLBACKS: dict[str, Callable] = {}


@dataclass
class Await:
    handle: Callable                         # (m, key, text, con) -> None
    secret: Callable = lambda key: False     # удалить сообщение пользователя из чата (пароли, ключи, коды)
    exclusive: bool = False                  # не отдавать текст в ответ на вопрос из формы, пока ждём это


AWAITS: dict[str, Await] = {}


def command(*prefixes: str):
    def deco(fn):
        for p in prefixes:
            COMMANDS.append((p, fn))
        COMMANDS.sort(key=lambda x: -len(x[0]))
        return fn
    return deco


def callback(kind: str):
    def deco(fn):
        CALLBACKS[kind] = fn
        return fn
    return deco


def awaiting(kind: str, secret: Callable = lambda key: False, exclusive: bool = False):
    def deco(fn):
        AWAITS[kind] = Await(fn, secret, exclusive)
        return fn
    return deco


def _delete_message(m: dict) -> None:
    try:
        _api("deleteMessage", chat_id=m["chat"]["id"], message_id=m["message_id"])
    except Exception:  # noqa: BLE001
        send(tr("Не смог удалить сообщение с секретом, удалите его сами."))


# ------------------------------------------------------------------ кнопки

@callback("m")
def _cb_menu(cb, action, key, con):
    _menu_callback(cb, action, key)
    return None   # меню отвечает само


@callback("v")
def _cb_vacancy(cb, action, key, con):
    row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone()
    if not row:
        return tr("не найдено")
    if action == "skip":
        set_status(con, row["id"], "skipped", "пропущено вручную")
        return tr("⏭ пропущено")
    if action == "done":
        set_status(con, row["id"], "done", "отправлено вручную", applied_at=now_iso())
        return tr("✅ отмечено как отправленное")
    if action == "edit":
        kv_set(con, "await_edit", f"v:{key}")
        return tr("✏️ пришлите новый текст письма следующим сообщением")
    if action == "send":
        from . import hh
        t = hh.tool()
        resumes = hh.resume_map(t, load_config())
        res = hh.apply(t, row["id"].split(":", 1)[1], resumes.get(row["resume_variant"] or "B"), row["letter"] or "")
        if res == "ok":
            set_status(con, row["id"], "applied", "отклик по кнопке", applied_at=now_iso())
            return tr("✅ отклик отправлен")
        return tr("🧪 у вакансии тест — откликнитесь по ссылке вручную") if res == "test" else f"❌ {res}"
    return ""


@callback("w")
def _cb_wizard(cb, action, key, con):   # мастер настройки, анкеты, профили (aa/setup_wizard.py)
    from . import setup_wizard
    return setup_wizard.on_button(action, key)


@callback("s")
def _cb_salary(cb, action, key, con):   # пороги зарплаты (aa/salary.py)
    from . import salary
    return salary.on_button(con, action)


@callback("e")
def _cb_mail(cb, action, key, con):   # ответ работодателю на почту (aa/inbox.py)
    from . import inbox
    con.execute(inbox.SCHEMA)
    row = con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone()
    if not row:
        return tr("не найдено")
    if action == "skip":
        con.execute("UPDATE mail_replies SET status='skipped' WHERE key=?", (key,))
        con.commit()
        return tr("⏭ пропущено")
    if action == "edit":
        kv_set(con, "await_edit", f"e:{key}")
        return tr("✏️ пришлите текст ответа следующим сообщением")
    if action == "send" and row["status"] != "sent":
        inbox.reply(row)
        con.execute("UPDATE mail_replies SET status='sent' WHERE key=?", (key,))
        con.commit()
        return tr("✅ ответ отправлен на {p0}", p0=row['from_addr'])
    return tr("уже отправлено")


@callback("c")
def _cb_chat(cb, action, key, con):   # ответ работодателю в чате hh
    chat_s, msg_s = key.split(":")
    where = (chat_s, msg_s)
    row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", where).fetchone()
    if not row:
        return tr("не найдено")
    if action == "skip":
        con.execute("UPDATE chat_replies SET status='skipped' WHERE chat_id=? AND message_id=?", where)
        con.commit()
        return tr("⏭ пропущено")
    if action == "edit":
        kv_set(con, "await_edit", f"c:{key}")
        return tr("✏️ пришлите новый текст ответа следующим сообщением")
    if action == "draft":
        from . import brain
        vac, _, comp = (row["vacancy"] or "").partition(" — ")
        res = brain.answer_chats([{"chat_id": int(chat_s), "message_id": int(msg_s), "is_bot": False,
                                   "vacancy": vac, "company": comp, "history": row["question"]}])
        answer = ((res or [{}])[0].get("answer") or "").strip()
        con.execute("UPDATE chat_replies SET answer=?, status='pending' WHERE chat_id=? AND message_id=?", (answer,) + where)
        con.commit()
        body, buttons = chat_card(con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?", where).fetchone())
        send(body, buttons)
        return tr("✍️ черновик готов")
    if action == "send":
        from . import hh
        hh.send_chat(hh.tool(), chat_s if str(chat_s).startswith("n") else int(chat_s), row["answer"])
        con.execute("UPDATE chat_replies SET status='sent' WHERE chat_id=? AND message_id=?", where)
        con.commit()
        return tr("✅ ответ отправлен в чат hh")
    return ""


def _handle_callback(cb: dict) -> None:
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    kind, action, key = (data.split(":", 2) + ["", ""])[:3]
    fn = CALLBACKS.get(kind)
    note = fn(cb, action, key, db()) if fn else ""
    if note is None:
        return
    try:
        _api("answerCallbackQuery", callback_query_id=cb["id"], text=note[:190])
        if note and msg and not note.startswith("✏️"):
            _api("editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                 reply_markup={"inline_keyboard": [[{"text": note[:60], "callback_data": "noop"}]]})
    except Exception as e:  # noqa: BLE001
        log.warning("callback reply: %s", e)


# ------------------------------------------------------------------ команды

@command("/run")
def _cmd_run(m, text, con):
    subprocess.Popen([sys.executable, str(ROOT / "run.py"), "run"], cwd=ROOT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    send(tr("🚀 Запускаю поиск и отклики. Отчёт придёт по завершении."))


@command("/queue", "/menu")
def _cmd_menu(m, text, con):
    send_menu()


@command("/forms")
def _cmd_forms(m, text, con):
    rows = _menu_rows(con, "f")
    q = ROOT / "work" / "forms_queue.json"
    n_hr = sum(1 for x in json.loads(q.read_text(encoding="utf-8")) if not x.get("done")) if q.exists() else 0
    if not rows and not n_hr:
        send(tr("Очередь форм пуста."))
        return
    lines = [tr("📝 <b>Очередь форм</b>: откликов через сайты {p0}, анкет от HR {p1}", p0=len(rows), p1=n_hr)]
    for r in rows[:15]:
        lines.append(f"• {r['score']} · <a href=\"{_e(r['url'])}\">{_e(r['title'][:60])}</a> — {_e(r['company'])} · /letter_{r['rowid']}")
    lines.append("\n" + forms_howto())
    send("\n".join(lines))


@command("/salary")
def _cmd_salary(m, text, con):
    # /salary: пороги сейчас и по рынку; /salary NL DE: страны поиска, сбор вакансий по ним и предложение
    from . import salary
    codes = [c.upper() for c in re.findall(r"\b[A-Za-z]{2}\b", text[7:])]
    if codes:
        send(tr("💰 Собираю вакансии с вилкой по {p0}, это пара минут.", p0=', '.join(codes)))
        threading.Thread(target=salary.set_countries, args=(load_config(), codes), daemon=True).start()
        return
    if (kv_get(con, "await_edit") or "").startswith("k:"):
        kv_set(con, "await_edit", "")
    txt = salary.propose(load_config(), con, force=True)
    if not kv_get(con, "salary_pending"):
        send(txt)


@command("/manual")
def _cmd_manual(m, text, con):
    rows = con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh' ORDER BY score DESC LIMIT 30").fetchall()
    if not rows:
        send(tr("Список пуст."))
        return
    lines = [tr("🌍 <b>Откликнуться вручную</b> (Telegram и сайты; письмо по ссылке /letter_N)")]
    for r in rows:
        lines.append(f"• {r['score']} · <a href=\"{_e(r['url'])}\">{_e(r['title'][:70])}</a> — {_e(r['company'])} · /letter_{r['rowid']}")
    send("\n".join(lines))


@command("/letter_")
def _cmd_letter(m, text, con):
    rid = text.split("_", 1)[1].split("@")[0]
    row = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (rid,)).fetchone()
    if row:
        body, buttons = vacancy_card(row)
        send(body, buttons)


@command("/claude", "/new")
def _cmd_claude(m, text, con):
    task = text.split(maxsplit=1)[1] if " " in text else ""
    new = text.startswith("/claude_new") or text.startswith("/new")
    if not task:
        send(tr("Напишите задачу: <code>/claude обнови список каналов</code>. Новый разговор — /claude_new &lt;задача&gt;."))
        return
    _start_claude(task, new)


@command("/stats")
def _cmd_stats(m, text, con):
    from .report import stats_text
    send(stats_text(con))


@command("/facts")
def _cmd_facts(m, text, con):
    from . import facts_wizard
    facts_wizard.start()


@command("/profiles")
def _cmd_profiles(m, text, con):
    from . import profiles
    cur, all_ = profiles.active(con), profiles.names()
    if cur not in all_:
        all_ = sorted(set(all_) | {cur})
    rows = [[(("✅ " if n == cur else "") + n, f"w:prs:{n}")] for n in all_]
    rows.append([(tr("➕ Новый профиль"), "w:prn:")])
    send(tr("👥 <b>Профили поиска</b>: у каждого свои критерии, факты, стиль писем и настройки поиска. Активный: <b>{p0}</b>. Нажмите на профиль, чтобы переключиться.", p0=_e(cur)), rows)


@command("/profile")
def _cmd_profile(m, text, con):
    from . import profile_wizard
    profile_wizard.start()


@command("/alerts")
def _cmd_alerts(m, text, con):
    from . import profile_wizard
    if "find" in text:
        threading.Thread(target=profile_wizard.suggest_alerts, daemon=True).start()
    else:
        send(profile_wizard.status())


@command("/setup")
def _cmd_setup(m, text, con):
    from . import setup_wizard
    if (kv_get(con, "await_edit") or "").startswith("w:"):
        kv_set(con, "await_edit", "")
    setup_wizard.start(force="all" in text)


START_TEXT = (N_("Бот autoapply подключён. Сюда приходят сводки, вакансии из Telegram и с сайтов, ответы HR на подтверждение. Команды: /queue (очередь вакансий, листается кнопками), /run, /stats, /forms, /profile (что ищем), /profiles (переключить профиль), /facts (о себе, из резюме), /alerts (рассылки вакансий), /lang (язык), /setup. Любое обычное сообщение уходит Claude на сервере (разговор продолжается), /new &lt;задача&gt; начинает новый разговор."))


@command("/lang")
def _cmd_lang(m, text, con):
    from . import i18n
    code = text[5:].strip()
    if code and i18n.set_lang(code, con):
        _lang_ready(code.lower()[:2])
        return
    rows, row = [], []
    for c, name in i18n.LANGS.items():
        row.append(((("✅ " if c == i18n.lang(con) else "") + name), f"l:{c}:"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    send(tr("🌐 Язык интерфейса бота (письма работодателям пишутся на языке вакансии):"), rows)


@callback("l")
def _cb_lang(cb, action, key, con):
    from . import i18n
    if not i18n.set_lang(action, con):
        return ""
    _lang_ready(action)
    return "✅ " + i18n.LANGS[action]


def _lang_ready(code: str) -> None:
    """Язык выбран. Если каталога ещё нет или он неполный, собрать его в фоне (один раз, дальше мгновенно)."""
    from . import i18n
    n = i18n.missing(code)
    if not n:
        send(tr("✅ Язык интерфейса: {p0}", p0=i18n.LANGS[code]))
        return
    send(tr("🌐 Готовлю перевод интерфейса: {p0} строк, это несколько минут. Пока сообщения будут по-русски.", p0=n))

    def job():
        done, failed = i18n.build(code)
        send(tr("✅ Интерфейс переведён: {p0}. Строк: {p1}{p2}.", p0=i18n.LANGS[code], p1=done,
                p2=tr(", не удалось {p0} (останутся по-русски)", p0=failed) if failed else ""))
    threading.Thread(target=job, daemon=True).start()


@command("/start")
def _cmd_start(m, text, con):
    from . import i18n, setup_wizard
    i18n.detect((m.get("from") or {}).get("language_code"), con)
    send(tr(START_TEXT))
    setup_wizard.start()


# ------------------------------------------------------------------ ожидания ответа

def _is_secret_step(key: str) -> bool:
    from . import setup_wizard
    return key in setup_wizard.SECRET_STEPS or key.startswith("key_")


@awaiting("w", secret=_is_secret_step, exclusive=True)
def _aw_wizard(m, key, text, con):   # мастер настройки и анкеты: пароли и ключи удаляются из чата, значения в .env
    from . import setup_wizard
    setup_wizard.on_text(key, text)


@awaiting("k", secret=lambda key: True, exclusive=True)
def _aw_adzuna_key(m, key, text, con):   # ключ Adzuna: сохранить в secrets/
    from . import salary
    err = salary.on_key(text)
    if err:
        kv_set(con, "await_edit", f"k:{key}")
        send(err)
        return
    countries = [c for c in salary.targets(load_config(), con) if c in salary.ADZUNA] or [
        c for c in key.split(",") if c in salary.ADZUNA]
    if not countries:
        send(tr("🔑 Ключ Adzuna сохранён. Страны поиска для Adzuna задаются так: /salary NL DE"))
        return
    send(tr("🔑 Ключ Adzuna сохранён. Собираю вакансии с вилкой по {p0}, это пара минут.", p0=', '.join(countries)))
    threading.Thread(target=salary.set_countries, args=(load_config(), countries), daemon=True).start()


@awaiting("f")
def _aw_form_answer(m, key, text, con):   # правка ответа в черновике анкеты: «7: новый ответ»
    mm = re.match(r"\s*№?\s*(\d+)\s*[:.)]\s*(.+)", text, re.S)
    if not mm:
        send(tr("Не похоже на правку анкеты, режим правки выключен. Формат: «7: новый ответ»."))
        return
    from . import forms
    kv_set(con, "await_edit", f"f:{key}")   # режим остаётся: можно прислать следующую правку
    send(forms.set_answer(con, key, int(mm.group(1)), mm.group(2))
         + tr(". Можно прислать следующую правку. Черновик целиком: /queue, чат, «Ответы на анкету»."))


@awaiting("s")
def _aw_salary(m, key, text, con):
    from . import salary
    send(salary.on_text(con, text))


@awaiting("v")
def _aw_letter(m, key, text, con):
    con.execute("UPDATE vacancies SET letter=? WHERE rowid=?", (text, key))
    con.commit()
    body, buttons = vacancy_card(con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (key,)).fetchone())
    send(tr("Текст обновлён:\n\n") + body, buttons)


@awaiting("e")
def _aw_mail(m, key, text, con):
    from . import inbox
    con.execute("UPDATE mail_replies SET answer=? WHERE key=?", (text, key))
    con.commit()
    body, buttons = inbox.card(con.execute("SELECT * FROM mail_replies WHERE key=?", (key,)).fetchone())
    send(tr("Текст обновлён:\n\n") + body, buttons)


@awaiting("c")
def _aw_chat(m, key, text, con):
    chat_s, msg_s = key.split(":")
    con.execute("UPDATE chat_replies SET answer=? WHERE chat_id=? AND message_id=?", (text, chat_s, msg_s))
    con.commit()
    body, buttons = chat_card(con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?",
                                          (chat_s, msg_s)).fetchone())
    send(tr("Текст обновлён:\n\n") + body, buttons)


# ------------------------------------------------------------------ входящее сообщение

def _handle_text(m: dict) -> None:
    """Порядок: файл → команда → ответ на вопрос из формы → капча → ожидаемый ответ → задача для Claude."""
    text = (m.get("text") or "").strip()
    con = db()
    if m.get("document"):   # файл: сейчас бот ждёт только резюме (/facts)
        if (kv_get(con, "await_edit") or "") == "w:fx_cv":
            from . import facts_wizard
            kv_set(con, "await_edit", "")
            facts_wizard.on_document(m)
        else:
            send(tr("Файлы бот принимает, когда ждёт резюме: /facts"))
        return
    for prefix, fn in COMMANDS:
        if text.startswith(prefix):
            fn(m, text, con)
            return
    pending = kv_get(con, "await_edit") or ""
    kind, _, key = pending.partition(":")
    spec = AWAITS.get(kind)
    if text and not text.startswith("/") and not (spec and spec.exclusive):
        from . import owner   # вопрос из формы на сайте: ответ реплаем или пока сервер ждёт
        note = owner.take_reply(con, (m.get("reply_to_message") or {}).get("message_id"), text)
        if note:
            send(note)
            return
    if kv_get(con, "await_captcha") == "1" and text and not text.startswith("/"):
        kv_set(con, "await_captcha", "")
        kv_set(con, "captcha_answer", text)
        send(tr("Принял, отправляю капчу."))
        return
    if spec:
        kv_set(con, "await_edit", "")
        if spec.secret(key):
            _delete_message(m)
        spec.handle(m, key, text, con)
        return
    if pending:
        kv_set(con, "await_edit", "")   # неизвестный вид ожидания: сбросить, чтобы не зависнуть
    if text and not text.startswith("/"):
        # обычное сообщение = задача для Claude на сервере (продолжаем текущий разговор)
        _start_claude(text, False)


_CLAUDE_LOCK = None


def _start_claude(task: str, new: bool) -> None:
    import threading
    global _CLAUDE_LOCK
    if _CLAUDE_LOCK is None:
        _CLAUDE_LOCK = threading.Lock()
    busy = _CLAUDE_LOCK.locked()
    threading.Thread(target=_claude_locked, args=(task, new), daemon=True).start()
    send(tr("⏳ Claude занят прошлой задачей, эта следующая в очереди.") if busy else tr("🧠 Взял, думаю..."))


def _claude_locked(task: str, new: bool) -> None:
    with _CLAUDE_LOCK:
        _claude_task(task, new)


def _claude_task(task: str, new: bool) -> None:
    """/claude <задача>: Claude Code в папке проекта, разговор продолжается (--continue), пока не /claude_new.
    Права — AA_CLAUDE_TOOLS из .env (на сервере полный набор, на ноутбуке по умолчанию только чтение)."""
    from . import llm
    r = llm.run(task, "owner_chat", timeout=60 * 60, cont=not new, check=False,
                tools=os.environ.get("AA_CLAUDE_TOOLS", "Read Grep Glob").split())
    out = (r.text if r.ok else tr("ошибка: {p0}", p0=r.error)).strip() or tr("(пустой ответ)")
    for i in range(0, min(len(out), 16000), 3900):
        send(_e(out[i:i + 3900]))


def process_updates(timeout: int = 0) -> int:
    """Забирает накопившиеся нажатия/сообщения. timeout>0 — long polling."""
    con = db()
    offset = int(kv_get(con, "tg_offset", "0") or 0)
    updates = _api("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])
    for u in updates:
        kv_set(con, "tg_offset", str(u["update_id"] + 1))
        m = u.get("message")
        cb = u.get("callback_query")
        sender = str(((m or cb or {}).get("from") or {}).get("id", ""))
        if not chat_id() and m and (m.get("text") or "").startswith("/start"):
            set_env("TG_CHAT_ID", str(m["chat"]["id"]))
            log.info("TG_CHAT_ID сохранён: %s", m["chat"]["id"])
        if sender != chat_id():
            continue  # чужие сообщения игнорируем
        try:
            if cb:
                _handle_callback(cb)
            elif m:
                _handle_text(m)
        except Exception as e:  # noqa: BLE001
            log.exception("update: %s", e)
            send(tr("❌ ошибка обработки: {p0}", p0=_e(e)))
    return len(updates)


def serve_forever() -> None:
    load_env()
    log.info("бот запущен")
    while True:
        try:
            process_updates(timeout=50)
        except Exception as e:  # noqa: BLE001
            log.warning("polling: %s", e)
            time.sleep(10)

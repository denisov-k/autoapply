"""Анкеты от HR (Google Forms): читаем вопросы, готовим черновик ответов для владельца.

Бот анкету не отправляет: черновик показывается в очереди, владелец правит его и сам отправляет форму.
"""
from __future__ import annotations

import html
import json
import logging
import re

from .core import kv_get, kv_set, now_iso
from .i18n import tr

log = logging.getLogger("aa.forms")
FORM_RE = re.compile(r"https?://(?:docs\.google\.com/forms|forms\.gle)/[^\s<>\"]+")
KINDS = {0: "text", 1: "para", 2: "choice", 3: "choice", 4: "multi", 5: "choice", 9: "text", 10: "text"}
PAGE = 3300   # знаков на страницу черновика: сообщение Telegram вмещает 4096 вместе с разметкой


def form_url(text: str) -> str:
    """Последняя ссылка на Google-форму в переписке (HR может прислать её повторно)."""
    found = FORM_RE.findall(text or "")
    return found[-1].rstrip(".,)") if found else ""


def fetch(url: str) -> dict | None:
    """Вопросы формы. None, если форма требует входа в Google или не открылась."""
    from .boards import _client
    with _client() as c:
        r = c.get(url, follow_redirects=True)
    m = re.search(r"FB_PUBLIC_LOAD_DATA_\s*=\s*(.*?);\s*</script>", r.text, re.S)
    if r.status_code != 200 or not m:
        return None
    data = json.loads(m.group(1))
    items, section, n = [], "", 0
    for it in data[1][1] or []:
        title = (it[1] or "").strip()
        hint = (it[2] or "").strip() if len(it) > 2 else ""
        typ = it[3] if len(it) > 3 else None
        if typ in (6, 8):   # заголовок раздела
            section = title
            continue
        field = it[4][0] if len(it) > 4 and it[4] else None
        kind = KINDS.get(typ, "other")   # загрузка файла, сетки и прочее бот не заполняет
        n += 1
        items.append({"n": n, "kind": kind, "title": title, "hint": hint, "section": section,
                      "options": [o[0] for o in (field[1] or []) if o and o[0]] if field else [],
                      "required": bool(field[2]) if field and len(field) > 2 else False})
    return {"url": str(r.url), "title": data[1][8] or "", "desc": (data[1][0] or "").strip(), "items": items}


def _key(rid) -> str:
    return f"form_draft:{rid}"


def get(con, rid) -> dict | None:
    raw = kv_get(con, _key(rid), "")
    return json.loads(raw) if raw else None


def draft(con, row, fresh: bool = False) -> dict:
    """Черновик ответов на анкету из переписки row (строка chat_replies с rowid). Хранится в kv.
    Возвращает {"error": ...}, если анкету прочитать нельзя."""
    rid = row["rowid"]
    old = None if fresh else get(con, rid)
    if old:
        return old
    url = form_url(row["question"])
    if not url:
        return {"error": tr("в сообщении нет ссылки на Google-форму")}
    try:
        form = fetch(url)
    except Exception as e:  # noqa: BLE001
        return {"error": tr("анкета не открылась: {p0}", p0=type(e).__name__), "url": url}
    if not form or not form["items"]:
        return {"error": tr("анкета требует входа в Google, бот её прочитать не может. Заполните в Chrome."), "url": url}
    from . import brain
    ask = [{k: i[k] for k in ("n", "kind", "title", "hint", "section", "options", "required")} for i in form["items"]]
    prompt = (
        f"{brain._profile()}\n\n===== Вакансия =====\n{row['vacancy']}\n\n===== Переписка с работодателем =====\n"
        f"{(row['question'] or '')[-2500:]}\n\n===== Анкета =====\n{form['title']}\n{form['desc']}\n\n"
        f"Вопросы (JSON):\n{json.dumps(ask, ensure_ascii=False, indent=1)}\n\n"
        "Подготовь черновик ответов кандидата на эту анкету. Кандидат сам проверит и отправит форму.\n"
        "Правила:\n"
        "- Опыт, проекты, цифры, компании, ссылки: ТОЛЬКО из facts.md. Ничего не выдумывать, ничего из «Не разглашать».\n"
        "- Телефон, почта, логин Telegram, ссылка на резюме: их нет в facts.md. Ответ пустой, check=true, "
        "why=«впишите сами». Имя, возраст, город бери из facts.md.\n"
        "- Вопросы про план, предложение, подход (что бы вы сделали): это мнение, а не факт о прошлом. Напиши конкретный "
        "реалистичный вариант от первого лица, без выдуманного прошлого опыта, check=true.\n"
        "- Бюджеты и оценки стоимости: не выдумывай цифры с потолка. Если есть вариант вроде «не могу оценить без аудита», "
        "выбери его; в текстовом ответе дай структуру расчёта с явными допущениями. check=true.\n"
        "- Зарплата: по criteria.md, раздел «Зарплата в ответах». Если варианты анкеты ниже порога, выбери верхний и "
        "скажи об этом в note.\n"
        "- kind=choice: ответ ровно один из options, дословно. kind=multi: массив из options, дословно. "
        "kind=other: ответ пустой, check=true.\n"
        "- Формат работы, офис, переезд: строго по criteria.md и facts.md, даже если это снижает шансы.\n"
        "- Текстовые ответы живым языком от первого лица, без длинных тире, стрелок и кавычек-ёлочек. "
        "kind=text: одна строка. kind=para: до 600 знаков.\n"
        "- check=true ставь везде, где кандидату стоит перечитать ответ; why: одна короткая фраза, что проверить.\n"
        "- note: 1-3 предложения владельцу, если анкета показывает несовпадение с criteria.md "
        "(офис, город, зарплата ниже порога) или что-то важное. Иначе пустая строка.\n\n"
        "Ответь только JSON без пояснений:\n"
        '{"note": "", "answers": [{"n": 1, "answer": "текст или массив вариантов", "check": false, "why": ""}]}')
    try:
        res = brain._humanize(brain._extract_json(brain._claude(prompt, "form_draft", timeout=600)))
    except Exception as e:  # noqa: BLE001
        return {"error": tr("черновик не получился: {p0}: {p1}", p0=type(e).__name__, p1=e)[:200], "url": url}
    by = {a.get("n"): a for a in (res.get("answers") or []) if isinstance(a, dict)}
    for i in form["items"]:
        a = by.get(i["n"]) or {}
        ans = a.get("answer", "")
        if i["kind"] == "multi":
            ans = [x for x in (ans if isinstance(ans, list) else [ans]) if x in i["options"]]
        elif isinstance(ans, list):
            ans = ", ".join(str(x) for x in ans)
        if i["kind"] == "choice" and ans not in i["options"]:
            ans = ""
        i["answer"] = ans
        i["check"] = bool(a.get("check")) or not ans
        i["why"] = (a.get("why") or "").strip() or ("ответа нет, заполните сами" if not ans else "")
    form["note"] = (res.get("note") or "").strip()
    form["at"] = now_iso()
    kv_set(con, _key(rid), json.dumps(form, ensure_ascii=False))
    return form


def set_answer(con, rid, n: int, text: str) -> str:
    """Правка владельца: «N: новый ответ». Возвращает подпись результата."""
    d = get(con, rid)
    item = next((i for i in (d or {}).get("items", []) if i["n"] == n), None)
    if not item:
        return tr("❌ вопроса №{p0} в анкете нет", p0=n)
    text = text.strip()
    if item["kind"] == "multi":
        want = [x.strip() for x in re.split(r"[;\n]", text) if x.strip()]
        picked = [o for o in item["options"] if any(w.lower() == o.lower() or w.lower() in o.lower() for w in want)]
        if not picked:
            return tr("❌ не нашёл таких вариантов. Перечислите варианты через точку с запятой.")
        item["answer"] = picked
    elif item["kind"] == "choice":
        picked = [o for o in item["options"] if text.lower() == o.lower()] or [o for o in item["options"] if text.lower() in o.lower()]
        if len(picked) != 1:
            return tr("❌ не понял, какой вариант. Пришлите его текст точнее.")
        item["answer"] = picked[0]
    else:
        item["answer"] = text
    item["check"], item["why"] = False, ""
    kv_set(con, _key(rid), json.dumps(d, ensure_ascii=False))
    return tr("✅ ответ №{p0} обновлён", p0=n)


def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


def pages(d: dict) -> list[str]:
    """Черновик, разбитый на страницы для одного сообщения Telegram (HTML)."""
    blocks, section = [], None
    for i in d["items"]:
        head = ""
        if i["section"] != section:
            section = i["section"]
            head = f"<b>— {_e(section)} —</b>\n" if section else ""
        ans = i["answer"]
        if isinstance(ans, list):
            body = "\n".join(f"☑ {_e(x)}" for x in ans)
        else:
            body = ("◉ " if i["kind"] == "choice" and ans else "") + _e(ans)
        flag = f"\n⚠️ <i>{_e(i['why'] or 'проверьте')}</i>" if i["check"] else ""
        blocks.append(f"{head}<b>№{i['n']}</b> {_e(i['title'])[:300]}\n{body or '…'}{flag}")
    out, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) > PAGE:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b[:PAGE]
    if cur:
        out.append(cur)
    return out or [tr("в анкете нет вопросов")]

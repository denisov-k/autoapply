"""hh.ru / hh.kz через hh-applicant-tool (сессия официального Android-приложения)."""
from __future__ import annotations

import os

import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator

from hh_applicant_tool.api.errors import ApiError, LimitExceeded
from hh_applicant_tool.tool import HHApplicantTool

from .core import SECRETS, Vacancy, strip_html
from .i18n import tr

log = logging.getLogger("aa.hh")
HH_CONFIG = SECRETS / "hh"


class HHAuthError(RuntimeError):
    pass


def tool() -> HHApplicantTool:
    HH_CONFIG.mkdir(parents=True, exist_ok=True)
    t = HHApplicantTool(config_dir=HH_CONFIG, api_delay=0.6)
    if os.name != "nt":   # на сервере нет окна для капчи: картинка уходит владельцу в бот, ответ ждём оттуда
        t._solve_captcha = _captcha_via_bot
    return t


class CaptchaSkipped(RuntimeError):
    pass


_CAPTCHA_SKIPPED = False   # одна капча без ответа: до конца прогона hh не трогаем


def _captcha_via_bot(image_data: bytes) -> str:
    """Капчу решает владелец: бот присылает картинку, он отвечает текстом. 10 минут нет ответа: пропускаем."""
    import time
    from . import bot
    from .core import db, kv_get, kv_set
    global _CAPTCHA_SKIPPED
    if _CAPTCHA_SKIPPED:
        raise CaptchaSkipped("капча hh без ответа")
    con = db()
    kv_set(con, "captcha_answer", "")
    kv_set(con, "await_captcha", "1")
    bot.send_photo(image_data, tr("🔐 hh просит капчу для отклика. Пришлите текст с картинки ответом (10 минут)."))
    deadline = time.time() + 600
    while time.time() < deadline:
        time.sleep(3)
        ans = (kv_get(db(), "captcha_answer") or "").strip()
        if ans:
            kv_set(con, "captcha_answer", "")
            return ans
    kv_set(con, "await_captcha", "")
    _CAPTCHA_SKIPPED = True
    bot.send(tr("⌛ Капча без ответа, отклики на hh в этом прогоне пропущены, попробую в следующем."))
    raise CaptchaSkipped("капча hh без ответа")


def is_logged_in(t: HHApplicantTool) -> bool:
    try:
        t.api_client.get("/me")
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("hh: не авторизованы: %s", e)
        return False


# ------------------------------------------------------------------ резюме

def resume_map(t: HHApplicantTool, cfg: dict) -> dict[str, str]:
    """Сопоставляет варианты A/B/C с id резюме на hh."""
    hh = cfg["hh"]
    explicit = {k: hh.get(f"resume_{k.lower()}") for k in "ABC"}
    resumes = t.get_resumes()
    by_variant: dict[str, str] = {}
    for r in resumes:
        title = (r.get("title") or "").lower()
        if any(w in title for w in ("head", "cto", "руковод", "директор")):
            by_variant.setdefault("A", r["id"])
        elif any(w in title for w in ("lead", "лид")):
            by_variant.setdefault("B", r["id"])
        else:
            by_variant.setdefault("C", r["id"])
    fallback = resumes[0]["id"] if resumes else ""
    out = {}
    for k in "ABC":
        out[k] = explicit[k] or by_variant.get(k) or by_variant.get("B") or by_variant.get("A") or fallback
    return out


# ------------------------------------------------------------------ поиск

def _salary(item: dict) -> tuple[float | None, float | None, str | None]:
    s = item.get("salary_range") or item.get("salary") or {}
    if not s:
        return None, None, None
    return s.get("from"), s.get("to"), s.get("currency")


def search(t: HHApplicantTool, cfg: dict) -> Iterator[dict]:
    hh = cfg["hh"]
    date_from = (datetime.now(timezone.utc) - timedelta(days=cfg["limits"]["lookback_days"])).strftime("%Y-%m-%dT%H:%M:%S%z")
    seen: set[str] = set()
    for q in hh["queries"]:
        for page in range(hh.get("pages", 2)):
            params = {
                "text": q,
                "search_field": "name",
                "per_page": hh.get("per_page", 50),
                "page": page,
                "order_by": "publication_time",
                "date_from": date_from,
            }
            if hh.get("work_format"):
                params["work_format"] = hh["work_format"]
            try:
                res = t.api_client.get("/vacancies", params)
            except LimitExceeded:
                raise
            except ApiError as e:
                log.warning("hh search %r p%d: %s", q, page, e)
                break
            items = res.get("items") or []
            for it in items:
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                yield it
            if page >= (res.get("pages") or 1) - 1:
                break
    # Отдельный проход по второму региону (hh.kz_area + kz_queries в config.toml), если он задан
    kz = hh.get("kz_queries") or []
    for q in kz:
        for page in range(hh.get("pages", 2)):
            params = {"text": q, "search_field": "name", "per_page": hh.get("per_page", 50), "page": page,
                      "order_by": "publication_time", "date_from": date_from, "area": hh.get("kz_area", 40)}
            try:
                res = t.api_client.get("/vacancies", params)
            except LimitExceeded:
                raise
            except ApiError as e:
                log.warning("hh kz search %r p%d: %s", q, page, e)
                break
            for it in res.get("items") or []:
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                yield it
            if page >= (res.get("pages") or 1) - 1:
                break


def touch_resumes(t: HHApplicantTool) -> int:
    """Поднять опубликованные резюме в поиске hh (раз в 4 часа: чаще hh не даёт). Это входящий поток:
    рекрутеры видят резюме выше. Возвращает, сколько подняли."""
    from .core import db, kv_get, kv_set
    con = db()
    last = float(kv_get(con, "resume_touch_at", "0") or 0)
    if time.time() - last < 4 * 3600 + 60:
        return 0
    n = 0
    for r in t.get_resumes():
        if (r.get("status") or {}).get("id") != "published":
            continue
        try:
            t.api_client.post(f"/resumes/{r['id']}/publish", {})
            n += 1
        except ApiError as e:
            log.info("hh: поднять резюме %s: %s", r.get("title"), e)
    kv_set(con, "resume_touch_at", str(time.time()))
    return n


def to_vacancy(item: dict) -> Vacancy:
    sf, st, cur = _salary(item)
    area = (item.get("area") or {}).get("name", "")
    formats = [w.get("id") for w in (item.get("work_format") or [])]
    return Vacancy(
        id=f"hh:{item['id']}",
        source="hh",
        url=item.get("alternate_url") or f"https://hh.ru/vacancy/{item['id']}",
        title=item.get("name", ""),
        company=(item.get("employer") or {}).get("name", ""),
        salary_from=sf, salary_to=st, currency=cur,
        location=area,
        remote=("REMOTE" in formats) if formats else None,
        description=strip_html(((item.get("snippet") or {}).get("requirement") or "") + "\n"
                               + ((item.get("snippet") or {}).get("responsibility") or "")),
        posted_at=item.get("published_at", ""),
        extra={"hh_id": item["id"], "relations": item.get("relations") or []},
    )


def details(t: HHApplicantTool, hh_id: str) -> dict:
    return t.api_client.get(f"/vacancies/{hh_id}")


def enrich(t: HHApplicantTool, v: Vacancy) -> Vacancy:
    d = details(t, v.extra["hh_id"])
    skills = ", ".join(s["name"] for s in d.get("key_skills") or [])
    v.description = strip_html(d.get("description"))[:6000] + (f"\nКлючевые навыки: {skills}" if skills else "")
    sf, st, cur = _salary(d)
    v.salary_from, v.salary_to, v.currency = sf or v.salary_from, st or v.salary_to, cur or v.currency
    v.extra.update({
        "has_test": bool(d.get("has_test")),
        "letter_required": bool(d.get("response_letter_required")),
        "relations": d.get("relations") or [],
        "experience": (d.get("experience") or {}).get("name"),
        "archived": bool(d.get("archived")),
    })
    return v


# ------------------------------------------------------------------ отклик

def apply(t: HHApplicantTool, hh_id: str, resume_id: str, letter: str) -> str:
    """Возвращает 'ok' | 'test' | 'already' | 'limit' | 'error:<текст>'."""
    try:
        res = t.api_client.post(
            "/negotiations",
            {"resume_id": resume_id, "vacancy_id": hh_id, "message": letter},
            delay=random.uniform(4, 9),
        )
    except (LimitExceeded, CaptchaSkipped):
        return "limit"   # капча без ответа: дальше в этом прогоне на hh не откликаемся
    except ApiError as e:
        msg = str(e)
        if "test" in msg.lower():
            return "test"
        if "already_applied" in msg or "already" in msg.lower():
            return "already"
        if "limit" in msg.lower():
            return "limit"
        return f"error:{msg[:300]}"
    if res not in ({}, None):
        return f"error:unexpected {str(res)[:200]}"
    return "ok"


# ------------------------------------------------------------------ статусы откликов

def negotiations(t: HHApplicantTool) -> Iterator[dict]:
    for page in range(20):
        r = t.api_client.get("/negotiations", page=page, per_page=100, status="all")
        items = r.get("items") or []
        yield from items
        if page + 1 >= (r.get("pages") or 0):
            return


# ------------------------------------------------------------------ чаты (вопросы HR-бота)

def chat_ops(t: HHApplicantTool):
    """Операция reply-chats из hh-applicant-tool, используем её низкоуровневые методы."""
    from hh_applicant_tool.operations.reply_chats import Operation

    op = Operation()
    op.tool = t
    op.resume_id = None
    op.dry_run = False
    op._viewed_messages = set()
    return op


def pending_chats(t: HHApplicantTool, max_pages: int = 3) -> list[dict]:
    """С 11.11.2026 веб-чаты hh отвечают 403, поэтому читаем переписки через официальный API (negotiations).
    Веб-вариант оставлен запасным."""
    try:
        return pending_chats_api(t)
    except Exception as e:  # noqa: BLE001
        log.warning("чаты через API не прочитались: %s, пробую веб", e)
        return pending_chats_web(t, max_pages)


_STD_REPLY = re.compile(r"к сожалению|не готовы пригласить|рассмотрим ваше резюме|изучим|изучаем ваше|свяжемся|получили ваш|"
                        r"ознакомиться с вашим|работа ии-помощника завершена|передали (их |ваши )?(ответы )?работодател|"
                        r"закрыли (эту |данную )?(позицию|вакансию)|(позиция|вакансия) (уже )?закрыт|"
                        r"выбрали (другого|другую) кандидат|не можем предложить вам", re.I)


def pending_chats_api(t: HHApplicantTool, days: int = 30) -> list[dict]:
    """Переписки, где последнее сообщение от работодателя и оно требует ответа. chat_id = "n<id переговоров>"."""
    from .core import db, kv_get, kv_set
    con = db()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    out = []
    for n in negotiations(t):
        upd = n.get("updated_at") or ""
        if upd and upd[:19] < since[:19]:
            continue
        if (n.get("state") or {}).get("id") == "discard":
            continue
        key = f"neg_seen:{n['id']}"
        if kv_get(con, key) == upd:
            continue   # с прошлой проверки ничего не изменилось
        try:
            ms = t.api_client.get(f"/negotiations/{n['id']}/messages").get("items") or []
        except Exception as e:  # noqa: BLE001
            log.warning("negotiation %s: %s", n["id"], e)
            continue
        if not ms:
            kv_set(con, key, upd)
            continue
        ms.sort(key=lambda m: m.get("created_at") or "")
        last = ms[-1]
        text = last.get("text") or ""
        if ((last.get("author") or {}).get("participant_type") != "employer"
                or not text.strip() or (_STD_REPLY.search(text) and "?" not in text)):
            kv_set(con, key, upd)   # отвечать не нужно: до следующего изменения не перечитываем
            continue
        lines, prev = [], None
        for m in ms[-14:]:
            tx = (m.get("text") or "").strip()
            if not tx or tx == prev:   # пустое: отклик без письма
                continue   # hh-помощник повторяет вопрос каждый день
            prev = tx
            who = "Я" if (m.get("author") or {}).get("participant_type") == "applicant" else "Работодатель"
            lines.append(f"{who}: {tx}")
        v = n.get("vacancy") or {}
        out.append({
            "chat_id": f"n{n['id']}",
            "message_id": last.get("id") or last.get("created_at"),
            "is_bot": any("подготовил несколько вопросов" in ln for ln in lines),
            "vacancy": v.get("name", ""),
            "company": (v.get("employer") or {}).get("name", ""),
            "state": (n.get("state") or {}).get("id"),
            "history": "\n".join(lines),
        })
        time.sleep(random.uniform(0.5, 1.2))
    return out


def pending_chats_web(t: HHApplicantTool, max_pages: int = 3) -> list[dict]:
    """Чаты, где последнее сообщение не наше и в нём есть вопрос/просьба."""
    op = chat_ops(t)
    out = []
    for chat in op.get_processing_chats(max_pages):
        if chat.last_is_mine or chat.applicant_state == "DISCARD":
            continue
        text = chat.last_message_text or ""
        if not text.strip():
            continue
        try:
            history = op.get_open_chat_messages(chat.chat_id)
        except Exception as e:  # noqa: BLE001
            log.warning("chat %s: %s", chat.chat_id, e)
            continue
        if history is None:  # писать нельзя
            continue
        lines = []
        for m in history[-12:]:
            who = "Я" if str(m.get("participantId")) == chat.current_participant_id else (
                "HR-бот" if (m.get("participantDisplay") or {}).get("isBot") else "Работодатель")
            lines.append(f"{who}: {m.get('text') or ''}")
        out.append({
            "chat_id": chat.chat_id,
            "message_id": chat.last_message_id,
            "is_bot": chat.last_is_bot,
            "vacancy": (chat.vacancy or {}).get("name", ""),
            "company": ((chat.vacancy or {}).get("company") or {}).get("visibleName", ""),
            "state": chat.applicant_state,
            "history": "\n".join(lines),
        })
        time.sleep(random.uniform(1, 2))
    return out


def send_chat(t: HHApplicantTool, chat_id, text: str) -> None:
    if str(chat_id).startswith("n"):   # переписка через API (с 11.11.2026)
        t.api_client.post(f"/negotiations/{str(chat_id)[1:]}/messages", {"message": text})
        return
    op = chat_ops(t)
    op.send_chat_message(chat_id, text, refer_url=op.chat_referer(chat_id))


# ------------------------------------------------------------------ отклик с тестом

def get_test(t: HHApplicantTool, vacancy_id: str, resume_id: str, letter: str) -> tuple[dict, list[dict], str]:
    """Загружает тест вакансии. Возвращает (payload без ответов, вопросы, referer)."""
    url = f"{t.base_url}/applicant/vacancy_response?vacancyId={vacancy_id}&startedWithQuestion=false&hhtmFrom=vacancy"
    tests = (t.get_initial_state(url) or {}).get("vacancyTests") or {}
    data = tests.get(str(vacancy_id))
    if not data:
        raise RuntimeError("тест не найден на странице отклика")
    payload = {
        "_xsrf": t.xsrf_token, "uidPk": data["uidPk"], "guid": data["guid"], "startTime": data["startTime"],
        "testRequired": data["required"], "vacancy_id": vacancy_id, "resume_hash": resume_id,
        "ignore_postponed": "true", "incomplete": "false", "mark_applicant_visible_in_vacancy_country": "false",
        "country_ids": "[]", "lux": "true", "withoutTest": "no", "letter": letter,
    }
    questions = []
    for task in data["tasks"]:
        sols = task.get("candidateSolutions") or []
        questions.append({
            "task_id": str(task["id"]),
            "question": strip_html(task.get("description") or ""),
            "options": [{"id": str(s["id"]), "text": strip_html(s.get("text") or "")} for s in sols],
        })
    return payload, questions, url


def submit_test(t: HHApplicantTool, payload: dict, questions: list[dict], answers: dict, referer: str) -> str:
    for q in questions:
        a = str(answers.get(q["task_id"], "")).strip()
        if q["options"]:
            ids = [o["id"] for o in q["options"]]
            payload[f"task_{q['task_id']}"] = a if a in ids else ids[len(ids) // 2]
        else:
            payload[f"task_{q['task_id']}_text"] = a or "Готов обсудить на созвоне."
    res = t.xhr_request("POST", "/applicant/vacancy_response/popup", data=payload, referer_url=referer,
                        additional_headers={"X-Hhtmfrom": "vacancy", "X-Hhtmsource": "vacancy_response"})
    if str(res.get("success")).lower() == "true":
        return "ok"
    if res.get("error") == "negotiations-limit-exceeded":
        return "limit"
    return f"error:{str(res)[:200]}"


def chat_link(t: HHApplicantTool, chat_id) -> str:
    if str(chat_id).startswith("n"):
        return "https://hh.ru/applicant/negotiations"
    try:
        return chat_ops(t).chat_referer(chat_id)
    except Exception:  # noqa: BLE001
        return "https://hh.ru/applicant/negotiations"


def find_copy(t: HHApplicantTool, company: str, title: str) -> dict | None:
    """Ищет ту же вакансию на hh по компании и названию (для вакансий из Telegram/Хабра)."""
    import difflib
    if not company or len(company) < 2:
        return None
    try:
        res = t.api_client.get("/vacancies", {"text": f"{company} {title}"[:200], "per_page": 20, "order_by": "relevance"})
    except Exception:  # noqa: BLE001
        return None
    best, best_score = None, 0.0
    for it in res.get("items") or []:
        emp = ((it.get("employer") or {}).get("name") or "").lower()
        c = company.lower()
        if not (c in emp or emp in c or difflib.SequenceMatcher(None, c, emp).ratio() > 0.75):
            continue
        s = difflib.SequenceMatcher(None, title.lower(), (it.get("name") or "").lower()).ratio()
        if s > best_score:
            best, best_score = it, s
    return best if best_score >= 0.45 else None

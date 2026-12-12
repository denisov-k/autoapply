"""autoapply — точка входа.

  python run.py run [--dry-run] [--only hh,tg,...]   полный цикл: сбор → ИИ → отклики → чаты → отчёт
  python run.py collect [--only ...]                 только сбор (проверка источников)
  python run.py bot                                  бот: кнопки и команды (держать запущенным)
  python run.py stats                                статистика в консоль
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
import time

try:  # консоль Windows (cp1251) падает на эмодзи в сводке
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aa import bot, brain, filters  # noqa: E402
from aa.i18n import N_, tr  # noqa: E402
from aa.core import (ROOT, Vacancy, apply_route, db, hh_link_id, in_work_hours, load_config, load_env, log_incident, now_iso,  # noqa: E402
                     set_status, setup_logging, upsert_vacancy)
from aa.report import incidents_text, stats_text  # noqa: E402

log = setup_logging()
LOCK = ROOT / "work" / "run.lock"


def _pid_alive(pid: str) -> bool:
    """Lock от упавшего процесса (обрыв сети, сон ноутбука) не должен блокировать следующие прогоны."""
    try:
        pid_i = int(pid)
    except ValueError:
        return False
    if os.name == "nt":
        import subprocess
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid_i}", "/NH"], capture_output=True, text=True, errors="replace").stdout
        return str(pid_i) in out
    try:
        os.kill(pid_i, 0)
        return True
    except OSError:
        return False
from aa.registry import NAMES as ALL_SOURCES  # noqa: E402 — порядок сбора из реестра источников


def row_to_vac(r) -> Vacancy:
    return Vacancy(id=r["id"], source=r["source"], url=r["url"], title=r["title"], company=r["company"] or "",
                   salary_from=r["salary_from"], salary_to=r["salary_to"], currency=r["currency"],
                   salary_period=r["salary_period"] or "month", location=r["location"] or "",
                   remote=None if r["remote"] is None else bool(r["remote"]), description=r["description"] or "",
                   posted_at=r["posted_at"] or "", contact=r["contact"] or "", extra=json.loads(r["extra"] or "{}"))


# ---------------------------------------------------------------- 1. сбор

def collect(cfg: dict, sources: list[str], stats: dict, errors: list[str], hh_tool) -> None:
    """Сбор по реестру источников (aa/registry.py)."""
    from aa import registry
    from aa import sources as by_country
    con = db()
    b = dict(cfg["boards"])
    for src in by_country.auto(cfg, con):   # источники по стране пользователя, если не выключены явно
        b.setdefault(src, True)
    ctx = registry.Ctx(cfg=cfg, days=cfg["limits"]["lookback_days"], b=b, hh_tool=hh_tool)
    for name in sources:
        s = registry.get(name)
        if not s or not s.collect or not registry.enabled(s, ctx):
            continue   # выключенные источники не попадают в отчёт
        if name == "hh" and hh_tool is None:
            errors.append("hh: нет авторизации — войдите заново: /setup → «Войти в hh»")
            continue
        fetched = new = 0
        try:
            for v in s.collect(ctx):
                fetched += 1
                if upsert_vacancy(con, v):
                    new += 1
            con.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:200]}")
            log.exception("collect %s", name)
        stats.setdefault("fetched", {})[name] = fetched
        stats.setdefault("new", {})[name] = new
        if fetched == 0 and registry.has_key(s):   # без ключа источник сам просит его, это не поломка
            errors.append(f"{name}: 0 вакансий — возможно, источник сломался")


# ---------------------------------------------------------------- 2. предфильтр + детали

def prefilter_and_enrich(cfg: dict, stats: dict, hh_tool) -> None:
    from aa import registry
    con = db()
    ctx = registry.Ctx(cfg=cfg, days=cfg["limits"]["lookback_days"], b=cfg.get("boards", {}), hh_tool=hh_tool)
    from aa import triage
    rows = con.execute("SELECT * FROM vacancies WHERE status='new' ORDER BY found_at DESC").fetchall()
    use_triage = triage.enabled(cfg)
    passed, cands = 0, []
    for r in rows:   # бесплатные проверки: работодатели, стоп-слова, вилка (и регулярка, если разбор выключен)
        v = row_to_vac(r)
        ok, reason = filters.prefilter(v, cfg, include=not use_triage)
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        cands.append(v)
    if use_triage and cands:   # названия смотрит модель (aa/triage.py); не ответила: регулярка title_include
        kept = triage.keep(cands)
        if kept is None:
            kept = {v.id for v in cands if filters.prefilter(v, cfg)[0]}
            stats["triage"] = tr("регулярка (модель не ответила)")
        for v in cands:
            if v.id not in kept:
                set_status(con, v.id, "filtered", "роль не подходит (по названию)")
        stats["triage_kept"] = tr("{p0} из {p1}", p0=len(kept), p1=len(cands))
        cands = [v for v in cands if v.id in kept]
    for v in cands:
        try:
            v = registry.details(v, ctx)   # дочитать вакансию (aa/registry.py)
            if v.source == "hh":
                if v.extra.get("archived"):
                    set_status(con, v.id, "filtered", "архивная")
                    continue
                if "got_response" in (v.extra.get("relations") or []):
                    set_status(con, v.id, "filtered", "уже откликались")
                    continue
        except Exception as e:  # noqa: BLE001
            log.warning("enrich %s: %s", v.id, e)
        ok, reason = filters.prefilter(v, cfg, include=not use_triage)  # вилка могла появиться в деталях
        if not ok:
            set_status(con, v.id, "filtered", reason)
            continue
        con.execute("UPDATE vacancies SET description=?, salary_from=?, salary_to=?, currency=?, salary_period=?, extra=?, "
                    "status='ready' WHERE id=?",
                    (v.description, v.salary_from, v.salary_to, v.currency, v.salary_period,
                     json.dumps(v.extra, ensure_ascii=False), v.id))
        con.commit()
        passed += 1
    stats["prefilter_passed"] = passed
    stats["prefilter_total"] = len(rows)


# ---------------------------------------------------------------- 3. ИИ-оценка

def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", (s or "").lower().replace("ё", "е"))


def _find_duplicate(con, vid: str, company: str, title: str) -> str | None:
    """Та же компания и то же название среди уже одобренных за 14 дней (вакансию часто репостят несколько каналов)."""
    c, t = _norm(company), _norm(title)
    if not c or not t:
        return None
    rows = con.execute(
        "SELECT id, company, title FROM vacancies WHERE id<>? AND company<>'' "
        "AND status IN ('scored','queued','applied','tg_auto','tg_sent','done') AND found_at > datetime('now','-14 days')",
        (vid,)).fetchall()
    for r in rows:
        if _norm(r["company"]) == c and _norm(r["title"]) == t:
            return r["id"]
    return None


def score(cfg: dict, stats: dict, errors: list[str]) -> None:
    con = db()
    lim = cfg["limits"]
    rows = con.execute("SELECT * FROM vacancies WHERE status='ready' ORDER BY "
                       "CASE source WHEN 'hh' THEN 0 WHEN 'tg' THEN 1 ELSE 2 END, found_at DESC").fetchall()
    rows = rows[: lim["brain_batch_size"] * lim["max_brain_batches"]]  # hh и tg идут первыми
    scored = 0
    for i in range(0, len(rows), lim["brain_batch_size"]):
        batch = [row_to_vac(r) for r in rows[i:i + lim["brain_batch_size"]]]
        try:
            results = brain.score_batch(batch, tag=f"score{i // lim['brain_batch_size']}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"ИИ-оценка: {type(e).__name__}: {str(e)[:200]}")
            log.exception("brain")
            break
        for v, res in zip(batch, results):
            s = int(res.get("score") or 0)
            need = lim["min_score_no_salary"] if res.get("salary_ok") == "unknown" else lim["min_score_apply"]
            if v.source == "tg":
                need = cfg["telegram"].get("min_score", need)
            good = bool(res.get("is_vacancy", True)) and s >= need and res.get("salary_ok") != "no" and (res.get("letter") or "").strip()
            # Компания и название от ИИ: у постов из Telegram при сборе их нет, поэтому дедуп в upsert их не ловит
            company = (res.get("company") or "").strip()[:200]
            title = (res.get("title") or "").strip()[:200]
            if v.source != "hh" and company and title:
                con.execute("UPDATE vacancies SET company=?, title=? WHERE id=?", (company, title, v.id))
            dup = _find_duplicate(con, v.id, company or v.company, title or v.title) if good else None
            if dup:
                con.execute("UPDATE vacancies SET score=?, verdict='no', letter=?, brain=?, status='rejected', status_reason=? WHERE id=?",
                            (s, res.get("letter") or "", json.dumps(res, ensure_ascii=False), f"дубль {dup}", v.id))
                stats["duplicates"] = stats.get("duplicates", 0) + 1
                scored += 1
                continue
            con.execute("UPDATE vacancies SET score=?, verdict=?, resume_variant=?, lang=?, letter=?, brain=?, status=?, status_reason=? WHERE id=?",
                        (s, "go" if good else "no", res.get("resume_variant") or "B", res.get("lang") or "ru",
                         res.get("letter") or "", json.dumps(res, ensure_ascii=False),
                         "scored" if good else "rejected", "" if good else (res.get("reason") or "")[:300], v.id))
            scored += 1
        con.commit()
    stats["scored"] = scored


# ---------------------------------------------------------------- 4. отклики и очередь

def apply_with_test(hh_tool, v: Vacancy, resume_id: str, letter: str, errors: list[str]) -> str:
    """Отклик на вакансию с тестом: вопросы → ИИ отвечает по профилю → отправка."""
    from aa import hh
    try:
        payload, questions, referer = hh.get_test(hh_tool, v.extra["hh_id"], resume_id, letter)
        answers = brain.answer_test(v.title, questions)
        (ROOT / "work" / f"test_{v.extra['hh_id']}.json").write_text(
            json.dumps({"questions": questions, "answers": answers}, ensure_ascii=False, indent=1), encoding="utf-8")
        return hh.submit_test(hh_tool, payload, questions, answers, referer)
    except Exception as e:  # noqa: BLE001
        log.warning("test %s: %s", v.id, e)
        return tr("error:тест: {p0}", p0=str(e)[:150])


def act(cfg: dict, stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    con = db()
    lim = cfg["limits"]
    resumes = {}
    if hh_tool is not None:
        from aa import hh
        try:
            resumes = hh.resume_map(hh_tool, cfg)
        except Exception as e:  # noqa: BLE001
            errors.append(f"hh резюме: {e}")
    applied = queued = with_test = 0
    hh_limit_hit = False
    rows = con.execute("SELECT * FROM vacancies WHERE status='scored' ORDER BY score DESC").fetchall()
    for r in rows:
        v = row_to_vac(r)
        if v.source == "tg":
            from aa import tg_dm
            tgc = cfg["telegram"]
            user = tg_dm.recruiter_username(v.contact or (json.loads(r["brain"] or "{}").get("contact") or ""), v.extra.get("channel", ""))
            if tgc.get("auto_dm") and tg_dm.configured() and user and (r["score"] or 0) >= tgc.get("auto_dm_min_score", 65) and not dry:
                v.extra["dm_user"] = user
                con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
                set_status(con, v.id, "tg_auto", f"в очереди на сообщение @{user}")
                stats["tg_auto_queued"] = stats.get("tg_auto_queued", 0) + 1
            else:
                set_status(con, v.id, "queued", "")  # карточка в бот
                queued += 1
            continue
        if v.source != "hh":
            set_status(con, v.id, "queued", "")
            queued += 1
            continue
        # hh: всё отправляем сами. Не влезло в лимит запуска — остаётся 'scored' до следующего запуска.
        # Вне рабочих часов (МСК) не отправляем — ждёт запуска 11:00/16:00.
        if not in_work_hours(cfg):
            stats["hh_wait_hours"] = True
            continue
        if hh_tool is None or not resumes or hh_limit_hit or applied >= lim["max_auto_applies_per_run"]:
            continue
        if dry:
            continue
        resume_id = resumes.get(r["resume_variant"] or "B") or next(iter(resumes.values()))
        if v.extra.get("has_test"):
            res = apply_with_test(hh_tool, v, resume_id, r["letter"], errors)
        else:
            res = hh.apply(hh_tool, v.extra["hh_id"], resume_id, r["letter"])
            if res == "test":
                res = apply_with_test(hh_tool, v, resume_id, r["letter"], errors)
        if res == "ok":
            set_status(con, v.id, "applied", f"резюме {r['resume_variant']}" + (" + тест" if v.extra.get("has_test") else ""),
                       applied_at=now_iso())
            applied += 1
            with_test += bool(v.extra.get("has_test"))
        elif res == "limit":
            errors.append("hh: лимит откликов или капча без ответа, остальные уйдут в следующий запуск")
            hh_limit_hit = True
        elif res == "already":
            set_status(con, v.id, "filtered", "уже откликались")
        else:
            # Не смогли сами (например, анкета на внешнем сайте) — тогда уже карточка в бот
            set_status(con, v.id, "queued", f"автоотклик не прошёл: {res[:150]}")
            queued += 1
    stats["applied_with_test"] = with_test
    stats["applied"] = applied
    stats["queued"] = queued


def crossmatch_hh(cfg: dict, stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    """Вакансии из Telegram: ищем копию на hh и откликаемся там тоже.
    Есть личный рекрутер — пишем ему в TG (tg_dm) И откликаемся на hh-копию: два касания.
    Нет контакта — hh-копия единственный канал, вакансия становится 'applied'."""
    if hh_tool is None or dry or not in_work_hours(cfg):
        return
    from aa import hh
    con = db()
    resumes = hh.resume_map(hh_tool, cfg)
    done = 0
    rows = con.execute("SELECT * FROM vacancies WHERE source='tg' AND status IN ('queued','tg_auto','applied') "
                       "AND (extra NOT LIKE '%hh_checked%') AND found_at >= date('now','-14 day') "
                       "ORDER BY score DESC LIMIT 40").fetchall()
    for r in rows:
        v = row_to_vac(r)
        b = json.loads(r["brain"] or "{}")
        v.extra["hh_checked"] = True
        con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
        con.commit()
        it = None
        linked = hh_link_id(r)  # пост прямо ссылается на hh.ru/vacancy/<id>: копию искать не нужно
        if linked:
            try:
                it = hh.details(hh_tool, linked)
            except Exception as e:  # noqa: BLE001
                log.warning("hh link %s: %s", linked, e)
            if it and it.get("archived"):
                if r["status"] == "queued":
                    set_status(con, v.id, "rejected", f"вакансия на hh в архиве: https://hh.ru/vacancy/{linked}")
                continue
        if not it:
            company = (b.get("company") or "").split("(")[0].strip()
            if not company or "не раскрыт" in company.lower():
                continue
            it = hh.find_copy(hh_tool, company, b.get("title") or v.title)
        if not it:
            continue
        hv = hh.to_vacancy(it)
        via_tg = r["status"] != "queued"  # рекрутеру пишем/написали в TG — статус не трогаем, только помечаем hh
        if con.execute("SELECT 1 FROM vacancies WHERE id=? AND status='applied'", (hv.id,)).fetchone():
            if not via_tg:
                set_status(con, v.id, "done", f"уже откликнулись на hh: {hv.url}")
            continue
        res = hh.apply(hh_tool, it["id"], resumes.get(r["resume_variant"] or "B"), r["letter"] or "")
        if res == "test":
            res = apply_with_test(hh_tool, hh.enrich(hh_tool, hv), resumes.get(r["resume_variant"] or "B"), r["letter"] or "", errors)
        if res == "limit":
            break   # лимит или капча без ответа: остальные копии в следующий прогон
        if res in ("ok", "already"):
            if via_tg:
                v.extra["hh_copy"] = hv.url
                con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(v.extra, ensure_ascii=False), v.id))
                con.commit()
            else:
                set_status(con, v.id, "applied", f"откликнулся на копию в hh: {hv.url}", applied_at=now_iso())
            done += 1
    stats["tg_via_hh"] = done


def push_queue(cfg: dict, stats: dict) -> None:
    con = db()
    # Вакансии не с hh (Telegram и сайты) не шлём по одной: одно меню на прогон, листается кнопками (/queue).
    new = con.execute("SELECT id FROM vacancies WHERE status='queued' AND source!='hh' AND tg_message_id IS NULL").fetchall()
    sent = 0
    if new:
        mid = bot.send_menu(tr("🆕 Новых в очереди: {p0}\n", p0=len(new)))
        if mid:
            con.executemany("UPDATE vacancies SET tg_message_id=? WHERE id=?", [(mid, r["id"]) for r in new])
            con.commit()
            sent = len(new)
    stats["cards_sent"] = sent
    stats["manual_waiting"] = con.execute(
        "SELECT count(*) FROM vacancies WHERE status='queued' AND source!='hh'").fetchone()[0]


# ---------------------------------------------------------------- 5. чаты hh

def chats(stats: dict, errors: list[str], hh_tool, dry: bool) -> None:
    if hh_tool is None:
        return
    from aa import hh
    con = db()
    try:
        pending = hh.pending_chats(hh_tool)
    except Exception as e:  # noqa: BLE001
        errors.append(f"чаты hh: {type(e).__name__}: {str(e)[:200]}")
        # 23.11: этот шаг молча падал с 11.11 две недели. Теперь громкий алерт в бот, не чаще раза в 6 часов.
        from aa.core import kv_get, kv_set
        if time.time() - float(kv_get(con, "chats_fail_alert", "0") or 0) > 6 * 3600:
            kv_set(con, "chats_fail_alert", str(time.time()))
            bot.send(tr("🚨 <b>Автоответы HR на hh не работают</b>: ") + bot._e(str(e)[:300])
                     + tr(". Переписки копятся без ответа, напишите Claude в бот или в терминал."))
        return
    fresh = [c for c in pending if not con.execute(
        "SELECT 1 FROM chat_replies WHERE chat_id=? AND message_id=?", (c["chat_id"], c["message_id"])).fetchone()]
    stats["chats_new"] = len(fresh)
    if not fresh:
        return

    def save(c: dict, answer: str, status: str) -> None:
        con.execute("INSERT OR REPLACE INTO chat_replies VALUES(?,?,?,?,?,?,?,NULL)",
                    (c["chat_id"], c["message_id"], f"{c['vacancy']} — {c['company']}", c["history"], answer, status, now_iso()))
        con.commit()

    # Отвечаем сами и живым HR, и HR-ботам: владельцу уведомление, что ответили.
    # Человеку передаём только оффер, документы, большое тестовое (needs_human). Пишем только в рабочие часы.
    todo = fresh if in_work_hours(load_config(), "chat_hours_msk") else []
    stats["chats_human"] = len([c for c in fresh if not c["is_bot"]])
    if not todo:
        return
    try:
        answers = {a.get("chat_id"): a for a in brain.answer_chats(todo)}
    except Exception as e:  # noqa: BLE001
        errors.append(f"ИИ-ответы в чатах: {e}")
        return
    auto = 0
    auto_reply = bool(load_config().get("chats", {}).get("auto_reply", True))
    for c in todo:
        a = answers.get(c["chat_id"]) or {}
        answer = (a.get("answer") or "").strip()
        if a.get("reject") and not a.get("needs_human"):
            save(c, "", "rejected")     # отказ или вакансия закрыта: в очередь не кладём, не отвечаем
            stats["chats_rejected"] = stats.get("chats_rejected", 0) + 1
            continue
        if a.get("form_url"):
            queue_form(a["form_url"], f"{c['vacancy']} — {c['company']}")
        if bool(a.get("needs_human")) or dry:
            save(c, answer, "alerted")
            alert_chat(hh_tool, c, tr("🙋 <b>Нужен ваш ответ</b>: {p0}", p0=bot._e(a.get('why') or '')))
            continue
        if not answer:
            save(c, "", "noreply")      # автоответ «изучим резюме» и т.п.
            continue
        if not auto_reply:
            # [chats] auto_reply = false: черновик владельцу на подтверждение, сами не отправляем
            save(c, answer, "pending")
            row = con.execute("SELECT * FROM chat_replies WHERE chat_id=? AND message_id=?",
                              (c["chat_id"], c["message_id"])).fetchone()
            body, buttons = bot.chat_card(row)
            bot.send(tr("✋ <b>Ответ HR на подтверждение</b> · {p0}\n", p0=bot._e(c['company'])) + body, buttons)
            stats["chats_pending"] = stats.get("chats_pending", 0) + 1
            continue
        try:
            hh.send_chat(hh_tool, c["chat_id"], answer)
            save(c, answer, "sent")
            auto += 1
            if not c["is_bot"]:
                last = c["history"].rsplit("\n", 1)[-1][-600:]
                bot.send(tr("🤖 <b>Ответил HR</b>: {p0} — {p1}\n\n<i>{p2}</i>\n\n➡️ {p3}", p0=bot._e(c['vacancy']), p1=bot._e(c['company']), p2=bot._e(last), p3=bot._e(answer[:900])))
        except Exception as e:  # noqa: BLE001
            if "no_invitation" in str(e) or "not_allowed" in str(e):
                save(c, answer, "noreply")   # после отказа hh не даёт писать: молча пропускаем
                continue
            save(c, answer, "alerted")
            errors.append(f"отправка в чат {c['chat_id']}: {e}")
    stats["chats_auto"] = auto


def queue_form(url: str, title: str) -> None:
    """Анкеты по ссылкам от HR — в очередь Chrome-пачки (work/forms_queue.json)."""
    import json
    p = ROOT / "work" / "forms_queue.json"
    q = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    if not any(x["url"] == url for x in q):
        q.append({"url": url, "title": title, "at": now_iso(), "done": False})
        p.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
        bot.send(tr("📝 HR прислал анкету: {p0}\nДобавил в очередь на заполнение в Chrome, список по /forms.", p0=bot._e(title)))


def alert_chat(hh_tool, c: dict, head: str) -> None:
    from aa import hh
    link = hh.chat_link(hh_tool, c["chat_id"])
    last = c["history"].rsplit("\n", 1)[-1] if c["history"] else ""
    text = (tr("{p0}\n<b>{p1}</b> — {p2}\n\n<i>{p3}</i>\n\n💬 <a href=\"{p4}\">Открыть чат</a> · <a href=\"https://hh.ru/applicant/negotiations\">Все отклики</a>", p0=head, p1=bot._e(c['vacancy']), p2=bot._e(c['company']), p3=bot._e(last[-1200:]), p4=bot._e(link)))
    key = f"{c['chat_id']}:{c['message_id']}"
    bot.send(text, [[(tr("✍️ Черновик ответа"), f"c:draft:{key}"), (tr("👌 Отвечу сам"), f"c:skip:{key}")]])


# ---------------------------------------------------------------- 6. статусы откликов hh

def track(stats: dict, errors: list[str], hh_tool) -> None:
    if hh_tool is None:
        return
    from aa import hh
    con = db()
    changed = {"invitation": 0, "discard": 0}
    try:
        for n in hh.negotiations(hh_tool):
            vid = f"hh:{(n.get('vacancy') or {}).get('id')}"
            state = (n.get("state") or {}).get("id", "")
            row = con.execute("SELECT hh_state FROM vacancies WHERE id=?", (vid,)).fetchone()
            if row is None or row["hh_state"] == state:
                continue
            con.execute("UPDATE vacancies SET hh_state=?, hh_state_at=? WHERE id=?", (state, n.get("updated_at") or now_iso(), vid))
            invited = ("invitation", "interview")   # hh отдаёт то одно, то другое для одного и того же приглашения
            if state in invited and row["hh_state"] in invited:
                continue
            key = "invitation" if state in invited else state
            if key in changed:
                changed[key] += 1
            if state in invited:
                v = n.get("vacancy") or {}
                bot.send(tr("🎉 <b>Приглашение на собеседование!</b>\n<b>{p0}</b> — {p1}\n\n🔗 <a href=\"{p2}\">Вакансия</a> · <a href=\"https://hh.ru/applicant/negotiations\">Отклики и чат</a>", p0=bot._e(v.get('name')), p1=bot._e((v.get('employer') or {}).get('name')), p2=bot._e(v.get('alternate_url'))))
        con.commit()
    except Exception as e:  # noqa: BLE001
        errors.append(f"статусы hh: {e}")
    stats["hh_new_invitations"] = changed["invitation"]
    stats["hh_new_discards"] = changed["discard"]


# ---------------------------------------------------------------- запуск

def hh_login_ok(t) -> bool:
    """Проверка входа в hh. Два провала подряд (не сетевой сбой) → предупреждение владельцу."""
    from aa import hh
    from aa.core import kv_get, kv_set
    ok = hh.is_logged_in(t)
    con = db()
    if ok:
        kv_set(con, "hh_login_fails", "0")
        bot.alert_clear("hh_login")
        return True
    n = int(kv_get(con, "hh_login_fails", "0") or 0) + 1
    kv_set(con, "hh_login_fails", str(n))
    if n >= 2:
        bot.alert_once("hh_login", tr("🔑 <b>Слетел вход в hh.ru</b>. Отклики, ответы HR и напоминания на hh остановлены. Войти заново: /setup → «Войти в hh», код из SMS пришлёте сюда."))
    return False


CHANNELS = (("hh", "hh"), ("Telegram", "tg"), (N_("Сайты"), None))   # None = все остальные источники


def summary(stats: dict, errors: list[str], dry: bool, took: float) -> str:
    """Отчёт о прогоне в одном и том же виде: таблица по каналам, что ждёт владельца, общий счёт."""
    from datetime import datetime, timedelta, timezone
    con = db()
    start = (datetime.now(timezone.utc) - timedelta(seconds=took + 5)).isoformat(timespec="seconds")
    msk = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M")
    new = stats.get("new") or {}
    good = "('queued','scored','applied','tg_auto','tg_sending','mail_auto','mail_sending','done')"

    def cond(src):
        return "source=?" if src else "source NOT IN ('hh','tg')"

    rows = []
    for name, src in CHANNELS:
        arg = (src,) if src else ()
        found = new.get(src, 0) if src else sum(v for k, v in new.items() if k not in ("hh", "tg"))
        fit = con.execute(f"SELECT count(*) FROM vacancies WHERE {cond(src)} AND found_at>=? AND status IN {good}", arg + (start,)).fetchone()[0]
        sent = con.execute(f"SELECT count(*) FROM vacancies WHERE {cond(src)} AND applied_at>=? AND status IN ('applied','done')", arg + (start,)).fetchone()[0]
        rows.append((tr(name), found, fit, sent))
    table = [tr("Канал     Новых Подошло Ушло   ")] + [f"{n:<9}{f:>6}{g:>8}{s_:>5}" for n, f, g, s_ in rows]
    table.append(f"{tr("Итого"):<9}{sum(r[1] for r in rows):>6}{sum(r[2] for r in rows):>8}{sum(r[3] for r in rows):>5}")
    lines = [tr("🤖 <b>autoapply{p0}</b> · {p1} · {p2} мин", p0=' (DRY-RUN)' if dry else '', p1=msk, p2=max(1, int(took // 60))), "<pre>" + "\n".join(table) + "</pre>"]
    wait = []
    q = con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh'").fetchall()
    if q:
        from collections import Counter
        by = Counter(apply_route(r) for r in q)
        parts = [f"{label} {by[k]}" for k, label in (("dm", tr("личка")), ("form", tr("формы")), ("email", tr("почта")), ("hh", tr("уйдут через hh")), ("none", tr("без контакта"))) if by[k]]
        fresh = stats.get("cards_sent", 0)
        wait.append(tr("📥 Очередь: {p0}", p0=len(q)) + (tr(" (новых {p0})", p0=fresh) if fresh else "") + f" · {', '.join(parts)} · /queue")
    drafts = con.execute("SELECT count(*) FROM chat_replies WHERE status='pending'").fetchone()[0]
    if drafts:
        wait.append(tr("💬 Ответы HR на подтверждение: {p0}", p0=drafts))
    if stats.get("chats_need_you"):
        items = "\n".join(f"   • {bot._e(x)}" for x in stats["chats_need_you"][:10])
        wait.append(tr("🙋 Ответить самому в чатах hh (https://hh.ru/applicant/negotiations):\n") + items)
    lines.append(tr("\n<b>Ждёт вас</b>\n") + ("\n".join(wait) if wait else tr("ничего")))

    st = dict(con.execute("SELECT hh_state, count(*) FROM vacancies WHERE hh_state IS NOT NULL GROUP BY 1").fetchall())
    news = ""
    if stats.get("hh_new_invitations") or stats.get("hh_new_discards"):
        news = tr(" (за прогон: +{p0} приглаш., +{p1} отказ.)", p0=stats.get('hh_new_invitations', 0), p1=stats.get('hh_new_discards', 0))
    lines.append(tr("\n<b>Ответы на hh</b>\nБез ответа {p0} · приглашений {p1} · отказов {p2}{p3}", p0=st.get('response', 0), p1=st.get('invitation', 0) + st.get('interview', 0), p2=st.get('discard', 0), p3=news))
    if errors:
        lines.append(tr("\n⚠️ <b>Проблемы</b>\n") + "\n".join(f"• {bot._e(e)}" for e in errors[:12]))
    return "\n".join(lines)


def cmd_run(args) -> None:
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600 and _pid_alive(LOCK.read_text().strip()):
        log.warning("уже идёт другой запуск (%s)", LOCK)
        return
    LOCK.write_text(str(os.getpid()))
    t0 = time.time()
    stats: dict = {}
    errors: list[str] = []
    cfg = load_config()
    if not cfg.get("mode", {}).get("live", False):
        args.dry_run = True
    sources = args.only.split(",") if args.only else ALL_SOURCES
    con = db()
    run_id = con.execute("INSERT INTO runs(started_at) VALUES(?)", (now_iso(),)).lastrowid
    con.commit()
    crash_tb: str | None = None
    try:
        try:
            bot.process_updates()
        except Exception as e:  # noqa: BLE001
            log.warning("bot updates: %s", e)
        hh_tool = None
        if "hh" in sources:
            from aa import hh
            t = hh.tool()
            hh_tool = t if hh_login_ok(t) else None
        collect(cfg, sources, stats, errors, hh_tool)
        if args.cmd == "run":
            prefilter_and_enrich(cfg, stats, hh_tool)
            score(cfg, stats, errors)
            act(cfg, stats, errors, hh_tool, args.dry_run)
            crossmatch_hh(cfg, stats, errors, hh_tool, args.dry_run)
            push_queue(cfg, stats)
            chats(stats, errors, hh_tool, args.dry_run)
            if not args.dry_run:
                from aa import mail, tg_dm
                tg_dm.send_pending(cfg, stats, errors)
                mail.send_pending(cfg, stats, errors)
            track(stats, errors, hh_tool)
            try:
                from aa import rates
                err = rates.update()   # курсы валют раз в сутки (open.er-api.com)
                if err:
                    errors.append(err)
            except Exception as e:  # noqa: BLE001
                errors.append(f"курсы валют: {e}")
            try:
                from aa import salary
                salary.tick(load_config())   # пороги зарплаты по рынку: раз в 30 дней предложение в бот
            except Exception as e:  # noqa: BLE001
                errors.append(f"пороги зарплаты: {e}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"сбой запуска: {e}")
        crash_tb = traceback.format_exc()
        log.error(crash_tb)
    finally:
        took = time.time() - t0
        text = summary(stats, errors, args.dry_run, took)
        print(text)
        if args.cmd == "run":
            bot.send(text)
        con.execute("UPDATE runs SET finished_at=?, stats=?, errors=? WHERE id=?",
                    (now_iso(), json.dumps(stats, ensure_ascii=False), json.dumps(errors, ensure_ascii=False), run_id))
        con.commit()
        for e in errors:  # структурированный журнал инцидентов для разбора и улучшений
            ctx = crash_tb if e.startswith("сбой запуска") else None
            try:
                log_incident(con, e, run_id=run_id, context=ctx)
            except Exception:  # noqa: BLE001
                log.exception("log_incident")
        LOCK.unlink(missing_ok=True)


def cmd_watch(args) -> None:
    """Быстрая проверка раз в 15 минут: приглашения и новые сообщения в чатах hh → сразу в Telegram."""
    lock = ROOT / "work" / "watch.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 3600:
        return
    lock.write_text(str(os.getpid()))
    stats: dict = {}
    errors: list[str] = []
    try:
        cfg = load_config()
        dry = not cfg.get("mode", {}).get("live", False)
        try:
            from aa import inbox
            inbox.poll(cfg, stats, errors)   # ответы работодателей на почту (не зависит от входа в hh)
        except Exception as e:  # noqa: BLE001
            errors.append(f"почта: ответы: {e}")
        from aa import hh
        t = hh.tool()
        if not hh_login_ok(t):
            return
        chats(stats, errors, t, dry)
        track(stats, errors, t)
        if not dry:
            try:
                from aa import followups
                followups.run_hh(cfg, stats, errors, t, dry)
            except Exception as e:  # noqa: BLE001
                errors.append(f"hh: напоминания: {e}")
            try:
                n = hh.touch_resumes(t)
                if n:
                    log.info("watch: подняли резюме в поиске: %s", n)
            except Exception as e:  # noqa: BLE001
                errors.append(f"hh: поднять резюме: {e}")
            from aa import mail, tg_dm
            tg_dm.send_pending(cfg, stats, errors)
            mail.send_pending(cfg, stats, errors)
        if errors:
            log.warning("watch: %s", errors)
    finally:
        if errors:
            con = db()
            for e in errors:
                try:
                    log_incident(con, e, source="watch")
                except Exception:  # noqa: BLE001
                    log.exception("log_incident")
        lock.unlink(missing_ok=True)


# ---------------------------------------------------------------- очередь форм для Chrome владельца

FORMS_QUEUE = ROOT / "work" / "forms_queue.json"


def forms_list() -> list[dict]:
    """Всё, что заполняется в браузере владельца: отклики через сайты и анкеты от HR."""
    con = db()
    items = []
    for r in con.execute("SELECT rowid,* FROM vacancies WHERE status='queued' AND source!='hh' ORDER BY score DESC").fetchall():
        if apply_route(r) != "form":  # Telegram-вакансии попадают сюда, только если в посте есть ссылка на отклик
            continue
        extra = json.loads(r["extra"] or "{}")
        items.append({"id": f"v{r['rowid']}", "kind": "vacancy", "source": r["source"], "score": r["score"],
                      "company": r["company"], "title": r["title"], "url": r["url"],
                      "apply_url": extra.get("apply_url") or r["url"], "lang": r["lang"], "letter": r["letter"] or "",
                      "thin": bool(extra.get("thin")),
                      # отклик внутри площадки (Indeed, LinkedIn...): не заполнять, владелец отправляет сам
                      "platform_apply": extra.get("platform_apply") or "",
                      # server: форму ещё пробует отправить сервер (forms-auto); Chrome берёт только server=false
                      "server": extra.get("form_route") != "chrome" and extra.get("form_tries", 0) < 3})
    if FORMS_QUEUE.exists():
        for i, q in enumerate(json.loads(FORMS_QUEUE.read_text(encoding="utf-8"))):
            if not q.get("done"):
                items.append({"id": f"hr{i}", "kind": "hr_form", "title": q.get("title"), "url": q.get("url"),
                              "apply_url": q.get("url"), "letter": ""})
    return items


def forms_mark(item_id: str, done: bool) -> str:
    if item_id.startswith("v"):
        con = db()
        row = con.execute("SELECT id FROM vacancies WHERE rowid=?", (item_id[1:],)).fetchone()
        if not row:
            return tr("не найдено")
        if done:
            set_status(con, row["id"], "done", "форма отправлена из Chrome", applied_at=now_iso())
        else:
            set_status(con, row["id"], "skipped", "форма пропущена")
        return "ok"
    if item_id.startswith("hr") and FORMS_QUEUE.exists():
        q = json.loads(FORMS_QUEUE.read_text(encoding="utf-8"))
        i = int(item_id[2:])
        if 0 <= i < len(q):
            q[i]["done"] = True
            q[i]["result"] = "sent" if done else "skipped"
            FORMS_QUEUE.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
            return "ok"
    return tr("не найдено")


def main() -> None:
    load_env()
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["run", "collect", "bot", "stats", "watch", "incidents", "forms", "forms-done", "forms-skip", "forms-auto", "salary", "setup"])
    p.add_argument("target", nargs="?", default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--only", default="")
    p.add_argument("--limit", type=int, default=0)
    args = p.parse_args()
    if args.cmd in ("run", "collect"):
        cmd_run(args)
    elif args.cmd == "watch":
        cmd_watch(args)
    elif args.cmd == "bot":
        bot.serve_forever()
    elif args.cmd == "stats":
        print(stats_text(db()))
    elif args.cmd == "incidents":
        print(incidents_text(db()))
    elif args.cmd == "forms":
        print(json.dumps(forms_list(), ensure_ascii=False, indent=1))
    elif args.cmd in ("forms-done", "forms-skip"):
        print(forms_mark(args.target, args.cmd == "forms-done"))
    elif args.cmd == "setup":
        # первый запуск: токен бота и владелец; дальше настройка продолжается в боте (/setup)
        from aa import setup_wizard
        setup_wizard.terminal()
    elif args.cmd == "salary":
        # пороги зарплаты: текущие и по рынку; предложение уходит в бот
        from aa import salary
        print(salary.propose(load_config(), force=True))
    elif args.cmd == "forms-auto":
        # формы с сервера (headless): forms-auto [v123] [--dry-run] [--limit N]
        from aa import webforms
        dry = args.dry_run or not load_config().get("mode", {}).get("live", False)
        res = webforms.run(dry=dry, limit=args.limit or None, only=args.target)
        print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

"""Анкета в боте: что ищем (profile/criteria.md) и где взять рассылки вакансий под эту страну и профессию.

/profile или кнопка в /setup: бот задаёт 6 вопросов, ответы свободным текстом. Claude собирает из них
criteria.md по образцу profile/criteria.example.md, бот показывает итог: «Сохранить», «Поправить», «Отмена».
После сохранения: «Найти рассылки вакансий». Claude через веб-поиск подбирает площадки, агентства и
государственные порталы этой страны и профессии, у которых есть рассылка вакансий на почту, со ссылкой на
страницу подписки. Подписывается пользователь сам (часто это аккаунт на сайте), бот разбирает письма
([mail] job_alerts). /alerts: какие рассылки уже приходят и сколько вакансий дали.
Механизм общий для любой профессии и страны: списков под конкретные страны в коде нет.
"""
from __future__ import annotations

import html
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from .core import PROFILE, db, kv_get, kv_set
from .i18n import N_, tr

log = logging.getLogger("aa.profile")
QUESTIONS = [
    ("roles", N_("1/6. Какую работу ищете? Должности или чем хотите заниматься, можно несколько вариантов.")),
    ("place", N_("2/6. Где? Страна и город, готовы ли к переезду, подходит ли удалёнка.")),
    ("format", N_("3/6. Формат и график: полный день, смены, сезонная работа, частичная занятость?")),
    ("money", N_("4/6. Минимальная зарплата или ставка: сумма, валюта, за месяц или час, до или после налогов. Если не знаете, напишите «не знаю»: бот подберёт по рынку.")),
    ("langs", N_("5/6. Какие языки знаете и на каком уровне? Например: русский родной, английский B1.")),
    ("extra", N_("6/6. Что ещё важно или точно не подходит? Гражданство и право на работу, жильё от работодателя, опыт, ограничения. Если нечего добавить: «нет».")),
]
COMPOSE = """Составь файл criteria.md для бота поиска работы по ответам пользователя. Пиши по-русски, по образцу ниже:
те же разделы (## Целевые роли, ## Формат и география, ## Деньги, ## Стек или ключевые навыки, ## Языки,
## Не подходит), коротко, списками. Только то, что сказал пользователь, ничего не выдумывай. Раздел без данных
оставь с одной строкой «- не указано». Если про деньги «не знаю»: «- Минимум подберёт бот по рынку (/salary).»
Если пользователь указал гражданство или право на работу, добавь в «Не подходит» вакансии в странах, где у него
нет права на работу, если работодатель не оформляет разрешение сам. Порядок оценки в образце (score) сохрани.

Ещё составь настройки поиска под эту профессию и страны (раздел search): по ним бот ищет вакансии и отсекает
лишнее до оценки, поэтому фильтр по названию должен пропускать ВСЕ подходящие вакансии на всех нужных языках
(язык стран поиска, английский и языки самого кандидата: русскоязычные каналы и агентства тоже ищут работников за границу), а отсекать только явно чужие.

Ответь только JSON:
{{"criteria": "<текст файла markdown>",
  "countries": ["<коды ISO стран поиска, например NL>"],
  "search": {{
    "queries_ru": ["<до 10 запросов по-русски для hh.ru, SuperJob, «Работы России»; [] если среди стран нет России и СНГ>"],
    "queries": ["<до 8 запросов на английском и языке стран поиска для зарубежных площадок>"],
    "title_include": "<регулярное выражение Python (без учёта регистра): корни слов из названий подходящих вакансий на всех нужных языках>",
    "title_exclude": "<регулярное выражение: названия, которые точно не подходят; '' если нечего>",
    "examples": ["<5-8 типичных названий подходящих вакансий на разных языках, для проверки фильтра>"]}}}}

===== Образец =====
{example}

===== Ответы пользователя =====
{answers}
{fix}"""
ALERTS = """Найди через веб-поиск, где человеку с такими критериями получать рассылки вакансий на почту.

===== Критерии =====
{criteria}

Нужны 4-8 источников именно для его стран и профессии: крупные площадки вакансий этой страны, официальный
портал службы занятости, агентства, которые нанимают на такую работу. Только те, у кого есть рассылка вакансий
на e-mail (job alert, vacature alert, Jobagent и т.п.). Бери только сайты и адреса, которые реально видел в
результатах поиска, ничего не выдумывай. Не предлагай платные сервисы и сайты-посредники с предоплатой.
Ответь только JSON-массивом:
[{{"name": "<название>", "url": "<страница, где настраивается рассылка, или главная>", "account": true|false,
   "why": "<одна фраза: что там за вакансии>"}}]"""


def _send(text: str, buttons=None):
    from . import bot
    return bot.send(text, buttons)


def start() -> None:
    con = db()
    kv_set(con, "setup_profile", "{}")
    _ask(0)


def _ask(i: int) -> None:
    kv_set(db(), "await_edit", f"w:pf_{i}")
    _send((tr("📝 <b>Что ищем</b>. Шесть коротких вопросов, отвечайте как удобно.\n\n") if i == 0 else "")
          + html.escape(tr(QUESTIONS[i][1])) + tr("\n\nОтменить: /setup"))


def on_answer(step: str, text: str) -> None:
    con = db()
    answers = json.loads(kv_get(con, "setup_profile", "") or "{}")
    if step == "pf_fix":
        threading.Thread(target=_compose, args=(answers, text), daemon=True).start()
        return
    i = int(step[3:])
    answers[QUESTIONS[i][0]] = text.strip()
    kv_set(con, "setup_profile", json.dumps(answers, ensure_ascii=False))
    if i + 1 < len(QUESTIONS):
        _ask(i + 1)
        return
    threading.Thread(target=_compose, args=(answers, ""), daemon=True).start()


def _compose(answers: dict, fix: str) -> None:
    from . import brain
    _send(tr("⏳ Составляю критерии поиска, это до минуты."))
    con = db()
    example = (PROFILE / "criteria.example.md").read_text(encoding="utf-8")
    prev = kv_get(con, "setup_profile_draft", "") or ""
    qa = "\n".join(tr("{p0}\nОтвет: {p1}", p0=q, p1=answers.get(k, '')) for k, q in QUESTIONS)
    extra = (tr("\n===== Предыдущий вариант =====\n{p0}\n\n===== Поправка пользователя =====\n{p1}\nУчти поправку, остальное оставь как было.", p0=prev, p1=fix) if fix else "")
    try:
        data = brain._extract_json(brain._claude(COMPOSE.format(example=example, answers=qa, fix=extra),
                                                 "profile", timeout=300))
        text = (data or {}).get("criteria", "").strip()
        if not text:
            raise ValueError("пустой ответ")
    except Exception as e:  # noqa: BLE001
        _send(tr("❌ Не получилось составить критерии ({p0}). Попробуйте ещё раз: /profile", p0=type(e).__name__))
        return
    kv_set(con, "setup_profile_draft", text)
    countries = [c.upper() for c in data.get("countries") or [] if isinstance(c, str) and len(c) == 2]
    kv_set(con, "setup_profile_countries", json.dumps(countries))
    search, note = _check_search(data.get("search") or {})
    kv_set(con, "setup_profile_search", json.dumps(search, ensure_ascii=False))
    summary = (tr("\n\n🔎 <b>Настройки поиска</b> (profile/search.toml)\nСтраны: {p0}\nЗапросы: {p1}\nФильтр по названию: <code>{p2}</code>", p0=', '.join(countries) or '—', p1=html.escape(', '.join((search.get('queries_ru') or []) + (search.get('queries') or []))[:600]), p2=html.escape(search.get('title_include', '.')[:300]))
               + (tr("\nОтсекать: <code>{p0}</code>", p0=html.escape(search['title_exclude'][:200])) if search.get("title_exclude") else "")
               + (f"\n⚠️ {note}" if note else ""))
    _send(tr("📝 <b>Критерии поиска</b> (profile/criteria.md):\n\n<pre>") + html.escape(text[:3000]) + "</pre>" + summary,
          [[(tr("✅ Сохранить"), "w:pf_save:"), (tr("✏️ Поправить"), "w:pf_fix:"), (tr("Отмена"), "w:pf_cancel:")]])


def _check_search(search: dict) -> tuple[dict, str]:
    """Регулярки должны компилироваться и пропускать примеры подходящих названий. Иначе фильтр снимается
    (бот оценит всё, это дороже, но ничего не потеряет)."""
    import re
    out = {k: search.get(k) for k in ("queries_ru", "queries", "title_include", "title_exclude")}
    examples = [x for x in search.get("examples") or [] if isinstance(x, str)]
    try:
        inc = re.compile(out.get("title_include") or ".", re.I)
        exc = re.compile(out["title_exclude"], re.I) if out.get("title_exclude") else None
    except re.error:
        out.update(title_include=".", title_exclude="")
        return out, tr("фильтр по названию не собрался, бот будет оценивать все вакансии")
    missed = [e for e in examples if not inc.search(e) or (exc and exc.search(e))]
    if missed:
        out.update(title_include=".", title_exclude="")
        return out, tr("фильтр отсекал подходящие названия ({p0}), снял его", p0=html.escape(', '.join(missed[:3])))
    return out, ""


def on_button(action: str) -> str:
    con = db()
    if action == "pf_fix":
        kv_set(con, "await_edit", "w:pf_fix")
        _send(tr("✏️ Напишите, что поправить, например: «минимум 14 евро в час» или «убери склад»."))
        return ""
    if action == "pf_cancel":
        kv_set(con, "setup_profile_draft", "")
        return tr("отменено, критерии не изменились")
    if action == "pf_save":
        draft = kv_get(con, "setup_profile_draft", "")
        if not draft:
            return tr("черновик уже не действует: /profile")
        p = PROFILE / "criteria.md"
        if p.exists():
            p.with_suffix(".md.bak").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        p.write_text(draft.rstrip() + "\n", encoding="utf-8")
        kv_set(con, "setup_profile_draft", "")
        countries = json.loads(kv_get(con, "setup_profile_countries", "") or "[]")
        kv_set(con, "profile_countries", json.dumps(countries))   # для источников по стране (aa/sources.py)
        from . import profiles
        search = json.loads(kv_get(con, "setup_profile_search", "") or "{}")
        if search:
            profiles.write_search(search, countries)   # запросы и фильтры под профессию поверх config.toml
        profiles.save_active(con)
        from .core import load_config
        from .sources import COUNTRY_SOURCES
        extra_src = sorted({s for c in countries for s in COUNTRY_SOURCES.get(c, [])})
        if extra_src:
            from .bot import SOURCE_NAMES
            from . import keys
            hint_src = ", ".join(SOURCE_NAMES.get(s, s) for s in extra_src)
            _send(tr("🌍 Для ваших стран включаю источники: {p0}.", p0=hint_src))
            for s in extra_src:
                if s in keys.SERVICES and not keys.get(s) and load_config().get("boards", {}).get(s, True):
                    keys.ask(s)
        hint = (tr("\nСтраны поиска: {p0}. Пороги зарплаты по ним: /salary {p1}", p0=', '.join(countries), p1=' '.join(countries))
                if countries else "")
        _send(tr("✅ Критерии и настройки поиска сохранены в профиль «") + html.escape(profiles.active(con))
              + tr("», со следующего поиска бот ищет и оценивает по ним.") + hint,
              [[(tr("🔔 Найти рассылки вакансий"), "w:pf_alerts:")],
               [(tr("🔎 Подобрать каналы и компании"), "w:pf_lists:")]])
        return tr("сохранено")
    if action == "pf_alerts":
        threading.Thread(target=suggest_alerts, daemon=True).start()
        return tr("ищу рассылки")
    if action == "pf_lists":
        from . import profiles
        profiles.discover_in_background()
        _send(tr("🔎 Подбираю Telegram-каналы и компании под этот профиль. Это до получаса, отчёты придут сюда."))
        return tr("подбираю")
    return ""


def suggest_alerts() -> None:
    """Claude с веб-поиском подбирает рассылки вакансий под criteria.md."""
    from . import brain
    p = PROFILE / "criteria.md"
    if not p.exists():
        _send(tr("Сначала заполните, что ищете: /profile"))
        return
    _send(tr("🔎 Ищу площадки с рассылками вакансий под ваши критерии, это пара минут."))
    try:
        items = brain._extract_json(brain._claude(ALERTS.format(criteria=p.read_text(encoding="utf-8")[:4000]),
                                                  "alerts", timeout=900, tools="WebSearch"))
        items = [x for x in items if isinstance(x, dict) and str(x.get("url", "")).startswith("http")][:8]
    except Exception as e:  # noqa: BLE001
        _send(tr("❌ Не получилось подобрать рассылки ({p0}). Ещё раз: /alerts find", p0=type(e).__name__))
        return
    if not items:
        _send(tr("Не нашёл подходящих рассылок. Попробуйте ещё раз позже: /alerts find"))
        return
    kv_set(db(), "alert_suggestions", json.dumps(items, ensure_ascii=False))
    me = os.environ.get("SMTP_USER") or tr("адрес, подключённый к боту (/setup → почта)")
    lines = [tr("🔔 <b>Где подписаться на рассылки вакансий</b>\nПодписывайтесь адресом <b>{p0}</b>: письма с вакансиями бот разберёт сам. Подписка ваша: часто нужен аккаунт на сайте и согласие на рассылку. Платные сервисы и посредники с предоплатой бот не предлагает.\n", p0=html.escape(me))]
    for x in items:
        acc = tr(" (нужен аккаунт)") if x.get("account") else ""
        lines.append(f"• <a href=\"{html.escape(x['url'])}\">{html.escape(str(x.get('name') or x['url']))}</a>"
                     f"{acc}: {html.escape(str(x.get('why') or ''))}")
    lines.append(tr("\nКакие рассылки уже приходят: /alerts"))
    _send("\n".join(lines))


def status() -> str:
    """/alerts: рассылки за 30 дней по отправителям и сколько вакансий из них."""
    con = db()
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    try:
        rows = con.execute("SELECT from_addr, count(*) n FROM mail_replies WHERE kind='alert' AND created_at>? "
                           "GROUP BY from_addr", (since,)).fetchall()
    except Exception:  # noqa: BLE001 — таблицы ещё нет (почта не подключена)
        rows = []
    by_dom: dict[str, int] = {}
    for r in rows:
        dom = (r["from_addr"] or "").rsplit("@", 1)[-1]
        by_dom[dom] = by_dom.get(dom, 0) + r["n"]
    vac: dict[str, int] = {}
    for r in con.execute("SELECT extra FROM vacancies WHERE source='alert' AND found_at>?", (since,)):
        dom = json.loads(r["extra"] or "{}").get("alert_from", "?")
        vac[dom] = vac.get(dom, 0) + 1
    lines = [tr("🔔 <b>Рассылки вакансий за 30 дней</b>")]
    if by_dom:
        for dom, n in sorted(by_dom.items(), key=lambda x: -x[1]):
            lines.append(tr("• {p0}: писем {p1}, вакансий {p2}", p0=html.escape(dom), p1=n, p2=vac.get(dom, 0)))
    else:
        lines.append(tr("Пока ни одной. Подпишитесь на рассылки площадок адресом, подключённым к боту."))
    sugg = json.loads(kv_get(con, "alert_suggestions", "") or "[]")
    if sugg:
        from urllib.parse import urlparse
        got = " ".join(by_dom)
        missing = [x for x in sugg if (urlparse(x["url"]).hostname or "").replace("www.", "").split(".")[0] not in got]
        if missing:
            lines.append(tr("\nЕщё не приходят (из подобранных): ") + ", ".join(
                f"<a href=\"{html.escape(x['url'])}\">{html.escape(str(x.get('name') or x['url']))}</a>" for x in missing))
    lines.append(tr("\nПодобрать рассылки под ваши критерии: /alerts find"))
    return "\n".join(lines)


def criteria_is_example() -> bool:
    p, ex = PROFILE / "criteria.md", PROFILE / "criteria.example.md"
    return not p.exists() or (ex.exists() and p.read_text(encoding="utf-8") == ex.read_text(encoding="utf-8"))


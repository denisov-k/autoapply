"""Пороги зарплаты по странам: для каждой свой общий минимум и порог для руководящих ролей.

Страны поиска задаёт пользователь: /salary NL DE в боте или [salary] countries в config.toml. Как только страна
задана, бот собирает по ней вакансии с вилкой по вашим поисковым запросам: hh.ru для России и СНГ, Adzuna для
Великобритании, США, Европы и др. Если для Adzuna нет ключа, бот просит его в Telegram (Adzuna платный: 25 тестовых запросов, дальше подписка),
сохраняет в secrets/adzuna.json, удаляет сообщение с ключом и продолжает. Руководящие роли среди собранных
отмечает Claude. Сразу после сбора в бот приходит предложение порогов. Страна без источника ждёт, пока наберутся
вакансии из обычного поиска; до тех пор действует порог из config.toml.

Рынок вакансии из обычного поиска (страну, по меркам которой платит работодатель; для удалёнки страна компании)
и то, руководящая ли роль, определяет Claude при оценке: поля market и role_family (head/lead). У вакансий,
отсечённых до оценки, страна берётся по местной валюте (рубли: RU, тенге: KZ...).
Порог: нижняя четверть верха вилки; медиана: сколько обычно платят. Нужно от 15 вилок по стране. Когда в базе
своих вакансий страны за 120 дней больше, чем собранных, считается по ним. Проверка раз в день, сбор по странам и полный
пересчёт раз в 30 дней. «Поставить», «Оставить» или свои цифры; без ответа через 3 дня ставятся подобранные.
Пороги хранятся в kv salary_floors, ₽ в месяц. Для стран без своего порога: [salary] min_rub / min_rub_strong_role.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from .core import SECRETS, db, kv_get, kv_set
from .i18n import tr

log = logging.getLogger("aa.salary")
EVERY_DAYS = 30
AUTO_APPLY_DAYS = 3
MIN_SAMPLE = 15
LEAD = {"head", "lead"}
# местные валюты, по которым страну можно понять без оценки (доллары и евро платят в разных странах)
LOCAL = {"RUB": "RU", "RUR": "RU", "KZT": "KZ", "BYR": "BY", "BYN": "BY", "UZS": "UZ", "UAH": "UA", "GEL": "GE",
         "AMD": "AM", "AZN": "AZ", "KGS": "KG", "PLN": "PL", "GBP": "GB", "CHF": "CH", "SEK": "SE", "NOK": "NO",
         "DKK": "DK", "CZK": "CZ", "TRY": "TR", "INR": "IN", "CAD": "CA", "AUD": "AU", "JPY": "JP"}
MAX_MONTH_RUB = 2_500_000   # «месячная» сумма выше этого почти наверняка годовая (ошибка площадки или парсера)
_CACHE: list = [0.0, {}]
# откуда брать вакансии с вилкой по стране сразу, без накопления
HH_AREAS = {"RU": 113, "KZ": 40, "BY": 16, "UZ": 97, "AZ": 9, "GE": 28, "KG": 48, "AM": 13}
ADZUNA = {"GB": "GBP", "US": "USD", "AT": "EUR", "AU": "AUD", "BE": "EUR", "BR": "BRL", "CA": "CAD", "CH": "CHF",
          "DE": "EUR", "ES": "EUR", "FR": "EUR", "IN": "INR", "IT": "EUR", "MX": "MXN", "NL": "EUR", "NZ": "NZD",
          "PL": "PLN", "SG": "SGD", "ZA": "ZAR"}
ADZUNA_KEY = SECRETS / "adzuna.json"


def monthly_rub(top, currency, period, rates: dict) -> float | None:
    """Верх вилки в ₽ в месяц. None, если суммы или курса нет."""
    rate = rates.get((currency or "").upper())
    if not top or rate is None:
        return None
    amount = float(top)
    if period == "year":
        amount /= 12
    elif period == "hour":
        amount *= 160
    elif amount * rate > MAX_MONTH_RUB:
        amount /= 12
    return amount * rate


def market_of(brain: dict | None, currency: str | None) -> str | None:
    m = ((brain or {}).get("market") or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}", m):
        return m
    return LOCAL.get((currency or "").upper())


def _floors_kv(con) -> dict:
    try:
        return json.loads(kv_get(con, "salary_floors", "") or "{}")
    except ValueError:
        return {}


def floors(cfg: dict, market: str | None = None, con=None) -> tuple[int, int]:
    """(общий минимум, минимум для руководящих ролей) для рынка, ₽ в месяц."""
    if time.time() - _CACHE[0] > 60 or con is not None:
        _CACHE[:] = [time.time(), _floors_kv(con or db())]
    s = cfg.get("salary", {})
    base = int(s.get("min_rub", 0) or 0)
    strong = int(s.get("min_rub_strong_role", base) or base)
    f = _CACHE[1].get(market or "") or {}
    return int(f.get("base") or base), int(f.get("strong") or f.get("base") or strong)


def all_floors(cfg: dict) -> dict:
    floors(cfg)
    return dict(_CACHE[1])


def _round(v: float) -> int:
    step = 10000 if v >= 100000 else 1000
    return int(round(v / step) * step)


def market(cfg: dict, con=None) -> dict:
    """{страна: {'base', 'strong', 'median', 'median_strong', 'n', 'n_strong'}} по рынку, ₽ в месяц."""
    con = con or db()
    rates = cfg.get("salary", {}).get("rates_to_rub", {})
    since = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    groups: dict[str, tuple[list, list]] = {}
    for r in con.execute("SELECT salary_from, salary_to, currency, salary_period, brain FROM vacancies "
                         "WHERE found_at>? AND (salary_to IS NOT NULL OR salary_from IS NOT NULL) "
                         "AND (score>=55 OR status_reason LIKE 'вилка ниже порога%')", (since,)):
        rub = monthly_rub(r["salary_to"] or r["salary_from"], r["currency"], r["salary_period"], rates)
        brain = json.loads(r["brain"] or "{}")
        mk = market_of(brain, r["currency"])
        if not rub or not mk:
            continue
        allv, strong = groups.setdefault(mk, ([], []))
        allv.append(rub)
        if (brain.get("role_family") or "").lower() in LEAD:
            strong.append(rub)

    snaps = _snaps(con)
    src = {mk: tr("вакансии из поиска") for mk in groups}
    for mk, sn in snaps.items():
        if len(sn.get("all") or []) > len(groups.get(mk, ([], []))[0]):   # считать по большей выборке
            groups[mk] = (list(sn["all"]), list(sn.get("strong") or []))
            src[mk] = sn.get("src", "")

    def q(xs: list, p: float) -> int | None:
        return _round(sorted(xs)[int(len(xs) * p)]) if len(xs) >= MIN_SAMPLE else None

    out = {}
    for mk, (allv, strong) in groups.items():
        if len(allv) < MIN_SAMPLE:
            continue
        base, st = q(allv, .25), q(strong, .25)
        out[mk] = {"base": base, "strong": max(st, base) if st else None, "median": q(allv, .5),
                   "median_strong": q(strong, .5), "n": len(allv), "n_strong": len(strong), "src": src[mk]}
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["n"]))


def _fmt(x) -> str:
    return f"{int(x):,}".replace(",", " ") + " ₽" if x else "—"


def _apply(con, new: dict) -> None:
    cur = _floors_kv(con)
    for mk, f in new.items():
        cur[mk] = {k: v for k, v in f.items() if k in ("base", "strong") and v}
    kv_set(con, "salary_floors", json.dumps(cur))
    kv_set(con, "salary_pending", "")
    _CACHE[0] = 0


def _lines(fl: dict, m: dict | None = None) -> str:
    out = []
    for mk, f in fl.items():
        line = tr("{p0}: от {p1}, руководящим от {p2}", p0=mk, p1=_fmt(f.get('base')), p2=_fmt(f.get('strong')))
        if m and mk in m:
            x = m[mk]
            line += (tr("\n   обычно платят {p0}", p0=_fmt(x['median']))
                     + (tr(", руководящим {p0}", p0=_fmt(x['median_strong'])) if x.get("median_strong") else "")
                     + tr(" · вилок {p0}, руководящих {p1}, {p2}", p0=x['n'], p1=x['n_strong'], p2=x.get('src') or 'вакансии из поиска'))
        out.append(line)
    return "\n".join(out)


def targets(cfg: dict, con=None) -> list[str]:
    """Страны поиска: из бота (/salary NL DE), иначе [salary] countries."""
    raw = kv_get(con or db(), "salary_countries", "")
    return json.loads(raw) if raw else [c.upper() for c in cfg.get("salary", {}).get("countries", [])]


def _snaps(con) -> dict:
    try:
        return json.loads(kv_get(con, "salary_snap", "") or "{}")
    except ValueError:
        return {}


def _queries(cfg: dict, latin: bool) -> list[str]:
    qs = cfg.get("salary", {}).get("queries") or cfg.get("hh", {}).get("queries") or []
    return [q for q in qs if not latin or q.isascii()]


def _title_ok(cfg: dict, title: str) -> bool:
    f = cfg.get("filters", {})
    return bool(re.search(f.get("title_include") or ".", title, re.I)) and not (
        f.get("title_exclude") and re.search(f["title_exclude"], title, re.I))


def _adzuna_key() -> tuple[str, str] | None:
    import os
    if os.environ.get("ADZUNA_APP_ID") and os.environ.get("ADZUNA_APP_KEY"):
        return os.environ["ADZUNA_APP_ID"], os.environ["ADZUNA_APP_KEY"]
    if ADZUNA_KEY.exists():
        d = json.loads(ADZUNA_KEY.read_text())
        return d["app_id"], d["app_key"]
    return None


def _fetch_hh(cfg: dict, area: int) -> list[tuple[str, float]]:
    from . import hh
    t = hh.tool()
    rates = cfg["salary"]["rates_to_rub"]
    out, seen = [], set()
    for q in _queries(cfg, False):
        res = t.api_client.get("/vacancies", {"text": q, "search_field": "name", "area": area, "per_page": 100,
                                              "only_with_salary": True, "period": 30})
        for it in res.get("items") or []:
            sal = it.get("salary") or {}
            rub = monthly_rub(sal.get("to") or sal.get("from"), sal.get("currency"), "month", rates)
            if it["id"] not in seen and rub and _title_ok(cfg, it.get("name", "")):
                seen.add(it["id"])
                out.append((it.get("name", ""), rub))
        time.sleep(0.3)
    return out


def _fetch_adzuna(cfg: dict, country: str, key: tuple[str, str]) -> list[tuple[str, float]]:
    import httpx
    rates = cfg["salary"]["rates_to_rub"]
    cur = ADZUNA[country]
    if cur not in rates:
        raise RuntimeError(f"нет курса {cur} в [salary.rates_to_rub] config.toml")
    out, seen = [], set()
    with httpx.Client(timeout=30) as c:
        for q in _queries(cfg, True):
            r = c.get(f"https://api.adzuna.com/v1/api/jobs/{country.lower()}/search/1",
                      params={"app_id": key[0], "app_key": key[1], "what": q, "results_per_page": 50,
                              "max_days_old": 120, "salary_include_unknown": 0})
            if r.status_code in (401, 403):
                raise RuntimeError("Adzuna не принял ключ")
            r.raise_for_status()
            for j in r.json().get("results") or []:
                if str(j.get("salary_is_predicted")) == "1" or j.get("id") in seen:
                    continue
                rub = monthly_rub(j.get("salary_max") or j.get("salary_min"), cur, "year", rates)
                if rub and _title_ok(cfg, j.get("title", "")):
                    seen.add(j.get("id"))
                    out.append((j.get("title", ""), rub))
            time.sleep(0.5)
    return out


def _leaders(titles: list[str]) -> set[int]:
    """Номера руководящих ролей. Решает Claude по названиям, одним вызовом."""
    from . import brain
    if not titles:
        return set()
    lst = "\n".join(f"{i}. {t}" for i, t in enumerate(titles))
    data = brain._extract_json(brain._claude(
        tr("Ниже названия вакансий. Какие из них руководящие роли (руководят людьми, командой или направлением: руководитель, head, lead, директор, менеджер команды и т.п.)? Ответь только JSON-списком номеров, например [0, 3]. Если таких нет: [].\n\n") + lst, "salary_roles", timeout=300))
    return {int(x) for x in data if str(x).isdigit()} if isinstance(data, list) else set()


def snapshot(cfg: dict, country: str, con=None) -> str:
    """Собрать вакансии с вилкой по стране и сохранить. Возвращает заметку для владельца ('' если всё хорошо).
    'need_key': для страны нужен ключ Adzuna."""
    con = con or db()
    if country in HH_AREAS:
        rows, src = _fetch_hh(cfg, HH_AREAS[country]), tr("hh.ru за 30 дней")
    elif country in ADZUNA:
        key = _adzuna_key()
        if not key:
            return "need_key"
        if not _queries(cfg, True):
            return tr("{p0}: нужны поисковые запросы на английском, [salary] queries в config.toml", p0=country)
        rows, src = _fetch_adzuna(cfg, country, key), tr("Adzuna за 4 месяца")
    else:
        return tr("{p0}: источника зарплат по этой стране нет, порог появится, когда наберутся вакансии из поиска.", p0=country)
    lead = _leaders([t for t, _ in rows]) if len(rows) >= MIN_SAMPLE else set()
    snaps = _snaps(con)
    snaps[country] = {"all": [r for _, r in rows], "strong": [r for i, (_, r) in enumerate(rows) if i in lead],
                      "at": time.time(), "src": src}
    kv_set(con, "salary_snap", json.dumps(snaps))
    if len(rows) < MIN_SAMPLE:
        return tr("{p0}: вакансий с вилкой мало ({p1}, нужно {p2}), порог появится по мере поиска.", p0=country, p1=len(rows), p2=MIN_SAMPLE)
    return ""


def remind_key(countries: list[str]) -> None:
    """Попросить ключ Adzuna, не чаще раза в неделю."""
    con = db()
    if time.time() - float(kv_get(con, "salary_key_asked", "0") or 0) < 7 * 86400:
        return
    kv_set(con, "salary_key_asked", str(time.time()))
    ask_key(countries)


def ask_key(countries: list[str]) -> None:
    from . import bot
    con = db()
    kv_set(con, "await_edit", "k:" + ",".join(countries))
    bot.send(tr("🔑 Вакансии и зарплаты по {p0} берутся из Adzuna, нужен ключ.\nAdzuna платный: после регистрации 25 тестовых запросов, дальше подписка с картой (цены видны в кабинете после ввода карты). Один сбор по стране тратит 1-2 запроса на каждый поисковый запрос.\n1. Зарегистрируйтесь на developer.adzuna.com и подтвердите почту.\n2. В Dashboard → API Access Details скопируйте Application ID и Application Key.\n3. Пришлите их сюда одним сообщением через пробел: «app_id app_key».\nКлюч сохраню на сервере в secrets/, а сообщение с ним удалю из чата. Отказаться: /salary без стран (порог по этим странам будет из config.toml).", p0=', '.join(countries)))


def on_key(text: str) -> str:
    """Ответ владельца с ключом Adzuna. Проверяет ключ запросом и сохраняет."""
    import httpx
    parts = text.split()
    if len(parts) != 2:
        return tr("Нужно два значения через пробел: «app_id app_key». Пришлите ещё раз или /salary, чтобы отказаться.")
    r = httpx.get("https://api.adzuna.com/v1/api/jobs/gb/search/1",
                  params={"app_id": parts[0], "app_key": parts[1], "results_per_page": 1}, timeout=30)
    if r.status_code != 200:
        return tr("Adzuna не принял ключ (ответ {p0}). Проверьте и пришлите ещё раз.", p0=r.status_code)
    ADZUNA_KEY.write_text(json.dumps({"app_id": parts[0], "app_key": parts[1]}))
    ADZUNA_KEY.chmod(0o600)
    return ""


def set_countries(cfg: dict, countries: list[str]) -> None:
    """Сохранить страны, собрать по ним вакансии и прислать предложение. Идёт в фоне (из бота)."""
    from . import bot
    con = db()
    kv_set(con, "salary_countries", json.dumps(countries))
    notes, need_key = [], []
    for c in countries:
        try:
            note = snapshot(cfg, c, con)
        except Exception as e:  # noqa: BLE001
            note = tr("{p0}: не удалось собрать вакансии ({p1})", p0=c, p1=e)
        if note == "need_key":
            need_key.append(c)
        elif note:
            notes.append(note)
    asked = set(json.loads(kv_get(con, "salary_asked", "") or "[]"))
    kv_set(con, "salary_asked", json.dumps(sorted(asked | (set(countries) - set(need_key)))))
    text = propose(cfg, con, force=True, only=[c for c in countries if c not in need_key])
    if notes or not kv_get(con, "salary_pending"):
        bot.send("\n".join(notes) + ("\n\n" + text if not kv_get(con, "salary_pending") else ""))
    if need_key:
        ask_key(need_key)


def tick(cfg: dict) -> None:
    """Из run: предложить пороги, как только есть данные, для новой страны и раз в 30 дней; через 3 дня без ответа применить."""
    from . import bot
    con = db()
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if pend and time.time() - pend.get("at", 0) > AUTO_APPLY_DAYS * 86400:
        _apply(con, pend["floors"])
        bot.send(tr("💰 Ответа не было, поставил пороги зарплаты по рынку:\n") + _lines(pend["floors"]) + tr("\nИзменить: /salary"))
        return
    if pend or time.time() - float(kv_get(con, "salary_checked_at", "0") or 0) < 86400:
        return
    kv_set(con, "salary_checked_at", str(time.time()))   # проверка раз в день
    snaps, need_key = _snaps(con), []
    for c in targets(cfg, con):   # страны поиска: собрать вакансии сразу и потом раз в 30 дней
        if time.time() - (snaps.get(c) or {}).get("at", 0) > EVERY_DAYS * 86400:
            try:
                if snapshot(cfg, c, con) == "need_key":
                    need_key.append(c)
            except Exception as e:  # noqa: BLE001
                log.warning("salary snapshot %s: %s", c, e)
    if need_key:
        remind_key(need_key)
    m = market(cfg, con)
    if not m:
        return   # данных пока мало: проверим завтра
    asked = set(json.loads(kv_get(con, "salary_asked", "") or "[]"))   # страны, о которых уже спрашивали
    if set(m) - asked or time.time() - float(kv_get(con, "salary_proposed_at", "0") or 0) > EVERY_DAYS * 86400:
        kv_set(con, "salary_asked", json.dumps(sorted(asked | set(m))))
        kv_set(con, "salary_proposed_at", str(time.time()))
        propose(cfg, con)


def propose(cfg: dict, con=None, force: bool = False, only: list[str] | None = None) -> str:
    """Посчитать пороги по рынкам и прислать предложение в бот. Возвращает текст (для /salary)."""
    from . import bot
    con = con or db()
    m = market(cfg, con)
    if only is not None:
        m = {k: v for k, v in m.items() if k in only}
    s = cfg.get("salary", {})
    default = (tr("Остальные страны: от {p0}, руководящим от {p1} (config.toml).", p0=_fmt(s.get('min_rub')), p1=_fmt(s.get('min_rub_strong_role'))))
    if not m:
        cur = _floors_kv(con)
        return ("💰 " + (_lines(cur) + "\n" if cur else "") + default
                + tr("\nДля подбора по рынку мало вакансий с вилкой: нужно от {p0} по одной стране.", p0=MIN_SAMPLE))
    new, now, changed = {}, {}, False
    for mk, x in m.items():
        cb, cs = floors(cfg, mk, con)
        now[mk] = {"base": cb, "strong": cs}
        base = x["base"] or cb
        new[mk] = {"base": base, "strong": max(x["strong"] or cs, base)}
        changed |= abs(base - cb) / max(cb, 1) >= 0.1 or abs(new[mk]["strong"] - cs) / max(cs, 1) >= 0.1
    if not force and not changed:
        return tr("💰 Пороги совпадают с рынком:\n") + _lines(new)
    kv_set(con, "salary_pending", json.dumps({"floors": new, "at": time.time()}))
    text = (tr("💰 <b>Пороги зарплаты по рынку</b>, ₽ в месяц, верх вилки\nПорог: нижняя четверть вилок вашей профессии, отдельно по странам.\n\nСейчас:\n") + _lines(now) + tr("\n\nПо рынку:\n") + _lines(new, m) + tr("\n\n{p0}\n\nПоставить по рынку? Или пришлите свои цифры, по строке на страну: «RU 250000 / 300000».\nБез ответа через {p1} дня поставлю цифры по рынку.", p0=default, p1=AUTO_APPLY_DAYS))
    bot.send(text, [[(tr("✅ Поставить"), "s:apply:"), (tr("Оставить как есть"), "s:keep:"), (tr("✏️ Свои цифры"), "s:edit:")]])
    return text


def on_button(con, action: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}")
    if action == "apply" and pend:
        _apply(con, pend["floors"])
        return tr("✅ пороги поставлены")
    if action == "keep":
        kv_set(con, "salary_pending", "")
        return tr("оставил как есть")
    if action == "edit":
        kv_set(con, "await_edit", "s:")
        return tr("✏️ пришлите цифры по строке на страну: «RU 250000 / 300000»")
    return tr("предложение уже не действует")


def on_text(con, text: str) -> str:
    pend = json.loads(kv_get(con, "salary_pending", "") or "{}").get("floors") or {}
    main = next(iter(pend), "RU")
    new = {}
    for line in text.splitlines():
        mk = re.match(r"\s*([A-Za-z]{2})\b", line)
        nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d ]{2,}\d", line)]
        if nums:
            new[(mk.group(1) if mk else main).upper()] = {"base": nums[0], "strong": max(nums[-1], nums[0])}
    if not new:
        return tr("Не нашёл цифр. Пример: «RU 250000 / 300000», по строке на страну.")
    _apply(con, new)
    return tr("💰 Пороги:\n") + _lines(new)

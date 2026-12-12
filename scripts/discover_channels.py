"""Автоподбор Telegram-каналов с вакансиями: находит новые, отключает мёртвые и бесполезные.

Запуск:  python scripts/discover_channels.py            (пишет channels.txt и шлёт отчёт в бот)
         python scripts/discover_channels.py --dry-run  (только показать, что бы изменилось)
         python scripts/discover_channels.py --no-claude (без поиска через Claude WebSearch)

Откуда берутся кандидаты:
  1) «снежный ком»: @упоминания и ссылки t.me/... в постах текущих каналов (каналы часто ссылаются друг на друга);
  2) Claude с WebSearch ищет каналы под роли из profile/criteria.md (если разрешён WebSearch).
Каждый кандидат проверяется по публичной ленте t.me/s/<канал>:
  живой (свежие посты), похож на канал с вакансиями, вакансии подходят под профиль.

Что отключается (строка комментируется, а не удаляется: «# off <дата> (<причина>): канал»):
  - канал не открывается, закрыт или нет постов дольше DEAD_DAYS;
  - канал в списке дольше YIELD_DAYS, дал не меньше YIELD_MIN_FOUND вакансий, и ни одна не набрала порог отклика.
Строки с пометкой «# keep» никогда не отключаются.
"""
import argparse
import html
import json
import os
import re
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import ROOT, db, kv_get, kv_set, load_config, load_env, setup_logging  # noqa: E402
from aa.i18n import tr  # noqa: E402

load_env()
log = setup_logging("discover")

import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

DEAD_DAYS = 30            # нет постов дольше: канал мёртвый
FRESH_DAYS = 14           # у нового канала последний пост не старше
MIN_POSTS_30D = 8         # у нового канала минимум постов за 30 дней
MIN_JOB_SHARE = 0.4       # доля постов, похожих на вакансии
MIN_FIT_SHARE = 0.3       # доля вакансий, подходящих под профиль
MIN_FIT_30D = 6           # и минимум подходящих вакансий за 30 дней
MAX_ADD_PER_RUN = 6
MAX_CHECK_PER_RUN = 60    # сколько кандидатов проверять за раз (каждый = 1 запрос к t.me)
YIELD_DAYS = 21
YIELD_MIN_FOUND = 8
RECHECK_REJECTED_DAYS = 45

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
MENTION_RE = re.compile(r"(?<![\w.])@([A-Za-z][A-Za-z0-9_]{3,31})")
LINK_RE = re.compile(r"t\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)?", re.I)
# служебные пути t.me и заведомо не каналы
NOT_CHANNELS = {"joinchat", "share", "addstickers", "addemoji", "proxy", "socks", "iv", "login", "boost",
                "addlist", "contact", "setlanguage", "confirmphone", "bg", "s"}
JOB_RE = re.compile(r"ваканси|vacanc|hiring|we.?re looking|ищем|требуется|требования|requirements|обязанност|"
                    r"зарплат|з/п|salary|вилка|\$\d|\d\s?(?:000|к|k)\b|₽|оклад|удал[её]нн|remote|релокац|relocat|"
                    r"откликнуться|резюме|#job|#ваканси|#vacancy", re.I)
# Канал подходит, если в вакансиях есть ваши ключевые слова. Задаётся в config.toml: [telegram] fit_regex.
# По умолчанию: любые вакансии разработчиков («AI» и «lead» сами по себе встречаются и в маркетинге/медиа).
FIT_DEFAULT = ("разработчик|программист|developer|engineer|инженер|team.?lead|tech.?lead|тимлид|техлид|\\bcto\\b|head of (?:dev|engineering)|руководител\\w* разработ")
FIT_RE = re.compile(FIT_DEFAULT, re.I)


# ----------------------------------------------------------------------------------------------- channels.txt

def channels_path(cfg: dict) -> Path:
    return ROOT / cfg["telegram"]["channels_file"]


def parse_lines(lines: list[str]) -> list[dict]:
    """Каждая строка: {raw, name|None, active, keep}."""
    out = []
    for raw in lines:
        code, _, comment = raw.partition("#")
        name = re.sub(r"^https?://t\.me/(s/)?", "", code.strip().lstrip("@")).strip("/")
        if name:
            out.append({"raw": raw, "name": name, "active": True, "keep": "keep" in comment.lower()})
            continue
        m = re.match(r"\s*#\s*off\b.*?:\s*@?([A-Za-z][A-Za-z0-9_]{3,31})\s*$", raw)
        out.append({"raw": raw, "name": m.group(1) if m else None, "active": False, "keep": False})
    return out


def write_atomic(p: Path, text: str) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


# ------------------------------------------------------------------------------------------------ t.me/s

def fetch_channel(c: httpx.Client, name: str, pages: int = 2) -> dict | None:
    """Посты публичного канала (до ~40). None, если канала нет / закрыт / это не канал."""
    posts, before, title = [], None, ""
    for _ in range(pages):
        url = f"https://t.me/s/{name}" + (f"?before={before}" if before else "")
        try:
            r = c.get(url)
        except httpx.HTTPError as e:
            log.warning("t.me %s: %s", name, e)
            return {"error": "network"} if not posts else {"title": title, "posts": posts}
        if r.status_code != 200 or "/s/" not in str(r.url):   # пользователь/бот/закрытый: редирект на t.me/<name>
            return None if not posts else {"title": title, "posts": posts}
        soup = BeautifulSoup(r.text, "html.parser")
        if not title:
            t = soup.select_one(".tgme_channel_info_header_title")
            title = t.get_text(" ", strip=True) if t else ""
        items = soup.select(".tgme_widget_message")
        if not items:
            break
        for p in items:
            body = p.select_one(".tgme_widget_message_text")
            t = p.select_one("time[datetime]")
            hrefs = " ".join(a.get("href", "") for a in body.select("a")) if body else ""
            posts.append({
                "id": p.get("data-post", ""),
                "ts": t.get("datetime", "") if t else "",
                "text": body.get_text("\n", strip=True) if body else "",
                "hrefs": hrefs,
            })
        ids = [int(x["id"].rsplit("/", 1)[-1]) for x in posts if x["id"].rsplit("/", 1)[-1].isdigit()]
        if not ids:
            break
        before = min(ids)
        time.sleep(1)
    return {"title": title, "posts": posts}


def _dt(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def assess(data: dict) -> dict:
    now = datetime.now(timezone.utc)
    dates = [d for d in (_dt(p["ts"]) for p in data["posts"]) if d]
    last = max(dates) if dates else None
    recent = [p for p in data["posts"] if (d := _dt(p["ts"])) and d >= now - timedelta(days=30)]
    texts = [p["text"] for p in recent if len(p["text"]) >= 120]
    jobs = [t for t in texts if len(JOB_RE.findall(t)) >= 2]
    fit = [t for t in jobs if FIT_RE.search(t)]
    return {
        "title": data.get("title", ""),
        "last_days": (now - last).days if last else None,
        "posts_30d": len(recent),
        "job_share": len(jobs) / len(texts) if texts else 0.0,
        "fit_share": len(fit) / len(jobs) if jobs else 0.0,
        "fit_30d": len(fit),
    }


OFF_TOPIC_TITLE_RE = re.compile(r"маркетинг|marketing|smm|\bpr\b|digital|дизайн|design|продаж|sales|\bhr\b|"
                                r"рекрут|recruit|media|медиа|контент|content|копирайт|бухгалт|юрист|финанс", re.I)


def passes(a: dict) -> tuple[bool, str]:
    if OFF_TOPIC_TITLE_RE.search(a["title"] or ""):
        return False, tr("не IT по названию ({p0})", p0=a['title'][:40])
    if a["last_days"] is None or a["last_days"] > FRESH_DAYS:
        return False, tr("нет свежих постов ({p0} дн.)", p0=a['last_days'])
    if a["posts_30d"] < MIN_POSTS_30D:
        return False, tr("мало постов: {p0} за 30 дн.", p0=a['posts_30d'])
    if a["job_share"] < MIN_JOB_SHARE:
        return False, tr("не про вакансии ({p0:.0%})", p0=a['job_share'])
    if a["fit_share"] < MIN_FIT_SHARE or a["fit_30d"] < MIN_FIT_30D:
        return False, tr("не наш профиль ({p0:.0%}, {p1} шт.)", p0=a['fit_share'], p1=a['fit_30d'])
    return True, "ok"


def mentions(data: dict) -> Counter:
    cnt: Counter = Counter()
    for p in data["posts"]:
        found = set(MENTION_RE.findall(p["text"])) | set(LINK_RE.findall(p["hrefs"] + " " + p["text"]))
        for n in found:
            if n.lower() not in NOT_CHANNELS and not n.lower().endswith("bot"):
                cnt[n] += 1
    return cnt


# ------------------------------------------------------------------------------------------ Claude WebSearch

def claude_candidates() -> list[str]:
    from aa import llm
    if not llm.exe():
        return []
    crit = (ROOT / "profile" / "criteria.md")
    roles = ""
    if crit.exists():
        m = re.search(r"## Целевые роли.*?\n(.*?)\n## ", crit.read_text(encoding="utf-8"), re.S)
        roles = m.group(1).strip() if m else ""
    langs = tr("русский и английский")
    if crit.exists():   # языки и страны из criteria.md: для профиля «работа в Нидерландах» не только русские каналы
        text = crit.read_text(encoding="utf-8")
        parts = [re.search(rf"## {h}[^\n]*\n(.*?)(?:\n## |\Z)", text, re.S) for h in (tr("Языки"), tr("Формат"))]
        langs = "\n".join(p.group(1).strip() for p in parts if p) or langs
    prompt = (
        "Найди через веб-поиск публичные Telegram-каналы (не чаты и не боты), где регулярно публикуют вакансии "
        "для таких ролей:\n" + roles + "\n\nНужны каналы, активные в последние месяцы, на языках кандидата и стран, "
        "где он ищет работу:\n" + langs + "\n"
        "Ответь ТОЛЬКО JSON-массивом юзернеймов каналов без @, до 40 штук, например [\"channel_one\", \"channel_two\"]. "
        "Только юзернеймы, которые ты реально видел в результатах поиска, ничего не выдумывай."
    )
    r = llm.run(prompt, "channels_search", timeout=900, tools="WebSearch", check=False)
    if not r.ok:
        log.warning("claude websearch: %s", r.error)
        return []
    out = r.text
    m = re.search(r"\[.*?\]", out, re.S)
    try:
        names = json.loads(m.group(0)) if m else []
    except json.JSONDecodeError:
        return []
    return [n.lstrip("@").strip() for n in names if isinstance(n, str) and NAME_RE.match(n.lstrip("@").strip())]


# -------------------------------------------------------------------------------------------------- main

def channel_yield(con, name: str, since: str, min_score: int) -> tuple[int, int]:
    rows = con.execute(
        "SELECT score FROM vacancies WHERE source='tg' AND id LIKE ? AND found_at >= ?",
        (f"tg:{name}/%", since)).fetchall()
    return len(rows), sum(1 for r in rows if (r["score"] or 0) >= min_score)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    global FIT_RE
    FIT_RE = re.compile(cfg.get("telegram", {}).get("fit_regex") or FIT_DEFAULT, re.I)
    min_score = int(cfg["limits"]["min_score_apply"])
    path = channels_path(cfg)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    entries = parse_lines(lines)
    active = [e for e in entries if e["active"]]
    known = {e["name"].lower() for e in entries if e["name"]}
    con = db()
    today = datetime.now(timezone.utc).date().isoformat()
    now = datetime.now(timezone.utc)

    for e in active:   # дата появления канала в списке (для оценки полезности)
        if not kv_get(con, f"ch_added:{e['name'].lower()}"):
            kv_set(con, f"ch_added:{e['name'].lower()}", today)

    disabled: list[tuple[str, str]] = []
    pool: Counter = Counter()
    with httpx.Client(headers={"User-Agent": UA, "Accept-Language": "ru,en;q=0.8"}, timeout=30,
                      follow_redirects=True) as c:
        # 1) проверка текущих каналов + сбор упоминаний
        for e in active:
            name = e["name"]
            data = fetch_channel(c, name)
            time.sleep(1.2)
            if data and data.get("error"):
                continue    # сетевой сбой: не судим
            if data is None or not data["posts"]:
                if not e["keep"]:
                    disabled.append((name, tr("не открывается или закрыт")))
                continue
            pool.update(mentions(data))
            a = assess(data)
            if e["keep"]:
                continue
            if a["last_days"] is None or a["last_days"] > DEAD_DAYS:
                disabled.append((name, tr("нет постов {p0} дн.", p0=a['last_days'])))
                continue
            added = kv_get(con, f"ch_added:{name.lower()}", today)
            if (now.date() - datetime.fromisoformat(added).date()).days >= YIELD_DAYS:
                since = (now - timedelta(days=YIELD_DAYS)).isoformat()
                found, good = channel_yield(con, name, since, min_score)
                if found >= YIELD_MIN_FOUND and good == 0:
                    disabled.append((name, tr("0 подходящих из {p0} за {p1} дн.", p0=found, p1=YIELD_DAYS)))

        # 2) кандидаты: снежный ком + Claude
        snowball = [n for n, k in pool.most_common() if k >= 2 or n.lower().endswith(("job", "jobs", "vacancy", "vacancies"))]
        from_claude = [] if args.no_claude else claude_candidates()
        log.info("кандидаты: Claude %d, снежный ком %d", len(from_claude), len(snowball))
        print(tr("Кандидатов от Claude: {p0}, из упоминаний: {p1}", p0=len(from_claude), p1=len(snowball)))
        # отложенные с прошлого раза (прошли проверку, но не влезли в MAX_ADD_PER_RUN) идут первыми
        pending = [r["k"].split(":", 1)[1] for r in con.execute("SELECT k FROM kv WHERE k LIKE 'ch_pending:%'")]
        cands = pending + from_claude + snowball
        seen_c, queue = set(), []
        for n in cands:
            low = n.lower()
            if low in known or low in seen_c or low in NOT_CHANNELS:
                continue
            seen_c.add(low)
            rej = kv_get(con, f"ch_rejected:{low}")
            if rej and (now.date() - datetime.fromisoformat(rej).date()).days < RECHECK_REJECTED_DAYS:
                continue
            queue.append(n)
        queue = queue[:MAX_CHECK_PER_RUN]

        # 3) проверка кандидатов
        accepted, rejected = [], []
        for n in queue:
            data = fetch_channel(c, n)
            time.sleep(1.2)
            if data and data.get("error"):
                continue
            if data is None or not data["posts"]:
                rejected.append((n, tr("не публичный канал")))
                continue
            a = assess(data)
            ok, why = passes(a)
            (accepted if ok else rejected).append((n, a if ok else why))

    accepted.sort(key=lambda x: (x[1]["fit_30d"], x[1]["job_share"]), reverse=True)
    overflow = accepted[MAX_ADD_PER_RUN:]
    accepted = accepted[:MAX_ADD_PER_RUN]

    # отчёт
    rep = [tr("Каналы: проверено {p0} текущих и {p1} кандидатов.", p0=len(active), p1=len(queue))]
    if accepted:
        rep.append(tr("Добавлены:"))
        rep += [tr("  + {p0}: {p1} ({p2} подходящих вакансий за 30 дн.)", p0=n, p1=html.unescape(a['title'])[:50], p2=a['fit_30d']) for n, a in accepted]
    if disabled:
        rep.append(tr("Отключены:"))
        rep += [f"  - {n}: {why}" for n, why in disabled]
    if not accepted and not disabled:
        rep.append(tr("Изменений нет."))
    report = "\n".join(rep)
    print(report)
    if rejected:
        print(tr("\nОтклонённые кандидаты:\n") + "\n".join(f"  x {n}: {why}" for n, why in rejected))

    if args.dry_run:
        print(tr("\n(--dry-run: channels.txt не изменён)"))
        return

    for n, _ in rejected:
        kv_set(con, f"ch_rejected:{n.lower()}", today)
    for n, _ in rejected + accepted:
        con.execute("DELETE FROM kv WHERE k=?", (f"ch_pending:{n}",))
    for n, _ in overflow:
        kv_set(con, f"ch_pending:{n}", today)
    con.commit()
    if overflow:
        print(tr("Отложены до следующего запуска: ") + ", ".join(n for n, _ in overflow))
    if not accepted and not disabled:
        return

    off = {n.lower(): why for n, why in disabled}
    new_lines = []
    for e in entries:
        if e["active"] and e["name"].lower() in off:
            new_lines.append(f"# off {today} ({off[e['name'].lower()]}): {e['name']}")
        else:
            new_lines.append(e["raw"])
    if accepted:
        if not any(line.startswith("# Найдено автоматически") for line in new_lines):
            new_lines += ["", tr("# Найдено автоматически (scripts/discover_channels.py). Чтобы канал не отключался, допишите «# keep».")]
        for n, a in accepted:
            title = re.sub(r"[#\n]", " ", html.unescape(a["title"]))[:60]
            new_lines.append(f"{n}  # auto {today}: {title}")
            kv_set(con, f"ch_added:{n.lower()}", today)
    shutil.copy2(path, path.with_suffix(".txt.bak"))
    write_atomic(path, "\n".join(new_lines) + "\n")

    try:
        from aa import bot
        bot.send(tr("<b>Telegram-каналы обновлены</b>\n") + html.escape(report))
    except Exception as e:  # noqa: BLE001
        log.warning("bot: %s", e)


if __name__ == "__main__":
    main()

"""Раз в неделю: новые компании для companies.txt (карьерные страницы Greenhouse, Lever, Ashby, SmartRecruiters,
Workable, Recruitee, Personio, Teamtailor).

Кандидаты: Claude через веб-поиск предлагает компании под целевые роли из profile/criteria.md, плюс
до CC_PER_RUN компаний из списков, собранных из открытого архива веба (scripts/discover_ats_cc.py). Каждую проверяем
по открытому API: есть вакансии и хотя бы одна подходит по фильтру названий. Добавляем компании, пока их
подходящие вакансии вместе укладываются в VACANCY_BUDGET (каждую вакансию потом оценивает Claude).
Флаги: --dry-run (ничего не пишет), --no-claude (только проверка уже предложенных кандидатов из kv).
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
from datetime import date
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aa import bot  # noqa: E402
from aa.boards import ATS_FEED, ATS_LINE, AtsTitle, ats_feed  # noqa: E402
from aa.core import ROOT, db, kv_get, kv_set, load_config, load_env  # noqa: E402
from aa.i18n import tr  # noqa: E402

log = logging.getLogger("aa.discover_companies")
VACANCY_BUDGET = 100   # подходящих вакансий от новых компаний за неделю (~7 вызовов Claude на оценку)
CC_PER_RUN = 60        # сколько компаний из списков Common Crawl проверять за неделю (по кругу, без повторов)
API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
}


def companies_path(cfg: dict) -> Path:
    p = ROOT / cfg.get("boards", {}).get("companies_file", "companies.txt")
    example = ROOT / "companies.example.txt"
    if not p.exists() and example.exists():   # первый запуск: свой список начинается с примера
        p.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    return p


def known(p: Path) -> set[str]:
    out = set()
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            m = ATS_LINE.match(line.lstrip("# ").strip())
            if m:
                out.add(m.group(2).lower())
    return out


def claude_candidates(roles: str, conditions: str = "") -> list[dict]:
    from aa import llm
    if not llm.exe():
        return []
    prompt = (
        "Найди через веб-поиск компании, которые в 2026 году нанимают на такие роли:\n" + roles + "\n\n"
        "Учитывай условия кандидата (формат работы, регион, релокация):\n" + conditions + "\n\n"
        "Нужны только компании, у которых карьерная "
        "страница на Greenhouse (job-boards.greenhouse.io/<slug>), Lever (jobs.lever.co/<slug>), Ashby "
        "(jobs.ashbyhq.com/<slug>), SmartRecruiters (jobs.smartrecruiters.com/<slug>), Workable "
        "(apply.workable.com/<slug>), Recruitee (<slug>.recruitee.com), Personio (<slug>.jobs.personio.de) "
        "или Teamtailor (<slug>.teamtailor.com).\n"
        "Ответь ТОЛЬКО JSON-массивом до 30 объектов: "
        '[{"ats": "ashby", "slug": "examplecorp", "name": "Example Corp"}]. '
        "Slug бери только из адресов, которые реально видел в результатах поиска, ничего не выдумывай."
    )
    r = llm.run(prompt, "companies_search", timeout=900, tools="WebSearch", check=False)
    if not r.ok:
        log.warning("claude websearch: %s", r.error)
        return []
    out = r.text
    m = re.search(r"\[.*\]", out, re.S)
    try:
        items = json.loads(m.group(0)) if m else []
    except json.JSONDecodeError:
        return []
    res = []
    for it in items:
        if isinstance(it, dict) and it.get("ats") in API and re.fullmatch(r"[A-Za-z0-9_.-]+", str(it.get("slug", ""))):
            res.append({"ats": it["ats"], "slug": it["slug"], "name": str(it.get("name") or it["slug"])[:60]})
    return res


def cc_candidates(con, have: set[str]) -> list[dict]:
    """Компании из списков Common Crawl (work/ats_cc/<система>.json), ещё не проверенные. Поровну с каждой системы."""
    import random
    d = ROOT / "work" / "ats_cc"
    pools = []
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        ats = f.stem
        slugs = [s for s in json.loads(f.read_text(encoding="utf-8")).get("slugs", [])
                 if s.lower() not in have and not kv_get(con, f"co_rejected:{s.lower()}")]
        random.shuffle(slugs)
        pools.append([{"ats": ats, "slug": s, "name": s.replace("-", " ").title()} for s in slugs])
    out = []
    while pools and len(out) < CC_PER_RUN:
        for p in list(pools):
            if p:
                out.append(p.pop())
            else:
                pools.remove(p)
    return out[:CC_PER_RUN]


def check(c: httpx.Client, ats: str, slug: str, title_rx: AtsTitle) -> tuple[int, int]:
    """(всего вакансий, подходящих по названию)."""
    if ats in ATS_FEED:
        _, jobs = ats_feed(c, ats, slug)
        return len(jobs), sum(1 for j in jobs if title_rx.search(j["title"]))
    r = c.get(API[ats].format(slug))
    if r.status_code != 200:
        return 0, 0
    d = r.json()
    jobs = d if isinstance(d, list) else d.get("jobs", [])
    titles = [j.get("title") or j.get("text") or "" for j in jobs]
    return len(jobs), sum(1 for t in titles if title_rx.search(t))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    args = ap.parse_args()
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    con = db()
    p = companies_path(cfg)
    have = known(p)
    title_rx = AtsTitle(cfg)
    roles = ""
    crit = ROOT / "profile" / "criteria.md"
    if crit.exists():
        m = re.search(r"## Целевые роли.*?\n(.*?)\n## ", crit.read_text(encoding="utf-8"), re.S)
        roles = m.group(1).strip() if m else ""
        m = re.search(r"## (?:Формат|Условия|Локация|Удал)[^\n]*\n(.*?)(?:\n## |\Z)", crit.read_text(encoding="utf-8"), re.S)
        conditions = m.group(1).strip() if m else ""
    else:
        conditions = ""

    cands = json.loads(kv_get(con, "co_pending", "[]") or "[]")
    if not args.no_claude:
        cands += claude_candidates(roles, conditions)
    cands += cc_candidates(con, have)
    seen, added, rejected, pending = set(), [], [], []
    with httpx.Client(timeout=20, follow_redirects=True) as c:
        for it in cands:
            key = it["slug"].lower()
            if key in have or key in seen or kv_get(con, f"co_rejected:{key}"):
                continue
            seen.add(key)
            try:
                total, fit = check(c, it["ats"], it["slug"], title_rx)
            except Exception as e:  # noqa: BLE001
                log.warning("%s:%s: %s", it["ats"], it["slug"], e)
                continue
            if total and fit:
                used = sum(f for _, _, f in added)
                # Бюджет на вакансии, а не на компании. Крупную компанию, которая одна больше бюджета,
                # берём, только если она первая за неделю, иначе она ждёт следующего понедельника.
                if added and used + fit > VACANCY_BUDGET:
                    pending.append(it)
                    continue
                added.append((it, total, fit))
            else:
                rejected.append((it, total, fit))
                if not args.dry_run:
                    kv_set(con, f"co_rejected:{key}", date.today().isoformat())

    for it, total, fit in added:
        log.info("+ %s:%s (%s) вакансий %s, подходящих %s", it["ats"], it["slug"], it["name"], total, fit)
    for it, total, fit in rejected:
        log.info("- %s:%s вакансий %s, подходящих %s", it["ats"], it["slug"], total, fit)
    if args.dry_run:
        return
    kv_set(con, "co_pending", json.dumps(pending, ensure_ascii=False))
    if added:
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if "# Найдено автоматически" not in text:
            text = text.rstrip("\n") + tr("\n\n# Найдено автоматически\n")
        lines = [tr("{p0}:{p1:<22} # {p2} (добавлено {p3})", p0=it['ats'], p1=it['slug'], p2=it['name'], p3=date.today().isoformat()) for it, _, _ in added]
        shutil.copyfile(p, p.with_suffix(".txt.bak")) if p.exists() else None
        tmp = p.with_suffix(".tmp")
        tmp.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(p)
        bot.send(tr("🏢 <b>Новые компании для откликов через сайт</b>: ") + ", ".join(
            f"{bot._e(it['name'])} ({fit})" for it, _, fit in added)
            + tr("\nПодходящих вакансий: {p0}. Всего компаний: {p1}.", p0=sum(f for _, _, f in added), p1=len(have) + len(added))
            + (tr(" Ждут следующей недели: {p0}.", p0=len(pending)) if pending else ""))


if __name__ == "__main__":
    main()

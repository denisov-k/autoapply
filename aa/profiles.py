"""Профили поиска: несколько наборов «кто я и что ищу» на одном сервере, переключение в боте (/profiles).

Профиль = файлы criteria.md, facts.md, tone.md, search.toml (настройки поиска, которые составляет анкета
/profile: запросы, фильтры по названию, страны) и свои списки channels.txt и companies.txt (Telegram-каналы и
компании для сайтов, их подбирают scripts/discover_channels.py и discover_companies.py под этот профиль). Рабочие файлы лежат в profile/, копии профилей в
profile/profiles/<имя>/. Переключение: текущие файлы сохраняются в свой профиль, файлы выбранного профиля
копируются в profile/. Файла нет в профиле (например, search.toml у профиля, настроенного вручную через
config.toml): он убирается и из profile/, тогда действуют настройки config.toml.
Резюме PDF, answers.md и база вакансий общие для всех профилей. Оценка вакансий у каждого профиля своя:
при переключении результаты за WINDOW_DAYS дней (статус, оценка, письмо) сохраняются в vacancy_eval под старым
профилем, у нового восстанавливаются его собственные, а что он ещё не оценивал, ставится в очередь на оценку
ближайшим запуском. Вакансии с действием (отклик, отправлено, пропущено) общие и не трогаются.
Подобранные рассылки и страны (kv PROFILE_KV) тоже свои у каждого профиля.
"""
from __future__ import annotations

import json
import re
import shutil
import time

from .core import PROFILE, ROOT, db, kv_get, kv_set
from .i18n import tr

FILES = ("criteria.md", "facts.md", "tone.md", "search.toml", "channels.txt", "companies.txt")
LISTS = {"channels.txt": "# Telegram-каналы с вакансиями этого профиля, по одному на строку. Подбирает\n# scripts/discover_channels.py (раз в неделю и кнопкой после анкеты /profile).\n",
         "companies.txt": "# Компании этого профиля: <система>:<slug>  # Название. Подбирает scripts/discover_companies.py\n# (раз в неделю и кнопкой после анкеты /profile). Системы: greenhouse, lever, ashby,\n# smartrecruiters, workable, recruitee, personio, teamtailor.\n"}
STORE = PROFILE / "profiles"
DEFAULT = "основной"
WINDOW_DAYS = 30
EVAL_STATUSES = ("new", "filtered", "rejected", "scored", "ready", "queued")   # оценка или её ожидание, не действие
EVAL_FIELDS = ("status", "status_reason", "score", "verdict", "resume_variant", "lang", "letter", "brain")
PROFILE_KV = ("alert_suggestions", "salary_countries", "profile_countries", "salary_asked")
EVAL_SCHEMA = ("CREATE TABLE IF NOT EXISTS vacancy_eval (profile TEXT, id TEXT, status TEXT, status_reason TEXT, "
               "score INTEGER, verdict TEXT, resume_variant TEXT, lang TEXT, letter TEXT, brain TEXT, "
               "PRIMARY KEY (profile, id))")
NAME = re.compile(r"^[\w .-]{1,20}$")   # имя попадает в кнопку Telegram: не больше 64 байт


def active(con=None) -> str:
    return kv_get(con or db(), "profile_active", "") or DEFAULT


def names() -> list[str]:
    out = sorted(p.name for p in STORE.iterdir() if p.is_dir()) if STORE.exists() else []
    return out


def save_active(con=None) -> None:
    """Текущие рабочие файлы в копию активного профиля."""
    d = STORE / active(con)
    d.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        src, dst = PROFILE / f, d / f
        if src.exists():
            shutil.copy2(src, dst)
        elif dst.exists():
            dst.unlink()


def _busy() -> bool:
    lock = ROOT / "work" / "run.lock"
    return lock.exists() and time.time() - lock.stat().st_mtime < 3 * 3600


def _swap_state(old: str, new: str, con) -> int:
    """Оценки и настройки старого профиля сохранить, нового восстановить. Возвращает, сколько вакансий ждут оценки."""
    con.execute(EVAL_SCHEMA)
    cols = ", ".join(EVAL_FIELDS)
    rows = con.execute(f"SELECT id, {cols} FROM vacancies WHERE status IN ({','.join('?' * len(EVAL_STATUSES))}) "
                       f"AND found_at > datetime('now', ?)", (*EVAL_STATUSES, f"-{WINDOW_DAYS} days")).fetchall()
    requeue = 0
    for r in rows:
        con.execute(f"INSERT OR REPLACE INTO vacancy_eval (profile, id, {cols}) VALUES (?, ?, {','.join('?' * len(EVAL_FIELDS))})",
                    (old, r["id"], *[r[f] for f in EVAL_FIELDS]))
        saved = con.execute(f"SELECT {cols} FROM vacancy_eval WHERE profile=? AND id=?", (new, r["id"])).fetchone()
        if saved:
            con.execute(f"UPDATE vacancies SET {', '.join(f + '=?' for f in EVAL_FIELDS)} WHERE id=?",
                        (*[saved[f] for f in EVAL_FIELDS], r["id"]))
        else:
            con.execute("UPDATE vacancies SET status='new', status_reason=NULL, score=NULL, verdict=NULL, "
                        "resume_variant=NULL, lang=NULL, letter=NULL, brain=NULL WHERE id=?", (r["id"],))
            requeue += 1
    store = {k: kv_get(con, k, "") or "" for k in PROFILE_KV}
    kv_set(con, f"profile_kv:{old}", json.dumps(store, ensure_ascii=False))
    restored = json.loads(kv_get(con, f"profile_kv:{new}", "") or "{}")
    for k in PROFILE_KV:
        kv_set(con, k, restored.get(k, ""))
    con.commit()
    return requeue


def switch(name: str, con=None) -> str:
    con = con or db()
    if name == active(con):
        return tr("профиль «{p0}» уже активен", p0=name)
    d = STORE / name
    if not d.is_dir():
        return tr("профиля «{p0}» нет", p0=name)
    if _busy():
        return tr("идёт поиск, переключите профиль после него")
    old = active(con)
    save_active(con)
    for f in FILES:
        src, dst = d / f, PROFILE / f
        if src.exists():
            shutil.copy2(src, dst)
        elif dst.exists():
            dst.unlink()
    kv_set(con, "profile_active", name)
    kv_set(con, "profile_requeued", str(_swap_state(old, name, con)))
    return ""


def create(name: str, con=None) -> str:
    """Новый профиль на основе текущего (факты и стиль писем те же), дальше анкета /profile его перепишет."""
    con = con or db()
    name = name.strip()
    if not NAME.match(name):
        return tr("Название: до 20 букв, цифр, пробелов, точек и дефисов.")
    if (STORE / name).exists():
        return tr("Профиль «{p0}» уже есть.", p0=name)
    if _busy():
        return tr("идёт поиск, создайте профиль после него")
    old = active(con)
    save_active(con)
    kv_set(con, "profile_active", name)
    save_active(con)
    kv_set(con, "profile_requeued", str(_swap_state(old, name, con)))
    return ""


def write_search(search: dict, countries: list[str]) -> None:
    """profile/search.toml: настройки поиска профиля поверх config.toml (aa/core.py, load_config)."""
    q = lambda xs: "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in xs) + "]"   # noqa: E731
    s = lambda x: json.dumps(x or "", ensure_ascii=False)   # noqa: E731
    ru = [x for x in search.get("queries_ru") or [] if isinstance(x, str)][:10]
    intl = [x for x in search.get("queries") or [] if isinstance(x, str)][:8]
    inc, exc = search.get("title_include") or ".", search.get("title_exclude") or ""
    text = (
        tr("# Настройки поиска этого профиля. Составлены анкетой /profile, действуют поверх config.toml.\n# Править можно вручную или заново через /profile.\n\n[filters]\ntitle_include = {p0}\ntitle_exclude = {p1}\nats_role_include = {p2}   # сайты компаний и Arbeitnow: тот же фильтр\nats_role_exclude = {p3}\n\n[hh]\nqueries = {p4}\nkz_queries = {p5}\n\n[boards]\nru_queries = {p6}\nadzuna_queries = {p7}\n\n[salary]\ncountries = {p8}\nqueries = {p9}\n\n[telegram]\nfit_regex = {p10}\nchannels_file = \"profile/channels.txt\"   # свои каналы у профиля\n", p0=s(inc), p1=s(exc), p2=s(inc), p3=s(exc), p4=q(ru), p5=q(ru if 'KZ' in countries else []), p6=q(ru), p7=q(intl), p8=q(countries), p9=q(intl), p10=s(inc))
    )
    text = text.replace("adzuna_queries = ", 'companies_file = "profile/companies.txt"   # свои компании у профиля\nadzuna_queries = ', 1)
    (PROFILE / "search.toml").write_text(text, encoding="utf-8")
    for name, header in LISTS.items():   # пустые списки: их заполнит подбор под этот профиль
        p = PROFILE / name
        if not p.exists():
            p.write_text(header, encoding="utf-8")


def discover_in_background() -> None:
    """Подобрать каналы и компании под активный профиль сейчас (отчёты придут в бот)."""
    import subprocess
    import sys
    from .core import ROOT
    for script in ("discover_channels.py", "discover_companies.py"):
        subprocess.Popen([sys.executable, str(ROOT / "scripts" / script)], cwd=ROOT,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

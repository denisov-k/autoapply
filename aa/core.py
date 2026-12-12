"""Общие вещи: пути, конфиг, .env, логи, база SQLite, модель вакансии."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tomllib
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "db" / "jobs.db"
LOG_DIR = ROOT / "logs"
WORK_DIR = ROOT / "work"
SECRETS = ROOT / "secrets"
PROFILE = ROOT / "profile"

for d in (DB_PATH.parent, LOG_DIR, WORK_DIR, SECRETS):
    d.mkdir(parents=True, exist_ok=True)


def load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


def set_env(key: str, value: str) -> None:
    env = ROOT / ".env"
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    out, found = [], False
    for line in lines:
        if line.startswith(f"{key}="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={value}")
    env.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.environ[key] = value


def load_config() -> dict:
    with open(ROOT / "config.toml", "rb") as f:
        cfg = tomllib.load(f)
    search = PROFILE / "search.toml"   # настройки поиска активного профиля (анкета /profile, aa/profiles.py)
    if search.exists():
        try:
            with open(search, "rb") as f:
                for table, vals in tomllib.load(f).items():
                    if isinstance(vals, dict):
                        cfg.setdefault(table, {}).update(vals)
        except (OSError, tomllib.TOMLDecodeError) as e:
            logging.getLogger("aa").warning("profile/search.toml не прочитан: %s", e)
    sal = cfg.get("salary")
    if isinstance(sal, dict):   # свежие курсы валют (aa/rates.py) поверх значений из config.toml
        try:
            from .rates import merge
            sal["rates_to_rub"] = merge(sal.get("rates_to_rub") or {})
        except Exception:  # noqa: BLE001
            pass
    return cfg


# httpx на уровне INFO пишет полный адрес каждого запроса, а в адресах Telegram API есть токен бота: не пишем
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def setup_logging(name: str = "autoapply") -> logging.Logger:
    log = logging.getLogger("aa")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.FileHandler(LOG_DIR / f"{name}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)
    return log


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def strip_html(html: str | None) -> str:
    if not html:
        return ""
    text = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


@dataclass
class Vacancy:
    id: str                      # "<source>:<external id>"
    source: str                  # hh | remotive | remoteok | wwr | himalayas | habr | linkedin | tg
    url: str
    title: str
    company: str = ""
    salary_from: float | None = None
    salary_to: float | None = None
    currency: str | None = None
    salary_period: str = "month"  # month | year | hour
    location: str = ""
    remote: bool | None = None
    description: str = ""
    posted_at: str = ""
    contact: str = ""            # для tg: @username / email / ссылка
    extra: dict = field(default_factory=dict)


SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
  id TEXT PRIMARY KEY,
  source TEXT, url TEXT, title TEXT, company TEXT,
  salary_from REAL, salary_to REAL, currency TEXT, salary_period TEXT,
  location TEXT, remote INTEGER, description TEXT, posted_at TEXT, contact TEXT,
  extra TEXT,
  found_at TEXT,
  status TEXT DEFAULT 'new',      -- new | filtered | scored | rejected | queued | applied | done | skipped | failed
  status_reason TEXT,
  score INTEGER, verdict TEXT, resume_variant TEXT, lang TEXT,
  letter TEXT, brain TEXT,
  applied_at TEXT, hh_state TEXT, hh_state_at TEXT,
  tg_message_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_vac_status ON vacancies(status);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT, finished_at TEXT, stats TEXT, errors TEXT
);
CREATE TABLE IF NOT EXISTS chat_replies (
  chat_id INTEGER, message_id INTEGER, vacancy TEXT, question TEXT,
  answer TEXT, status TEXT, created_at TEXT, tg_message_id INTEGER,
  PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  run_id INTEGER,
  category TEXT,      -- captcha | auth | rate_limit | network | telegram | llm | parse | crash | other
  severity TEXT,      -- high (блокирует отклики) | medium (деградация) | low (транзиентное)
  source TEXT,        -- hh | tg | brain | run | ...
  message TEXT,
  context TEXT,       -- traceback / доп. детали
  resolved INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_inc_ts ON incidents(ts);
CREATE INDEX IF NOT EXISTS ix_inc_cat ON incidents(category);
"""


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def kv_get(con: sqlite3.Connection, k: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def kv_set(con: sqlite3.Connection, k: str, v: str) -> None:
    con.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    con.commit()


def upsert_vacancy(con: sqlite3.Connection, v: Vacancy) -> bool:
    """Добавляет вакансию, если её ещё нет. Возвращает True для новой."""
    exists = con.execute("SELECT 1 FROM vacancies WHERE id=?", (v.id,)).fetchone()
    if exists:
        return False
    # Дедуп между источниками: та же компания + то же название за последние 14 дней
    if v.company:
        dup = con.execute(
            "SELECT id FROM vacancies WHERE lower(company)=lower(?) AND lower(title)=lower(?) "
            "AND found_at > datetime('now','-14 days')",
            (v.company, v.title),
        ).fetchone()
        if dup:
            return False
    d = asdict(v)
    d["extra"] = json.dumps(d["extra"], ensure_ascii=False)
    d["remote"] = None if v.remote is None else int(v.remote)
    d["found_at"] = now_iso()
    cols = ",".join(d)
    con.execute(f"INSERT INTO vacancies({cols}) VALUES({','.join('?' * len(d))})", list(d.values()))
    return True


def set_status(con: sqlite3.Connection, vid: str, status: str, reason: str = "", **fields) -> None:
    sets = ["status=?", "status_reason=?"] + [f"{k}=?" for k in fields]
    con.execute(f"UPDATE vacancies SET {', '.join(sets)} WHERE id=?", [status, reason, *fields.values(), vid])
    con.commit()


# Классификация инцидентов: (category, severity). Порядок важен — первый совпавший маркер выигрывает.
# severity: high = блокирует отклики, medium = деградация качества/объёма, low = транзиентное.
_INCIDENT_RULES = [
    ("captcha",    "high",   ["капч", "captcha", "eoferror"]),
    ("auth",       "high",   ["нет авторизац", "авторизац", "unauthorized", "forbidden", " 401", " 403",
                              "token", "login", "не выполнен вход"]),
    ("rate_limit", "medium", ["лимит отклик", "rate limit", "ratelimit", " 429", "too many", "quota"]),
    ("telegram",   "low",    ["telegram", "getupdates", "409", "bad gateway", "conflict: terminated"]),
    ("llm",        "medium", ["ии-оценк", "ии-ответ", "brain", "anthropic", "openai", "claude", "llm"]),
    ("network",    "low",    ["timeout", "timed out", "connection", "getaddrinfo", "502", "503", "504",
                              "ssl", "readtimeout", "max retries", "proxy"]),
    ("parse",      "medium", ["0 вакансий", "источник сломал", "keyerror", "jsondecode", "parse", "selector",
                              "индекс", "not found", "none"]),
    ("crash",      "high",   ["сбой запуск", "traceback", "unhandled"]),
]


def classify_incident(text: str) -> tuple[str, str]:
    """Грубая категоризация текста ошибки для накопления статистики инцидентов."""
    low = (text or "").lower()
    for category, severity, markers in _INCIDENT_RULES:
        if any(m in low for m in markers):
            return category, severity
    return "other", "medium"


def log_incident(con: sqlite3.Connection, message: str, *, source: str = "run",
                 run_id: int | None = None, context: str | None = None,
                 category: str | None = None, severity: str | None = None) -> None:
    """Пишет структурированный инцидент. Источник можно вынести из префикса 'hh: ...'."""
    msg = (message or "").strip()
    if not msg:
        return
    if source == "run" and ":" in msg:
        head = msg.split(":", 1)[0].strip().lower()
        if 1 <= len(head) <= 12 and " " not in head:
            source = head
    if category is None:
        category, auto_sev = classify_incident(msg)
        severity = severity or auto_sev
    con.execute(
        "INSERT INTO incidents(ts, run_id, category, severity, source, message, context) "
        "VALUES(?,?,?,?,?,?,?)",
        (now_iso(), run_id, category, severity or "medium", source, msg[:500],
         (context or "")[:4000] or None),
    )
    con.commit()


def in_work_hours(cfg: dict, key: str = "work_hours_msk") -> bool:
    """Часы по Москве из [schedule]: work_hours_msk (отклики, "10-19") или chat_hours_msk (ответы HR, "9-21")."""
    from datetime import timedelta
    sched = cfg.get("schedule", {})
    start, end = (int(x) for x in sched.get(key, sched.get("work_hours_msk", "10-19")).split("-"))
    hour = datetime.now(timezone(timedelta(hours=3))).hour
    return start <= hour < end


HH_LINK_RE = re.compile(r"hh\.ru/vacancy/(\d+)")


def hh_link_id(row) -> str | None:
    """Номер вакансии hh, если пост из Telegram ссылается на hh.ru/vacancy/<id>."""
    extra = json.loads(row["extra"] or "{}")
    m = HH_LINK_RE.search(f"{extra.get('apply_url') or ''} {row['contact'] or ''} {row['description'] or ''}")
    return m.group(1) if m else None


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def apply_route(row) -> str:
    """Как откликаться на вакансию: hh (сам бот), dm (рекрутёру в Telegram), form (сайт, очередь /forms),
    email (почта из поста), none (способ не найден, смотреть пост)."""
    if row["source"] == "hh":
        return "hh"
    if row["source"] != "tg":
        ex = json.loads(row["extra"] or "{}")
        return "email" if ex.get("apply_email") else "form"   # источник дал почту для отклика (trudvsem)
    extra = json.loads(row["extra"] or "{}")
    from .tg_dm import recruiter_username
    brain = json.loads(row["brain"] or "{}") if "brain" in row.keys() else {}
    contact = f"{row['contact'] or ''} {brain.get('contact') or ''}"
    if recruiter_username(contact, extra.get("channel", "")):
        return "dm"
    if hh_link_id(row):
        return "hh"  # пост ведёт на hh.ru: бот откликнется сам через hh (crossmatch_hh)
    if extra.get("apply_url"):
        return "form"
    if EMAIL_RE.search(contact):
        return "email"
    return "none"

"""Сводки: отчёт запуска и статистика воронки."""
from __future__ import annotations

import sqlite3
from .i18n import N_, tr


CHANNELS = (("hh", "hh"), ("Telegram", "tg"), (N_("Сайты"), None))   # None = все остальные источники
GOOD = "('queued','scored','applied','tg_auto','tg_sending','mail_auto','mail_sending','done')"


def stats_text(con: sqlite3.Connection, days: int = 7) -> str:
    """Воронка за N дней в том же виде, что отчёт о прогоне: таблица по каналам, что ждёт владельца, ответы."""
    week = f"found_at > datetime('now','-{int(days)} days')"
    rows = []
    for name, src in CHANNELS:
        name = tr(name)
        cond, arg = ("source=?", (src,)) if src else ("source NOT IN ('hh','tg')", ())

        def one(extra: str) -> int:
            return con.execute(f"SELECT count(*) FROM vacancies WHERE {cond} AND {extra}", arg).fetchone()[0]

        rows.append((name, one(week), one(f"{week} AND status IN {GOOD}"),
                     one(f"applied_at > datetime('now','-{int(days)} days') AND status IN ('applied','done')"),
                     one("status IN ('queued','scored','tg_auto','mail_auto')")))
    table = [tr("Канал     Найдено Подошло Ушло Ждёт   ")]
    table += [f"{n:<9}{a:>8}{b:>8}{c:>5}{d:>5}" for n, a, b, c, d in rows]
    table.append(f"{tr("Итого"):<9}" + "".join(f"{sum(r[i] for r in rows):>{w}}" for i, w in ((1, 8), (2, 8), (3, 5), (4, 5))))
    st = dict(con.execute("SELECT hh_state, count(*) FROM vacancies WHERE hh_state IS NOT NULL GROUP BY 1").fetchall())
    inv = st.get("invitation", 0) + st.get("interview", 0)
    fast = con.execute("SELECT count(*) FROM vacancies WHERE hh_state='discard' "
                       "AND (julianday(hh_state_at)-julianday(applied_at))*24 < 2").fetchone()[0]
    drafts = con.execute("SELECT count(*) FROM chat_replies WHERE status='pending'").fetchone()[0]
    lines = [tr("📊 <b>Статистика за {p0} дней</b>", p0=days), "<pre>" + "\n".join(table) + "</pre>",
             tr("Найдено: все новые вакансии. Подошло: прошли оценку. Ушло: отклик отправлен. Ждёт: в очереди сейчас."),
             tr("\n<b>Ответы на hh</b>"),
             tr("Без ответа {p0} · приглашений {p1} · отказов {p2}", p0=st.get('response', 0), p1=inv, p2=st.get('discard', 0))
             + (tr(" (из них автоотказ в первые 2 часа: {p0})", p0=fast) if fast else "")]
    if drafts:
        lines.append(tr("Ответов HR ждут вашего подтверждения: {p0}", p0=drafts))
    return "\n".join(lines)


def incidents_text(con: sqlite3.Connection, days: int = 7, limit: int = 15) -> str:
    """Журнал инцидентов за N дней: сводка по категориям + последние записи. Для периодического разбора."""
    window = f"ts > datetime('now','-{int(days)} days')"
    total = con.execute(f"SELECT count(*) FROM incidents WHERE {window}").fetchone()[0]
    lines = [tr("🧯 <b>Инциденты за {p0} дн.</b> (всего {p1})", p0=days, p1=total)]
    if not total:
        lines.append(tr("Чисто — ни одного инцидента 🎉"))
        return "\n".join(lines)
    by_cat = con.execute(
        f"SELECT category, severity, count(*) c, max(ts) last FROM incidents WHERE {window} "
        "GROUP BY category ORDER BY c DESC"
    ).fetchall()
    sev_icon = {"high": "🔴", "medium": "🟡", "low": "⚪"}
    lines.append(tr("\n<b>По категориям:</b>"))
    for r in by_cat:
        lines.append(tr("{p0} {p1}: {p2} (посл. {p3})", p0=sev_icon.get(r['severity'], '•'), p1=r['category'], p2=r['c'], p3=r['last'][:16]))
    recent = con.execute(
        f"SELECT ts, category, source, message FROM incidents WHERE {window} ORDER BY ts DESC LIMIT {int(limit)}"
    ).fetchall()
    lines.append(tr("\n<b>Последние:</b>"))
    for r in recent:
        lines.append(f"{r['ts'][:16]} [{r['category']}/{r['source']}] {r['message'][:120]}")
    return "\n".join(lines)

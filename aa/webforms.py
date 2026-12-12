"""Отклики через формы на сайтах с сервера: Claude Code + headless Chromium (Playwright MCP).

Берёт вакансии из очереди форм (/forms), по одной запускает `claude -p` с браузером и инструкцией
prompts/server_forms.md. Неизвестные вопросы Claude задаёт владельцу через бот (scripts/ask_owner.py),
ответы копятся в profile/answers.md. Входы на сайты делает browser/site_login.mjs (Claude паролей не видит).
Что сервер сделать не может (капча без картинки, Cloudflare, нет входа), остаётся в очереди для Chrome владельца.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from . import boards, bot, mail
from .core import EMAIL_RE, ROOT, db, load_config, now_iso, set_status
from .i18n import N_, tr

log = logging.getLogger("aa.webforms")
SHOTS = ROOT / "work" / "forms"
UPLOAD = SHOTS / "upload"
LOCK = ROOT / "work" / "forms.lock"
MAX_TRIES = 3
# Сайты, где нужен вход. Хост → имя сайта для browser/site_login.mjs
LOGIN_SITES = {"getmatch.ru": "getmatch", "career.habr.com": "habr", "u.habr.com": "habr"}
AUTO_LOGIN = {"getmatch"}   # входит сам по коду из письма; остальные — владелец через remote_login.mjs
# Финальные статусы: вакансия уходит из очереди сервера
CHROME = {"captcha", "blocked", "login", "no_form"}   # остаётся владельцу (Chrome / вручную)


def _cfg() -> dict:
    return load_config().get("forms", {})


def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").removeprefix("www.")


def _extra(r) -> dict:
    return json.loads(r["extra"] or "{}")


def _save_extra(con, vid: str, extra: dict) -> None:
    con.execute("UPDATE vacancies SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), vid))
    con.commit()


def _uploads() -> dict[str, str]:
    """Резюме под именами, которые увидит работодатель (имя файла = имя при загрузке)."""
    from .tg_dm import resume_files, resume_for
    UPLOAD.mkdir(parents=True, exist_ok=True)
    out = {}
    for lang in sorted(resume_files()):
        path, name = resume_for(lang)
        if path:
            dst = UPLOAD / name
            if not dst.exists() or dst.stat().st_mtime < path.stat().st_mtime:
                shutil.copy2(path, dst)
            out[lang] = str(dst)
    return out


def _contacts() -> str:
    lines = []
    for k, label in (("SMTP_NAME_EN", tr("Имя латиницей")), ("SMTP_NAME_RU", tr("Имя кириллицей"))):
        if os.environ.get(k):
            lines.append(f"{label}: {os.environ[k]}")
    mail = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")
    if mail:
        lines.append(tr("Почта: {p0}", p0=mail))
    return "\n".join(lines) or tr("нет (спросить владельца)")


def _site_login(cmd: str, site: str) -> bool:
    try:
        r = subprocess.run(["node", str(ROOT / "browser" / "site_login.mjs"), cmd, site], cwd=ROOT,
                           capture_output=True, text=True, timeout=400)
        log.info("site_login %s %s: %s %s", cmd, site, r.returncode, (r.stdout + r.stderr).strip()[:300])
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log.warning("site_login %s %s: %s", cmd, site, e)
        return False


def _ensure_login(site: str, cache: dict, dry: bool = False) -> bool:
    if site in cache:
        return cache[site]
    ok = _site_login("check", site) or (not dry and site in AUTO_LOGIN and _site_login("login", site))
    cache[site] = ok
    if dry:
        return ok
    if ok:
        bot.alert_clear(f"login_{site}")
    elif site in AUTO_LOGIN:
        bot.alert_once(f"login_{site}", tr("🔑 Не получилось войти в {p0} с сервера (вход по коду). Формы {p1} пока остаются для Chrome. Проверьте почту в .env (scripts/mail_setup.py) или напишите Claude.", p0=site, p1=site), hours=24)
    else:
        bot.alert_once(f"login_{site}", tr("🔑 Нет входа в {p0} в браузере сервера, эти формы остаются для Chrome. Войти: скажите Claude «войди в Хабр на сервере».", p0=site), hours=72)
    return ok


def _prompt(r, dry: bool, files: dict[str, str]) -> str:
    from . import brain
    from .owner import ANSWERS
    ex = _extra(r)
    answers = ANSWERS.read_text(encoding="utf-8") if ANSWERS.exists() else tr("(пока пусто)")
    item = {"id": f"v{r['rowid']}", "company": r["company"], "title": r["title"], "url": r["url"],
            "apply_url": ex.get("apply_url") or r["url"], "lang": r["lang"], "location": r["location"],
            "source": r["source"], "letter": r["letter"] or ""}
    return (
        (ROOT / "prompts" / "server_forms.md").read_text(encoding="utf-8")
        + tr("\n\n===== Режим =====\n{p0}\n", p0='ПРОБНЫЙ: форму НЕ отправлять, владельца не спрашивать' if dry else 'БОЕВОЙ: отправить форму')
        + (tr("ПРОВЕРКА ЗАПОЛНЕНИЯ: пункт 3 (подходит ли вакансия) пропусти, заполни форму целиком.\n")
           if dry and os.environ.get("AA_FORMS_FORCE") else "")
        + tr("\n===== Вакансия =====\n{p0}\n", p0=json.dumps(item, ensure_ascii=False, indent=1))
        + tr("\n===== Описание вакансии (из базы, может быть неполным) =====\n{p0}\n", p0=(r['description'] or '')[:3000])
        + tr("\n===== Контакты =====\n{p0}\n", p0=_contacts())
        + tr("\n===== Файлы =====\n") + "".join(tr("резюме, язык {p0}: {p1}\n", p0=k, p1=v) for k, v in files.items())
        + tr("\n===== answers.md (ответы владельца) =====\n{p0}\n\n{p1}\n", p0=answers, p1=brain._profile()))


def _mcp_config() -> str:
    """Настройки браузера для Claude. Пути /app/ (Docker) заменяются на папку проекта. [forms] headed = true:
    браузер с окном (для домашнего компьютера), [forms] browser = "chrome": установленный Chrome вместо Chromium."""
    cfg = json.loads((ROOT / "browser" / "forms_mcp.json").read_text(encoding="utf-8"))
    srv = cfg["mcpServers"]["browser"]
    root = str(ROOT).replace("\\", "/").rstrip("/") + "/"
    args = [a.replace("/app/", root) if a.startswith("/app/") else a for a in srv["args"]]
    f = _cfg()
    if f.get("headed"):
        out, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a == "--executable-path":   # headless-shell не умеет окно
                skip = True
            elif a != "--headless":
                out.append(a)
        args = out
    if f.get("browser") and "--browser" in args:
        args[args.index("--browser") + 1] = f["browser"]
    srv["args"] = args
    path = ROOT / "work" / "forms_mcp.json"
    path.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return str(path)


def _claude(prompt: str, tag: str, timeout: int) -> dict:
    from . import brain, llm
    r = llm.run(prompt, f"form_{tag}", timeout=timeout, mcp_config=_mcp_config(), model=_cfg().get("model"),
                tools=["mcp__browser__*,Bash(python scripts/ask_owner.py:*)"], check=False,
                env={"BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "600000"})
    if not r.ok:
        return {"status": "error", "reason": f"claude: {r.error[:200]}"}
    try:
        res = brain._extract_json(r.text)
    except Exception:  # noqa: BLE001
        return {"status": "error", "reason": tr("в ответе Claude нет JSON")}
    if not isinstance(res, dict):
        return {"status": "error", "reason": tr("ответ не объект")}
    res["cost"] = r.cost
    return res


def _items(only: str = "") -> list:
    from run import forms_list   # noqa: PLC0415 — общий список очереди форм
    con = db()
    out = []
    if only.startswith("v"):   # одна вакансия по id, даже не из очереди (проверка на конкретной форме)
        r = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (only[1:],)).fetchone()
        return [r] if r else []
    for it in forms_list():
        if it["kind"] != "vacancy" or (only and it["id"] != only):
            continue
        r = con.execute("SELECT rowid,* FROM vacancies WHERE rowid=?", (it["id"][1:],)).fetchone()
        ex = _extra(r)
        if not only and (ex.get("form_route") == "chrome" or ex.get("form_tries", 0) >= MAX_TRIES):
            continue
        out.append(r)
    return out


def _cleanup() -> None:
    """Снимки страниц и логи браузера: день; скриншоты форм: две недели."""
    now = time.time()
    for f in SHOTS.glob("*"):
        if f.is_file():
            keep = 14 * 86400 if f.suffix == ".png" else 86400
            if now - f.stat().st_mtime > keep:
                f.unlink(missing_ok=True)


def _busy() -> bool:
    run_lock = ROOT / "work" / "run.lock"
    return run_lock.exists() and time.time() - run_lock.stat().st_mtime < 3 * 3600


def run(dry: bool = False, limit: int | None = None, only: str = "") -> list[dict]:
    """Пройти очередь форм. Возвращает результаты (для отчёта и проверки)."""
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600:
        log.info("forms: уже идёт")
        return []
    if _busy() and not only:
        log.info("forms: идёт run, пропускаю")
        return []
    LOCK.write_text(str(os.getpid()))
    results: list[dict] = []
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        _cleanup()
        files = _uploads()
        logins: dict[str, bool] = {}
        limit = limit or int(_cfg().get("per_run", 5))
        con = db()
        for r in _items(only)[:limit]:
            ex = _extra(r)
            url = ex.get("apply_url") or r["url"]
            plat = ex.get("platform_apply") or boards.platform_of(url)
            if plat:   # отклик внутри площадки: правила запрещают автоматизацию, отправляет владелец
                ex.update(platform_apply=plat, form_route="chrome",
                          form_last={"status": "platform", "reason": plat, "at": now_iso()})
                _save_extra(con, r["id"], ex)
                results.append({"id": f"v{r['rowid']}", "status": "platform", "reason": plat,
                                "company": r["company"], "title": r["title"]})
                continue
            site = LOGIN_SITES.get(_host(url)) or LOGIN_SITES.get(_host(r["url"]))
            if site and not _ensure_login(site, logins, dry):
                results.append({"id": f"v{r['rowid']}", "status": "login", "reason": tr("нет входа в {p0}", p0=site),
                                "company": r["company"], "title": r["title"]})
                continue
            t0 = time.time()
            try:
                res = _claude(_prompt(r, dry, files), f"v{r['rowid']}", timeout=int(_cfg().get("timeout", 1500)))
            except subprocess.TimeoutExpired:
                res = {"status": "error", "reason": tr("не уложился по времени")}
            res.update(id=f"v{r['rowid']}", company=r["company"], title=r["title"], took=int(time.time() - t0))
            results.append(res)
            if not dry:
                _apply(con, r, res)
        if not dry:
            _report(results)
    finally:
        LOCK.unlink(missing_ok=True)
    return results


def _apply(con, r, res: dict) -> None:
    st, reason = res.get("status"), (res.get("reason") or "")[:300]
    ex = _extra(r)
    ex["form_last"] = {"status": st, "reason": reason, "at": now_iso()}
    if res.get("form_url"):
        ex["form_url"] = res["form_url"]
    if st == "submitted":
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "done", "форма отправлена с сервера", applied_at=now_iso())
    elif st == "already":
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "done", "отклик уже был (сайт так показывает)")
    elif st == "email" and EMAIL_RE.fullmatch((res.get("email") or "").strip()) and mail.auto_send(load_config()):
        _save_extra(con, r["id"], ex)
        res["reason"] = mail.queue(con, con.execute("SELECT rowid,* FROM vacancies WHERE id=?", (r["id"],)).fetchone(),
                                   to=res["email"].strip())
    elif st in ("closed", "unsuitable"):
        _save_extra(con, r["id"], ex)
        set_status(con, r["id"], "skipped", f"форма: {reason or st}")
    elif st in CHROME or st == "email":   # email сюда, если почта не настроена или auto_send выключен
        ex["form_route"] = "chrome"
        _save_extra(con, r["id"], ex)
    else:   # need_owner, error, ready: попробуем ещё
        ex["form_tries"] = ex.get("form_tries", 0) + 1
        if ex["form_tries"] >= MAX_TRIES:
            ex["form_route"] = "chrome"
        _save_extra(con, r["id"], ex)


LABEL = {"platform": N_("🏢 отклик на площадке, отправьте сами"), "submitted": N_("📨 отправлено"), "already": N_("✔️ отклик уже был"), "closed": N_("🚫 закрыта"), "unsuitable": N_("⏭ не подошла"),
         "captcha": N_("🧩 капча, в Chrome"), "blocked": N_("🛡 защита от ботов, в Chrome"), "login": N_("🔑 нужен вход, в Chrome"),
         "no_form": N_("✉️ без формы, вручную"), "email": N_("📧 по почте"), "need_owner": N_("❓ жду ваш ответ"), "error": N_("⚠️ ошибка")}


def _report(results: list[dict]) -> None:
    for res in results:
        if res.get("status") == "submitted":
            shot = SHOTS / Path(res.get("screenshot") or "").name if res.get("screenshot") else None
            cap = tr("📨 <b>Отправил форму</b>: {p0} — {p1}", p0=bot._e(res['title']), p1=bot._e(res['company']))
            if shot and shot.is_file():
                bot.send_photo(shot.read_bytes(), cap, html_caption=True)
            else:
                bot.send(cap)
    rest = [r for r in results if r.get("status") != "submitted"]
    if rest:
        bot.send(tr("📝 <b>Формы с сервера</b>\n") + "\n".join(
            f"• {tr(LABEL.get(r.get('status')) or r.get('status') or '')}: {bot._e(r['title'][:60])} — {bot._e(r['company'])}"
            + (f" ({bot._e(r.get('reason', '')[:120])})" if r.get("reason") else "") for r in rest))

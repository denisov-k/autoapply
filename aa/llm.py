"""Один клиент языковой модели для всего проекта.

Сейчас провайдер один: Claude Code CLI (`claude -p`), вход по подписке. Все вызовы идут через run(): оценка вакансий
и письма (aa/brain.py), формы на сайтах (aa/webforms.py), чат с ботом (aa/bot.py), поиск каналов и компаний
(scripts/). Здесь же журнал последних запросов и ответов (work/last_prompt_<tag>.txt, last_answer_<tag>.txt) и
предупреждения владельцу, если слетел вход или кончились лимиты. Другой провайдер добавляется здесь же.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .core import ROOT, WORK_DIR
from .i18n import tr

log = logging.getLogger("aa.llm")
_AUTH_RE = re.compile(r"/login|log ?in|logged out|not authenticated|authenticat|unauthori[sz]ed|\b401\b|invalid api key|oauth|token.{0,20}expired", re.I)
_LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|quota|\b429\b|out of (credits|usage)", re.I)


class LLMError(RuntimeError):
    pass


@dataclass
class Result:
    ok: bool
    text: str = ""
    error: str = ""
    cost: float | None = None
    raw: dict = field(default_factory=dict)


def exe() -> str | None:
    return (os.environ.get("AA_CLAUDE_EXE") or shutil.which("claude") or shutil.which("claude.cmd")
            or next((str(p) for p in (Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd",
                                      Path.home() / ".local" / "bin" / "claude", Path("/usr/bin/claude"))
                     if p.exists()), None))


def health(failed: bool, text: str) -> None:
    """Слетел вход в Claude или кончились лимиты → предупреждение владельцу в бот."""
    try:
        from . import bot
        if not failed:
            bot.alert_clear("claude_login")
            bot.alert_clear("claude_limit")
        elif _AUTH_RE.search(text):
            bot.alert_once("claude_login", tr("🔑 <b>Слетел вход в Claude на сервере</b>. Оценка вакансий, письма и ответы HR остановлены. Нужно войти заново: claude → /login в терминале сервера."))
        elif _LIMIT_RE.search(text):
            bot.alert_once("claude_limit", tr("⏳ <b>Кончились лимиты Claude</b>. Прогоны продолжатся, когда лимиты обновятся. Если повторяется, можно перевести оценку вакансий на Sonnet."), hours=12)
    except Exception:  # noqa: BLE001
        log.exception("claude health alert")


def run(prompt: str, tag: str, *, timeout: int = 1200, tools: str | list[str] | None = None,
        mcp_config: str | None = None, model: str | None = None, cont: bool = False, cwd: Path | None = None,
        env: dict | None = None, check: bool = True, health_check: bool = True) -> Result:
    """Один вызов модели. tools: разрешённые инструменты; mcp_config: свои MCP-серверы (только они);
    cont: продолжить прошлый разговор в этой папке; check: бросить LLMError при неудаче."""
    path = exe()
    if not path:
        if check:
            raise LLMError("claude CLI не найден в PATH")
        return Result(False, error=tr("claude CLI не найден в PATH"))
    cmd = [path, "-p", "--output-format", "json"]
    if cont:
        cmd.append("--continue")
    if mcp_config:
        cmd += ["--mcp-config", mcp_config, "--strict-mcp-config"]
    if tools:
        cmd += ["--allowedTools", *(tools.split() if isinstance(tools, str) and " " in tools else
                                    [tools] if isinstance(tools, str) else tools)]
    if model:
        cmd += ["--model", model]
    (WORK_DIR / f"last_prompt_{tag}.txt").write_text(prompt, encoding="utf-8")
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
                              cwd=cwd or ROOT, env={**os.environ, **(env or {})})
    except (subprocess.SubprocessError, OSError) as e:
        if check:
            raise LLMError(f"claude: {e}") from e
        return Result(False, error=str(e))
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = {}
    result = data.get("result", "") if isinstance(data, dict) else ""
    failed = proc.returncode != 0 or bool(isinstance(data, dict) and data.get("is_error"))
    if health_check:   # перевод интерфейса не трогает предупреждения: иначе сбой перевода переводил бы сам себя
        health(failed, f"{proc.stderr} {result if failed else ''}")
    (WORK_DIR / f"last_answer_{tag}.txt").write_text(result or proc.stderr or proc.stdout, encoding="utf-8")
    if failed:
        err = f"claude -p exit {proc.returncode}: {(proc.stderr or str(result))[:500]}"
        if check:
            raise LLMError(err)
        return Result(False, text=result, error=err, raw=data if isinstance(data, dict) else {})
    return Result(True, text=result or proc.stdout, cost=data.get("total_cost_usd") if isinstance(data, dict) else None,
                  raw=data if isinstance(data, dict) else {})

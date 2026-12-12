"""Курсы валют к рублю из open.er-api.com (бесплатно, без ключа, обновляются раз в сутки).

Rates By Exchange Rate API: https://www.exchangerate-api.com
run раз в день скачивает курсы в kv fx_rates; load_config подставляет их в [salary] rates_to_rub поверх значений
из config.toml. Значения из config.toml остаются запасными: для валют, которых нет в ответе, и если сайт недоступен.
Курсы старше недели: предупреждение в бот.
"""
from __future__ import annotations

import json
import logging
import time
from .i18n import tr

log = logging.getLogger("aa.rates")
URL = "https://open.er-api.com/v6/latest/RUB"
EVERY = 86400
STALE = 7 * 86400
ALIASES = {"RUR": "RUB", "BYR": "BYN"}   # hh пишет старые коды: RUR (рубль), BYR (белорусский рубль, сейчас BYN)
_CACHE: list = [0.0, {}]


def live(con=None) -> dict:
    """{'USD': 80.1, ...}: рублей за единицу валюты. Пусто, если курсы ещё не скачивались."""
    if time.time() - _CACHE[0] < 600 and con is None:
        return _CACHE[1]
    from .core import db, kv_get
    try:
        data = json.loads(kv_get(con or db(), "fx_rates", "") or "{}")
    except Exception:  # noqa: BLE001
        data = {}
    _CACHE[:] = [time.time(), data]
    return data


def merge(config_rates: dict) -> dict:
    """Курсы из config.toml, поверх них свежие (для каждого кода из config и всех остальных валют)."""
    fx = live()
    out = dict(fx)
    for code, v in config_rates.items():
        out[code] = fx.get(ALIASES.get(code, code), v)
    for alias, real in ALIASES.items():
        if real in fx:
            out[alias] = fx[real]
    out["RUB"] = out["RUR"] = 1
    return out


def update(force: bool = False) -> str:
    """Из run: скачать курсы раз в сутки. Возвращает '' или текст ошибки."""
    import httpx

    from . import bot
    from .core import db, kv_get, kv_set
    con = db()
    at = float(kv_get(con, "fx_at", "0") or 0)
    if not force and time.time() - at < EVERY:
        return ""
    try:
        r = httpx.get(URL, timeout=30)
        r.raise_for_status()
        d = r.json()
        if d.get("result") != "success":
            raise RuntimeError(d.get("error-type") or "ответ без курсов")
        rates = {k: round(1 / v, 6) for k, v in (d.get("rates") or {}).items() if v}
        if "USD" not in rates:
            raise RuntimeError("в ответе нет USD")
        kv_set(con, "fx_rates", json.dumps(rates))
        kv_set(con, "fx_at", str(time.time()))
        _CACHE[0] = 0
        bot.alert_clear("fx_stale")
        return ""
    except Exception as e:  # noqa: BLE001
        log.warning("курсы валют: %s", e)
        if at and time.time() - at > STALE:
            bot.alert_once("fx_stale", tr("💱 Курсы валют не обновлялись {p0} дн. (open.er-api.com: {p1}). Пороги зарплаты считаются по старым.", p0=int((time.time() - at) // 86400), p1=type(e).__name__),
                           hours=72)
        return tr("курсы валют: {p0}", p0=e)

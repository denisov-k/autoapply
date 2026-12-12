"""Вход в hh.ru по одноразовому коду через бота: код из SMS (или письма) и капчу бот спрашивает в чате.

Запускает бот из /setup (кнопка «Войти в hh»): python scripts/hh_login.py --bot <телефон или почта>.
Внутри обычный вход hh-applicant-tool (как `hh-applicant-tool -c secrets/hh auth`), только вопросы вместо
терминала приходят в бот. Капчу hh присылает картинкой (aa/hh.py, _captcha_via_bot).
"""
import builtins
import html
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import db, kv_get, kv_set, load_env  # noqa: E402

load_env()
from aa import bot, hh  # noqa: E402
from aa.i18n import tr  # noqa: E402

CODE_WAIT = 600


def ask_code(prompt: str = "") -> str:
    """Вместо input(): бот просит код и ждёт ответ (его кладёт в kv мастер настройки)."""
    con = db()
    kv_set(con, "setup_hh_code", "")
    kv_set(con, "await_edit", "w:hh_code")
    where = tr("на почту") if "Email" in prompt else tr("по SMS")
    bot.send(tr("📱 hh отправил код {p0}. Пришлите его сюда, сообщение с кодом я удалю. Жду 10 минут.", p0=where))
    deadline = time.time() + CODE_WAIT
    while time.time() < deadline:
        code = kv_get(con, "setup_hh_code", "")
        if code:
            kv_set(con, "setup_hh_code", "")
            return code
        time.sleep(2)
    if kv_get(con, "await_edit", "") == "w:hh_code":
        kv_set(con, "await_edit", "")
    raise EOFError("код не пришёл")


class Errors(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.msgs = []

    def emit(self, record):
        self.msgs.append(record.getMessage()[:300])


def main() -> int:
    username = sys.argv[-1] if len(sys.argv) > 2 else ""
    if not username or username == "--bot":
        bot.send(tr("❌ Не указан телефон или почта для входа в hh. Попробуйте ещё раз: /setup"))
        return 1
    builtins.input = ask_code
    errors = Errors()
    logging.getLogger().addHandler(errors)
    t = hh.tool()
    bot.send(tr("🔑 Вхожу в hh.ru, это до минуты..."))
    try:
        rc = t.run(["-c", str(hh.HH_CONFIG), "auth", username])
    except Exception as e:  # noqa: BLE001
        rc, errors.msgs = 1, errors.msgs + [f"{type(e).__name__}: {e}"]
    if rc in (None, 0) and hh.is_logged_in(hh.tool()):
        kv_set(db(), "hh_login_fails", "0")
        bot.alert_clear("hh_login")
        bot.send(tr("✅ Вход в hh.ru выполнен. Отклики и ответы HR на hh снова работают."))
        return 0
    why = html.escape(errors.msgs[-1] if errors.msgs else tr("без подробностей"))
    bot.send(tr("❌ Войти в hh не получилось: {p0}\nПопробовать ещё раз: /setup. Если hh снова откажет, войдите в терминале: <code>hh-applicant-tool -c secrets/hh auth</code>", p0=why))
    return 1


if __name__ == "__main__":
    sys.exit(main())

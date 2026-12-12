"""Вход в ваш аккаунт Telegram (для писем рекрутерам) по QR-коду.

Запуск в терминале: .venv/bin/python scripts/tg_login.py   (QR рисуется прямо в терминале)
Через бота: кнопка «Подключить Telegram» в /setup запускает этот скрипт с --bot: QR приходит картинкой в бот,
пароль двухэтапной проверки бот спрашивает в чате.
Telegram на телефоне: Настройки > Устройства > Подключить устройство > отсканировать QR.
Сессия сохраняется в secrets/tg_user.session. Не запускайте одну сессию в двух местах одновременно.
"""
import getpass
import io
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import db, kv_get, kv_set, load_env  # noqa: E402

load_env()
from aa import bot, tg_dm  # noqa: E402
from aa.i18n import tr  # noqa: E402
from telethon import errors  # noqa: E402

BOT = "--bot" in sys.argv


def say(text: str) -> None:
    if text:
        bot.send(text) if BOT else print(text)


def show_qr(url: str):
    import qrcode
    if not BOT:
        q = qrcode.QRCode(border=1)
        q.add_data(url)
        q.print_ascii(invert=True)
        print(tr("\nTelegram на телефоне: Настройки > Устройства > Подключить устройство, отсканируйте код.\n"))
        return None
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    return bot.send_photo(buf.getvalue(), tr("Telegram на телефоне: Настройки → Устройства → Подключить устройство, отсканируйте этот код. Он действует 2 минуты."))


def ask_password() -> str:
    if not BOT:
        return getpass.getpass(tr("Пароль двухэтапной проверки: "))
    con = db()
    kv_set(con, "setup_tg_2fa", "")
    kv_set(con, "await_edit", "w:tg_2fa")
    bot.send(tr("🔐 У аккаунта включена двухэтапная проверка. Пришлите облачный пароль Telegram, сообщение с ним я удалю из чата. Жду 5 минут."))
    for _ in range(150):
        pw = kv_get(con, "setup_tg_2fa", "")
        if pw:
            kv_set(con, "setup_tg_2fa", "")
            return pw
        time.sleep(2)
    raise TimeoutError("пароль не пришёл")


def drop(mid) -> None:
    if BOT and mid:
        try:
            bot._api("deleteMessage", chat_id=bot.chat_id(), message_id=mid)
        except Exception:  # noqa: BLE001
            pass


if not tg_dm.configured():
    say(tr("Нет TG_API_ID / TG_API_HASH (получить на https://my.telegram.org; в боте: /setup)"))
    sys.exit(1)

try:
    with tg_dm.client() as c:
        if not c.is_user_authorized():
            for attempt in range(3 if BOT else 100):
                qr = c.qr_login()
                mid = show_qr(qr.url)
                try:
                    qr.wait(timeout=110)
                    drop(mid)
                    break
                except errors.SessionPasswordNeededError:
                    drop(mid)
                    c.sign_in(password=ask_password())
                    break
                except TimeoutError:
                    drop(mid)
                    say(tr("Код устарел, показываю новый...") if attempt < 2 or not BOT else "")
            else:
                say(tr("QR так и не отсканировали. Попробовать ещё раз: /setup"))
                sys.exit(1)
        me = c.get_me()
        say(tr("✈️ Готово: вошли в Telegram как {p0} (@{p1}).", p0=me.first_name, p1=me.username))
except Exception as e:  # noqa: BLE001
    say(tr("❌ Вход в Telegram не удался: {p0}: {p1}. Попробовать ещё раз: /setup", p0=type(e).__name__, p1=e))
    sys.exit(1)

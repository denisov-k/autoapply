"""Подключение почты для откликов (SMTP). Спрашивает адрес и пароль приложения, проверяет вход,
сохраняет в .env и отправляет тестовое письмо на ваш же адрес.

Запуск: python scripts/mail_setup.py
Пароль приложения (не основной пароль от почты):
  iCloud  — account.apple.com > Вход и безопасность > Пароли приложений
  Gmail   — myaccount.google.com/apppasswords
  Яндекс  — id.yandex.ru > Безопасность > Пароли приложений
"""
import getpass
import os
import sys
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aa.core import load_env, set_env  # noqa: E402

load_env()
from aa import mail  # noqa: E402
from aa.i18n import tr  # noqa: E402

HOSTS = {"icloud.com": "smtp.mail.me.com", "me.com": "smtp.mail.me.com", "mac.com": "smtp.mail.me.com",
         "gmail.com": "smtp.gmail.com", "yandex.ru": "smtp.yandex.ru", "ya.ru": "smtp.yandex.ru", "mail.ru": "smtp.mail.ru"}


def ask(prompt: str, default: str = "") -> str:
    v = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    return v or default


user = ask(tr("Адрес почты, с которой отправлять отклики"), os.environ.get("SMTP_USER", ""))
if "@" not in user:
    sys.exit(tr("Нужен адрес вида name@example.com"))
host = ask(tr("SMTP-сервер"), os.environ.get("SMTP_HOST") or HOSTS.get(user.split("@")[-1].lower(), ""))
port = ask(tr("Порт"), os.environ.get("SMTP_PORT", "587"))
password = getpass.getpass("Пароль приложения (ввод не отображается): ").strip()
if not (host and password):
    sys.exit(tr("Сервер и пароль обязательны"))

os.environ.update(SMTP_HOST=host, SMTP_PORT=port, SMTP_USER=user, SMTP_PASSWORD=password)
try:
    mail.check_login()
except Exception as e:  # noqa: BLE001
    sys.exit(tr("Вход не удался: {p0}: {p1}\nНичего не сохранено. Проверьте, что это пароль приложения, а не основной пароль.", p0=type(e).__name__, p1=e))

name_ru = ask(tr("Имя отправителя для русских писем"), os.environ.get("SMTP_NAME_RU", ""))
name_en = ask(tr("Имя отправителя для английских писем"), os.environ.get("SMTP_NAME_EN", ""))
for k, v in (("SMTP_HOST", host), ("SMTP_PORT", port), ("SMTP_USER", user), ("SMTP_PASSWORD", password),
             ("SMTP_NAME_RU", name_ru), ("SMTP_NAME_EN", name_en)):
    set_env(k, v)

msg = EmailMessage()
msg["From"], msg["To"], msg["Subject"] = user, user, tr("autoapply: почта подключена")
msg.set_content(tr("Тестовое письмо. Отклики на почту теперь можно отправлять кнопкой в меню бота."))
s = mail._connect()
s.send_message(msg)
s.quit()
print(tr("\nГотово: вход работает, настройки сохранены, тестовое письмо отправлено на {p0}.", p0=user))

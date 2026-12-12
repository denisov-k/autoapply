"""Маршрутизация бота: команды, ожидания ответа (секреты, ответы в формы), задачи для Claude, кнопки."""
from unittest import mock

from base import TempEnv

from aa import bot, core


def msg(text="", **kw):
    return {"text": text, "chat": {"id": 1}, "message_id": 10, **kw}


class Router(TempEnv):
    def setUp(self):
        super().setUp()
        self.sent, self.api = [], []
        self._patches += [mock.patch.object(bot, "send", lambda t, b=None: self.sent.append(t)),
                          mock.patch.object(bot, "_api", lambda method, **kw: self.api.append(method) or {}),
                          mock.patch.object(bot, "_start_claude", lambda t, new: self.sent.append(f"CLAUDE:{t}"))]
        for p in self._patches[-3:]:
            p.start()
        self.con = core.db()

    def test_longer_prefix_wins(self):
        names = [p for p, _ in bot.COMMANDS]
        self.assertLess(names.index("/profiles"), names.index("/profile"))
        with mock.patch("aa.profile_wizard.start") as start:
            bot._handle_text(msg("/profile"))
        start.assert_called_once()

    def test_plain_text_goes_to_claude(self):
        bot._handle_text(msg("найди мне каналы"))
        self.assertEqual(self.sent, ["CLAUDE:найди мне каналы"])

    def test_secret_await_deletes_message_and_skips_forms(self):
        core.kv_set(self.con, "await_edit", "w:mail_pass")
        with mock.patch("aa.setup_wizard.on_text") as on_text, mock.patch("aa.owner.take_reply") as take:
            bot._handle_text(msg("app-password"))
        on_text.assert_called_once_with("mail_pass", "app-password")
        take.assert_not_called()                       # пароль не уходит в ответ на вопрос из формы
        self.assertIn("deleteMessage", self.api)
        self.assertEqual(core.kv_get(self.con, "await_edit"), "")

    def test_non_secret_await(self):
        core.kv_set(self.con, "await_edit", "s:")
        with mock.patch("aa.salary.on_text", return_value="ok") as on_text, mock.patch("aa.owner.take_reply", return_value=None):
            bot._handle_text(msg("300000"))
        on_text.assert_called_once()
        self.assertNotIn("deleteMessage", self.api)

    def test_unknown_await_is_reset(self):
        core.kv_set(self.con, "await_edit", "zz:1")
        with mock.patch("aa.owner.take_reply", return_value=None):
            bot._handle_text(msg("привет"))
        self.assertEqual(core.kv_get(self.con, "await_edit"), "")
        self.assertEqual(self.sent, ["CLAUDE:привет"])

    def test_document_only_when_waiting_resume(self):
        bot._handle_text(msg(document={"file_id": "x", "file_name": "cv.pdf"}))
        self.assertIn("/facts", self.sent[-1])

    def test_callback_dispatch(self):
        with mock.patch("aa.setup_wizard.on_button", return_value="готово") as on_button:
            bot._handle_callback({"id": "1", "data": "w:prs:основной", "message": {"chat": {"id": 1}, "message_id": 5}})
        on_button.assert_called_once_with("prs", "основной")
        self.assertIn("answerCallbackQuery", self.api)


class Language(TempEnv):
    def setUp(self):
        super().setUp()
        from aa import i18n
        self.i18n = i18n
        for p in (mock.patch.object(i18n, "LOCAL_DIR", self.tmp / "loc"), mock.patch.object(i18n, "REPO_DIR", self.tmp / "repo"),
                  mock.patch.dict(i18n._cache, clear=True)):
            p.start()
            self._patches.append(p)
        (self.tmp / "loc").mkdir()

    def catalog(self, data, code="en"):
        import json
        (self.tmp / "loc" / f"{code}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_ru_and_catalog(self):
        tr = self.i18n.tr
        self.assertEqual(tr("Найдено {n} вакансий", n=5), "Найдено 5 вакансий")
        self.catalog({"Найдено {n} вакансий": "Found {n} jobs", "Сломано {n}": "Broken {m}"})
        self.i18n.set_lang("en")
        self.assertEqual(tr("Найдено {n} вакансий", n=5), "Found 5 jobs")
        self.assertEqual(tr("Нет в каталоге {n}", n=1), "Нет в каталоге 1")      # нет перевода: русский
        self.assertEqual(tr("Сломано {n}", n=2), "Сломано 2")                    # сломанный перевод: русский

    def test_placeholders_ok(self):
        ok = self.i18n.placeholders_ok
        self.assertTrue(ok("<b>Очередь</b> · {p0}: {p1:,}", "<b>Queue</b> · {p0}: {p1:,}"))
        self.assertFalse(ok("{p0} из {p1}", "{p0} of"))
        self.assertFalse(ok("<b>{p0}</b>", "{p0}"))

    def test_msgids_from_code(self):
        ids = self.i18n.msgids()
        self.assertIn("✅ Язык интерфейса: {p0}", ids)
        self.assertIn("Все", ids)                         # N_ у констант модуля тоже в каталоге
        self.assertGreater(len(ids), 300)

    def test_build_rejects_broken(self):
        from aa import llm
        ids = ["Привет {p0}", "Пока"]

        def fake(prompt, tag, **kw):
            return llm.Result(True, text='{"0": "Hello", "1": "Bye"}')   # в первом потеряна подстановка
        with mock.patch.object(self.i18n, "msgids", return_value=ids), mock.patch.object(llm, "run", fake):
            done, failed = self.i18n.build("en")
        self.assertEqual((done, failed), (1, 1))
        self.assertEqual(self.i18n.catalog("en"), {"Пока": "Bye"})
        with mock.patch.object(self.i18n, "msgids", return_value=ids):
            self.assertEqual(self.i18n.missing("en"), 1)        # сломанный перевод снова в очереди

    def test_send_does_not_call_model(self):
        from aa import llm
        self.i18n.set_lang("en")
        with mock.patch.object(llm, "run") as run, mock.patch.object(bot, "_api", return_value={"message_id": 1}),                 mock.patch.dict("os.environ", {"TG_CHAT_ID": "1"}):
            bot.send("Привет", [[("Да", "x:1")]])
        run.assert_not_called()

    def test_detect(self):
        from aa import core
        self.i18n.detect("pl-PL")
        self.assertEqual(self.i18n.lang(), "pl")
        self.i18n.detect("en")                                  # уже выбран: не меняется
        self.assertEqual(core.kv_get(core.db(), "ui_lang"), "pl")

    def test_repo_catalogs_valid(self):
        import json
        from pathlib import Path
        for f in (Path(__file__).resolve().parents[1] / "locales").glob("*.json"):
            for src, dst in json.loads(f.read_text(encoding="utf-8")).items():
                self.assertTrue(self.i18n.placeholders_ok(src, dst), f"{f.name}: {src[:60]}")

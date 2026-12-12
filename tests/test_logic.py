"""Фильтры, зарплаты, маршрут отклика, разбор рассылок, профили, разбор ответов Claude, резюме по языку."""
import json
import os
import re
import tomllib
from unittest import mock

from base import TempEnv, example_config

from aa import brain, core, filters, inbox, profiles, salary
from aa.core import Vacancy


def vac(title, **kw):
    return Vacancy(id="t:1", source=kw.pop("source", "ats"), url="", title=title, **kw)


class Filters(TempEnv):
    def test_title_and_salary(self):
        cfg = example_config()
        self.assertTrue(filters.prefilter(vac("Senior Frontend Developer"), cfg)[0])
        self.assertFalse(filters.prefilter(vac("Junior QA Engineer"), cfg)[0])
        low = vac("Team Lead", salary_from=50000, salary_to=80000, currency="RUR")
        ok, reason = filters.prefilter(low, cfg)
        self.assertFalse(ok)
        self.assertIn("вилка ниже порога", reason)
        self.assertTrue(filters.prefilter(vac("Team Lead", salary_to=500000, currency="RUR"), cfg)[0])


class Salary(TempEnv):
    def test_monthly_rub(self):
        r = {"USD": 80, "RUB": 1}
        self.assertEqual(salary.monthly_rub(120000, "USD", "year", r), 800000)
        self.assertEqual(salary.monthly_rub(300000, "RUB", "month", r), 300000)
        self.assertEqual(salary.monthly_rub(50, "USD", "hour", r), 640000)
        # «месячная» сумма в долларах выше 2,5 млн ₽: на деле годовая
        self.assertEqual(salary.monthly_rub(405000, "USD", "month", r), 405000 * 80 / 12)
        self.assertIsNone(salary.monthly_rub(100, "XYZ", "month", r))

    def test_market_of(self):
        self.assertEqual(salary.market_of({"market": "nl"}, "EUR"), "NL")
        self.assertEqual(salary.market_of({}, "KZT"), "KZ")
        self.assertIsNone(salary.market_of({}, "USD"))


class ApplyRoute(TempEnv):
    def row(self, **kw):
        base = {"source": "ats", "extra": "{}", "contact": "", "brain": "{}"}
        base.update(kw)
        return base

    def test_routes(self):
        self.assertEqual(core.apply_route(self.row(source="hh")), "hh")
        self.assertEqual(core.apply_route(self.row()), "form")
        self.assertEqual(core.apply_route(self.row(source="trudvsem", extra=json.dumps({"apply_email": "a@b.ru"}))), "email")


class Alerts(TempEnv):
    def test_subjects_multilingual(self):
        yes = ["New jobs for greenhouse worker", "Nieuwe vacatures voor jou", "Nowe oferty pracy", "Neue Stellenangebote",
               "Ofertas de empleo", "Ваши новые вакансии"]
        no = ["Your profile was viewed", "Someone liked your post"]
        for s in yes:
            self.assertTrue(inbox.ALERT_RE.search(s), s)
        for s in no:
            self.assertFalse(inbox.ALERT_RE.search(s), s)

    def test_suggested_domain(self):
        con = core.db()
        self.assertEqual(inbox._alert_domain(con, "mail.indeed.com"), "known")   # indeed.com в списке известных
        core.kv_set(con, "alert_suggestions", json.dumps([{"url": "https://www.pracuj.pl/x"}]))
        self.assertEqual(inbox._alert_domain(con, "mail.pracuj.pl"), "suggested")
        self.assertEqual(inbox._alert_domain(con, "example.org"), "")


class Profiles(TempEnv):
    def setUp(self):
        super().setUp()
        prof = self.tmp / "profile"
        (prof / "criteria.md").write_text("IT", encoding="utf-8")
        (prof / "facts.md").write_text("facts", encoding="utf-8")
        self._patches += [mock.patch.object(profiles, "PROFILE", prof), mock.patch.object(profiles, "STORE", prof / "profiles")]
        for p in self._patches[-2:]:
            p.start()
        self.prof = prof

    def test_write_search_is_valid_toml(self):
        profiles.write_search({"queries_ru": ["Тимлид"], "queries": ["greenhouse worker"],
                               "title_include": r"\bkas|oogst", "title_exclude": "manager"}, ["NL", "KZ"])
        d = tomllib.loads((self.prof / "search.toml").read_text(encoding="utf-8"))
        self.assertEqual(d["filters"]["title_include"], r"\bkas|oogst")
        self.assertTrue(re.compile(d["filters"]["title_include"]).search("kassenmedewerker"))
        self.assertEqual(d["hh"]["kz_queries"], ["Тимлид"])
        self.assertEqual(d["salary"]["countries"], ["NL", "KZ"])
        self.assertEqual(d["telegram"]["channels_file"], "profile/channels.txt")
        self.assertEqual(d["boards"]["companies_file"], "profile/companies.txt")
        self.assertTrue((self.prof / "channels.txt").read_text(encoding="utf-8").startswith("#"))   # пустой список
        self.assertTrue((self.prof / "companies.txt").exists())

    def test_create_and_switch(self):
        self.assertEqual(profiles.create("сезонная"), "")
        (self.prof / "criteria.md").write_text("FARM", encoding="utf-8")
        (self.prof / "search.toml").write_text("[filters]\ntitle_include = \"farm\"\n", encoding="utf-8")
        (self.prof / "channels.txt").write_text("farm_jobs_nl\n", encoding="utf-8")
        self.assertEqual(profiles.switch("основной"), "")
        self.assertFalse((self.prof / "channels.txt").exists())   # у основного профиля каналы из config.toml
        self.assertEqual((self.prof / "criteria.md").read_text(encoding="utf-8"), "IT")
        self.assertFalse((self.prof / "search.toml").exists())
        self.assertEqual(profiles.switch("сезонная"), "")
        self.assertEqual((self.prof / "criteria.md").read_text(encoding="utf-8"), "FARM")
        self.assertTrue((self.prof / "search.toml").exists())
        self.assertIn("20", profiles.create("x" * 25))


class ConfigOverlay(TempEnv):
    def test_search_toml_over_config(self):
        root = self.tmp
        (root / "config.toml").write_bytes((core.ROOT / "config.example.toml").read_bytes())
        (root / "profile" / "search.toml").write_text('[filters]\ntitle_include = "farm"\n[hh]\nqueries = []\n', encoding="utf-8")
        with mock.patch.object(core, "ROOT", root), mock.patch.object(core, "PROFILE", root / "profile"):
            cfg = core.load_config()
        self.assertEqual(cfg["filters"]["title_include"], "farm")
        self.assertEqual(cfg["hh"]["queries"], [])
        self.assertIn("title_exclude", cfg["filters"])   # остальное из config.toml на месте
        self.assertEqual(cfg["salary"]["rates_to_rub"]["RUB"], 1)


class ProfileSearchCheck(TempEnv):
    def test_check_search(self):
        from aa.profile_wizard import _check_search
        ok, note = _check_search({"title_include": "kas|oogst", "examples": ["Kasmedewerker", "Oogstmedewerker"]})
        self.assertEqual((ok["title_include"], note), ("kas|oogst", ""))
        bad, note = _check_search({"title_include": "kas", "examples": ["Oogstmedewerker"]})
        self.assertEqual(bad["title_include"], ".")
        self.assertTrue(note)
        broken, note = _check_search({"title_include": "(", "examples": []})
        self.assertEqual(broken["title_include"], ".")


class ExtractJson(TempEnv):
    def test_variants(self):
        self.assertEqual(brain._extract_json('```json\n[{"a": 1}]\n```'), [{"a": 1}])
        self.assertEqual(brain._extract_json('Вот ответ: {"x": "y"} готово'), {"x": "y"})


class ResumeByLanguage(TempEnv):
    def test_resume_for(self):
        from aa import tg_dm
        prof = self.tmp / "profile"
        for n in ("resume.pdf", "resume_en.pdf", "resume_nl.pdf"):
            (prof / n).write_bytes(b"x")
        env = {"SMTP_NAME_EN": "Ivan Petrov", "SMTP_NAME_RU": "Иван Петров"}
        with mock.patch.object(tg_dm, "ROOT", self.tmp), mock.patch.object(tg_dm, "RESUME_PDF", prof / "resume.pdf"), \
                mock.patch.dict(os.environ, env):
            self.assertEqual(tg_dm.resume_for("ru")[1], "Иван Петров.pdf")
            self.assertEqual(tg_dm.resume_for("nl")[0].name, "resume_nl.pdf")
            self.assertEqual(tg_dm.resume_for("de")[0].name, "resume_en.pdf")


class Registry(TempEnv):
    def test_registry(self):
        from aa import registry, sources
        names = [s.name for s in registry.SOURCES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(registry.NAMES[0], "hh")
        self.assertNotIn("alert", registry.NAMES)          # рассылки собираются из почты, не в run
        self.assertEqual(sorted(sources.COUNTRY_SOURCES["RU"]), ["superjob", "trudvsem"])
        ctx = registry.Ctx(cfg={"telegram": {}}, days=3, b={"weworkremotely": True, "remotive": False})
        self.assertTrue(registry.enabled(registry.get("wwr"), ctx))      # флаг с другим именем
        self.assertFalse(registry.enabled(registry.get("remotive"), ctx))
        self.assertTrue(registry.enabled(registry.get("hh"), ctx))
        v = Vacancy(id="x", source="remotive", url="", title="t", extra={"needs_details": True})
        self.assertIs(registry.details(v, ctx), v)          # у remotive нет деталей: вакансия как есть


class LLM(TempEnv):
    def test_command_and_result(self):
        from aa import llm
        import subprocess as sp
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "ок", "total_cost_usd": 0.01}), stderr="")
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fake_run), \
                mock.patch.object(llm, "health"), mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("привет", "t", tools="Read Grep", cont=True, mcp_config="m.json", model="sonnet")
        self.assertTrue(r.ok)
        self.assertEqual((r.text, r.cost), ("ок", 0.01))
        cmd = calls[0]
        self.assertIn("--continue", cmd)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1:cmd.index("--allowedTools") + 3], ["Read", "Grep"])
        self.assertIn("--strict-mcp-config", cmd)

    def test_failure(self):
        from aa import llm
        import subprocess as sp
        fail = lambda cmd, **kw: sp.CompletedProcess(cmd, 1, stdout="", stderr="usage limit reached")   # noqa: E731
        with mock.patch.object(llm, "exe", return_value="claude"), mock.patch.object(llm.subprocess, "run", fail), \
                mock.patch.object(llm, "health") as health, mock.patch.object(llm, "WORK_DIR", self.tmp):
            r = llm.run("x", "t", check=False)
            self.assertFalse(r.ok)
            health.assert_called_once()
            with self.assertRaises(llm.LLMError):
                llm.run("x", "t")


class Collect(TempEnv):
    def test_collect_by_registry(self):
        import run
        from aa import registry
        fake = registry.Source("fake", "Тест", lambda c: iter([Vacancy(id="fake:1", source="fake", url="u", title="Team Lead"),
                                                               Vacancy(id="fake:2", source="fake", url="u", title="Senior Dev")]))
        off = registry.Source("off", "Выключен", lambda c: iter([Vacancy(id="off:1", source="off", url="u", title="x")]))
        cfg = example_config()
        cfg["boards"]["fake"] = True
        stats, errors = {}, []
        with mock.patch.dict(registry.BY_NAME, {"fake": fake, "off": off}):
            run.collect(cfg, ["fake", "off", "нет-такого"], stats, errors, None)
        self.assertEqual(errors, [])
        self.assertEqual(stats["new"], {"fake": 2})        # выключенный и неизвестный не попадают в отчёт
        n = core.db().execute("SELECT count(*) FROM vacancies WHERE source='fake'").fetchone()[0]
        self.assertEqual(n, 2)


class Triage(TempEnv):
    def _new(self, title, n):
        v = Vacancy(id=f"x:{n}", source="ats", url="u", title=title)
        con = core.db()
        core.upsert_vacancy(con, v)
        con.commit()
        return v

    def test_triage_replaces_regex(self):
        import run
        from aa import triage
        a, b, c = self._new("Engineering Manager", 1), self._new("Бухгалтер", 2), self._new("Junior QA", 3)
        cfg = example_config()
        stats = {}
        with mock.patch.object(triage, "keep", return_value={a.id, c.id}) as keep:
            run.prefilter_and_enrich(cfg, stats, None)
        con = core.db()
        st = {r["id"]: (r["status"], r["status_reason"]) for r in con.execute("SELECT id, status, status_reason FROM vacancies")}
        self.assertEqual(st[a.id][0], "ready")                 # регулярка бы отсекла («manager» нет в ключевых)
        self.assertEqual(st[b.id], ("filtered", "роль не подходит (по названию)"))
        self.assertIn("стоп-слово", st[c.id][1])               # стоп-слова срабатывают до разбора, бесплатно
        self.assertEqual(sorted(v.id for v in keep.call_args[0][0]), [a.id, b.id])

    def test_fallback_to_regex(self):
        import run
        from aa import triage
        a, b = self._new("Senior Frontend Developer", 1), self._new("Бухгалтер", 2)
        with mock.patch.object(triage, "keep", return_value=None):
            stats = {}
            run.prefilter_and_enrich(example_config(), stats, None)
        st = dict(core.db().execute("SELECT id, status FROM vacancies").fetchall())
        self.assertEqual((st[a.id], st[b.id]), ("ready", "filtered"))
        self.assertIn("регулярка", stats["triage"])


class ProfileEvals(TempEnv):
    def setUp(self):
        super().setUp()
        prof = self.tmp / "profile"
        (prof / "criteria.md").write_text("IT", encoding="utf-8")
        for p in (mock.patch.object(profiles, "PROFILE", prof), mock.patch.object(profiles, "STORE", prof / "profiles"),
                  mock.patch.object(profiles, "ROOT", self.tmp)):
            p.start()
            self._patches.append(p)
        con = core.db()
        for i, (st, score) in enumerate((("rejected", 20), ("queued", 75), ("applied", 80), ("filtered", None))):
            core.upsert_vacancy(con, Vacancy(id=f"v:{i}", source="ats", url="u", title=f"t{i}"))
            con.execute("UPDATE vacancies SET status=?, score=?, letter=? WHERE id=?", (st, score, f"письмо {i}", f"v:{i}"))
        con.commit()

    def state(self):
        return {r["id"]: (r["status"], r["score"]) for r in core.db().execute("SELECT id, status, score FROM vacancies")}

    def test_each_profile_keeps_its_evaluation(self):
        con = core.db()
        core.kv_set(con, "alert_suggestions", '[{"url": "https://it.example"}]')
        self.assertEqual(profiles.create("сезонная"), "")
        st = self.state()
        self.assertEqual(st["v:0"], ("new", None))      # отсеянное IT-профилем ждёт оценки новым
        self.assertEqual(st["v:1"], ("new", None))      # очередь IT-профиля тоже
        self.assertEqual(st["v:2"], ("applied", 80))    # действие общее, не трогается
        self.assertEqual(core.kv_get(con, "profile_requeued"), "3")
        self.assertEqual(core.kv_get(con, "alert_suggestions"), "")   # рассылки свои у профиля
        con.execute("UPDATE vacancies SET status='rejected', score=10 WHERE id='v:1'")   # новый профиль оценил
        con.commit()
        self.assertEqual(profiles.switch("основной"), "")
        st = self.state()
        self.assertEqual(st["v:1"], ("queued", 75))     # у основного вернулась его оценка
        self.assertEqual(st["v:0"], ("rejected", 20))
        self.assertIn("it.example", core.kv_get(con, "alert_suggestions"))
        self.assertEqual(profiles.switch("сезонная"), "")
        self.assertEqual(self.state()["v:1"], ("rejected", 10))

    def test_no_switch_during_run(self):
        (self.tmp / "work").mkdir(exist_ok=True)
        (self.tmp / "work" / "run.lock").write_text("1")
        self.assertIn("идёт поиск", profiles.create("другой"))


class NoTokenInLogs(TempEnv):
    def test_httpx_quiet(self):
        import logging
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)   # адреса с токеном бота не в журнал

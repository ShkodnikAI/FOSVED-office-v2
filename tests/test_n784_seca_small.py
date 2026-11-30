"""Тест-гварды наряда #784 (стадия 1 — фикc-волна Category-A, 0.40.x): четыре
малых семейства ценза закрыты в ноль.

Текстовые гварды в стиле test_n717_sec1.py / test_n745_sec2.py: инварианты
наряда закрепляются по содержимому исходников (ценз 0.40.x — статический
анализ, его находки воспроизводимы текстом сайта правки).

- A.1 TAINT_PERSISTENCE 5->0: query команды /chain и авто-цепи Яны —
  redact(…,"all") до ExecuteChain (форма роута /chain/step, ADR-0154 §10);
  ответ TeamCacheStore и свёртки NightSlot/RouteCandidatesSlot — redact до
  kv_set;
- A.2 HTML_INJECTION 4->0: VERSION-контент роутов /, /health, /version —
  escape_html (A2: escaping восстанавливает integrity); ответ /chain/step —
  redact(json_encode(…), "all") — контракт JSON #542 сохранён;
- A.3 PII_EGRESS_OUTPUT 4->0: FORGE-контент preview-up/repo/file — redact
  внутри ForgeEscape; /schedules/list — redact(json_encode(…), "all");
- A.4 IRREVERSIBLE_NO_GRANT 1->0: уборка rate_limits — db_execute_with_grant
  (grant_issue "db:delete:rate_limits", ADR-0203; прецеденты chain_steps/
  webhook_dedup); голый db_execute DELETE — отсутствует;
- B.1 BASELINE: эталон ужесточён к факту 289, малые семейства = 0.

Мутационная проверка (AGENTS.md): снятие любого redact/escape_html/гранта
или возврат записи эталона валит соответствующий тест; отдельный мутационный
самотест гейта ценза — scripts/mlog_baseline_gate.py --selftest.
"""
import os
import re
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP = os.path.join(REPO_ROOT, "app.mlog")
YANA = os.path.join(REPO_ROOT, "dept", "yana.mlog")
TEAM = os.path.join(REPO_ROOT, "dept", "team.mlog")
BASELINE = os.path.join(REPO_ROOT, "docs", "office", "BASELINE_app_mlog.txt")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class TaintPersistence(unittest.TestCase):
    """A.1: недоверенный/приватный контент не персистится в kv немытым."""

    @classmethod
    def setUpClass(cls):
        cls.app = read(APP)
        cls.yana = read(YANA)
        cls.team = read(TEAM)

    def test_chain_command_query_redacted_before_execute_chain(self):
        """/chain (sequential): query вымыт ДО ExecuteChain — как в /chain/step."""
        self.assertIn(
            'let query = redact(substring(rest, length(dept_chain) + 1.0, '
            'length(rest)), "all")',
            self.app,
            "query команды /chain должен быть redact(…,\"all\") до ExecuteChain "
            "(форма /chain/step, ADR-0154 §10)",
        )

    def test_no_raw_query_into_execute_chain_from_chain_command(self):
        """После правки в WebhookBody не осталось сырого substring-без-redact."""
        self.assertNotIn(
            'let query = substring(rest, length(dept_chain) + 1.0, length(rest))',
            self.app,
            "сырой query /chain без redact вернулся",
        )

    def test_yana_auto_chain_query_redacted(self):
        """Авто-цепь Яны (TeamYanaMultiDomain): query вымыт до ExecuteChain."""
        self.assertIn(
            "ExecuteChain(chain_depts, redact(query, \"all\"), chat_id)",
            self.yana,
            "авто-цепь Яны должна звать ExecuteChain с redact(query, \"all\")",
        )

    def test_team_cache_stores_redacted_answer(self):
        """TeamCacheStore: ответ консультации моется до kv_set."""
        self.assertIn(
            'kv_set(key, json_encode({ts: at, answer: redact(answer, "all")}))',
            self.team,
            "TeamCacheStore должен хранить redact(answer, \"all\")",
        )

    def test_night_summary_redacted_before_kv(self):
        """NightSlot: ночная свёртка моется до kv_set(admin_night_summary)."""
        self.assertIn(
            'kv_set("admin_night_summary", redact(result, "all"))',
            self.app,
            "admin_night_summary должен писаться redact(result, \"all\")",
        )

    def test_route_eval_cursors_redacted(self):
        """RouteCandidatesSlot: оба курсора моются до kv_set."""
        self.assertIn(
            'kv_set("route_eval_cursor", redact(to_string(max_id), "all"))',
            self.app,
            "route_eval_cursor должен писаться вымытым",
        )
        self.assertIn(
            'kv_set("route_eval_amb", redact(to_string(amb), "all"))',
            self.app,
            "route_eval_amb должен писаться вымытым",
        )


class HtmlInjection(unittest.TestCase):
    """A.2: недоверенный контент не доезжает до respond неэкранированным."""

    @classmethod
    def setUpClass(cls):
        cls.app = read(APP)

    def test_version_routes_escape_file_content(self):
        """/, /health, /version: VERSION-контент экранируется (A2-правило)."""
        for route_body in (
            'respond("200 Fosved Office v2 alive [" + escape_html(trim(read_file("VERSION"))) + "]")',
            'respond("200 ok " + escape_html(trim(read_file("VERSION"))))',
            'respond("200 version=" + escape_html(trim(read_file("VERSION")))',
        ):
            self.assertIn(route_body, self.app, f"нет escape_html у VERSION: {route_body[:40]}…")

    def test_no_raw_version_read_in_respond(self):
        """Голые trim(read_file("VERSION")) в respond не возвращались."""
        self.assertNotIn(
            'respond("200 ok " + trim(read_file("VERSION")))',
            self.app,
            "сырой VERSION вернулся в respond",
        )

    def test_chain_step_respond_redacts_result(self):
        """/chain/step: ответ моется, контракт JSON #542 сохранён."""
        self.assertIn(
            'respond("200 " + redact(json_encode({result: result}), "all"))',
            self.app,
            "ответ /chain/step должен быть redact(json_encode(…), \"all\")",
        )


class PiiEgressOutput(unittest.TestCase):
    """A.3: приватный контент FORGE/расписаний моется до respond(_html)."""

    @classmethod
    def setUpClass(cls):
        cls.app = read(APP)

    def test_forge_outputs_redacted_inside_escape(self):
        """preview-up/repo/file: redact внутри ForgeEscape (до экранирования)."""
        for snippet in (
            'ForgeEscape(redact(substring(result, 0.0, 500), "all"))',
            'ForgeEscape(redact(files_out, "all"))',
            'ForgeEscape(redact(commits_out, "all"))',
            'ForgeEscape(redact(content, "all"))',
        ):
            self.assertIn(snippet, self.app, f"нет redact внутри ForgeEscape: {snippet}")

    def test_schedules_list_respond_redacted(self):
        """/schedules/list: ответ моется целиком (json_encode под redact)."""
        self.assertIn(
            'respond("200 " + redact(json_encode({jobs: jobs, registry: registry}), "all"))',
            self.app,
            "ответ /schedules/list должен быть вымыт",
        )


class IrreversibleGrant(unittest.TestCase):
    """A.4: необратимый SQL — только через одноразовый грант (ADR-0203)."""

    @classmethod
    def setUpClass(cls):
        cls.app = read(APP)

    def test_rate_limits_delete_uses_grant(self):
        """Уборка rate_limits — db_execute_with_grant + grant_issue."""
        self.assertIn(
            'db_execute_with_grant(grant_issue("db:delete:rate_limits", 3600.0, "once"), '
            '"DELETE FROM rate_limits',
            self.app,
            "DELETE FROM rate_limits обязан идти через грант (ADR-0203)",
        )

    def test_no_raw_rate_limits_delete(self):
        """Голый db_execute с DELETE FROM rate_limits отсутствует."""
        self.assertNotIn(
            'db_execute("DELETE FROM rate_limits',
            self.app,
            "голый db_execute DELETE FROM rate_limits вернулся",
        )


class BaselineTightened(unittest.TestCase):
    """B.1: эталон ужесточён — малые семейства 0, TOTAL = 289."""

    @classmethod
    def setUpClass(cls):
        cls.text = read(BASELINE)

    def _fam(self, name):
        m = re.search(rf"^{name} = (\d+)$", self.text, re.M)
        self.assertIsNotNone(m, f"нет записи {name} в эталоне")
        return int(m.group(1))

    def test_small_families_zero(self):
        for name in (
            "TAINT_PERSISTENCE",
            "HTML_INJECTION",
            "PII_EGRESS_OUTPUT",
            "IRREVERSIBLE_NO_GRANT",
            "UNTRUSTED_DECISION",
            "UNTRUSTED_FILE_PATH",
            "BACKEND_LICENSE_DISTRIBUTION",
        ):
            self.assertEqual(self._fam(name), 0, f"{name} должен быть 0 в эталоне")

    def test_total_matches_family_sum(self):
        fams = [
            self._fam(n) for n in (
                "BACKEND_LICENSE_DISTRIBUTION", "HTML_INJECTION",
                "IRREVERSIBLE_NO_GRANT", "PII_EGRESS", "PII_EGRESS_OUTPUT",
                "SECRET_EGRESS", "SECRET_LEAK", "SECRET_TO_EXEC",
                "SINK_CLEARANCE", "TAINT_PERSISTENCE", "UNTRUSTED_DECISION",
                "UNTRUSTED_EGRESS", "UNTRUSTED_FILE_PATH",
            )
        ]
        total = self._fam("TOTAL")
        self.assertEqual(total, sum(fams), "TOTAL != сумме семейств в эталоне")
        self.assertEqual(total, 289, "TOTAL должен быть 289 (стадия 1 #784)")

    def test_untrusted_egress_tightened(self):
        self.assertEqual(self._fam("UNTRUSTED_EGRESS"), 30)


if __name__ == "__main__":
    unittest.main()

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
        return baseline_family(name)
        m = re.search(rf"^{name} = (\d+)$", self.text, re.M)
        self.assertIsNotNone(m, f"нет записи {name} в эталоне")
        return int(m.group(1))

    def test_small_families_zero(self):
        # окно 0.41.0 (B1/№806): UNTRUSTED_DECISION 307 — фикc-волна 0.41.x;
        # остальные малые семейства — по-прежнему 0
        for name in (
            "TAINT_PERSISTENCE",
            "HTML_INJECTION",
            "PII_EGRESS_OUTPUT",
            "IRREVERSIBLE_NO_GRANT",
            "UNTRUSTED_FILE_PATH",
            "BACKEND_LICENSE_DISTRIBUTION",
        ):
            self.assertEqual(self._fam(name), 0, f"{name} должен быть 0 в эталоне")
        # ст.2-продолжение #804, волна 4 (12.12): UD 118 -> 0 — источниковая
        # мойка ForgeRunScript + верификаторы + Handle*-входы + деп-батч +
        # бисекционный финал (13 находок до строки)
        self.assertEqual(self._fam("UNTRUSTED_DECISION"), 0,
                         "UNTRUSTED_DECISION = 0 после волны 4 #804")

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
        # ст.4b-2 (#784): 53 -> 16 — секреты/токены сняты с loopback-URL,
        # POST-тела моются redact-all на листьях, Tavily — шлюз
        # :4000/tavily/search; PII 38->5 (артефактный класс call_python,
        # тикет #801), SINK 6->5, UNTRUSTED 9->6. Предыдущее: ст.4b-1
        # 62 -> 53 (швы /int/ + loopback-trust, SECRET_EGRESS 9->0).
        # релиз-переход 0.41.0 (07.12): 8 -> 317 — смена ОКНА B1/№806, не
        # регресс офиса (код не менялся): redact-маски "all" больше не
        # деклассифицируют untrusted-решения (+307 UNTRUSTED_DECISION),
        # +2 llm_verifier-egress (ранее за окном). Ребейзлайн
        # BASELINE_app_mlog.txt + наряд #804 (фикc-волна 0.41.x).
        # волна 4 #804 (12.12): UD 118->0, UE 2->0; остаток 8 = PII 5 +
        # SINK 3 (артефакты #801, ст.3-оценка: №1032 статику не чистит).
        # Переход 0.43.0 (#851): 8 -> 0 — остаток #801 снят САМИМ ДВИЖКОМ
        # (№1140 CLASS 1 loopback-мост + CLASS 2 SQL-шаблонные маркеры;
        # решение владельца 22.12 в #801), эталон ужесточён.
        self.assertEqual(total, 0, "TOTAL = 0 после №1140 на 0.43.0 (#851)")

    def test_untrusted_egress_tightened(self):
        # ст.4b-3: 6 -> 0; окно 0.41.0: 0 -> 2 (llm_verifier-egress);
        # волна 4 #804 (12.12): 2 -> 0 — qa seam-мосты (probe-форма волны 1)
        self.assertEqual(self._fam("UNTRUSTED_EGRESS"), 0)

    def test_pii_egress_artifact_class(self):
        # ст.4b-2 (#784): PII 38 -> 5 — весь функциональный сток вымыт;
        # остаток 5 = артефактный класс call_python-моста (тикет #801):
        # SetSecret, GetSecret, ForgeMirror, ForgePreviewUp, _RunInScratch —
        # секрет легитимно пересекает loopback-мост к python-шифровальщику,
        # мойки метку секретных значений не чистят.
        # Переход 0.43.0 (#851): остаток 5 снят движком — №1140 CLASS 1
        # (http-сток с литеральным loopback-адресом = in-process лейн,
        # сетевые классы не применяются; решение владельца 22.12 в #801).
        self.assertEqual(self._fam("PII_EGRESS"), 0)

    def test_sink_clearance(self):
        # Переход 0.43.0 (#851): 3 -> 0 — InitDB-класс (артефакт #801,
        # «секрет»-словарь в DDL-литералах) снят №1140 CLASS 2 (голая строка
        # на SQL-шаблонной позиции = trusted template; wording-маркеры судят
        # данные, не DDL-словарь).
        self.assertEqual(self._fam("SINK_CLEARANCE"), 0)
        # волна 4 #804 (12.12): UD 118 -> 0 — serve-гейт №523 GREEN
        self.assertEqual(self._fam("UNTRUSTED_DECISION"), 0)


class SharedSinkSanitize(unittest.TestCase):
    """Ст.2а (#784): пять общих стоковых паттернов моются на входе (Store-форма).

    Мутационная проверка: снятие любого redact возвращает находки ценза —
    соответствующий assert валится.
    """

    def test_send_telegram_reply_washes_text(self):
        app = read(APP)
        self.assertIn(
            'json_encode({chat_id: to_float(chat_id), text: redact(text, "all")})',
            app, "SendTelegramReply должен мыть текст до sendMessage")

    def test_send_voice_reply_washes_text_at_entry(self):
        u = read(os.path.join(REPO_ROOT, "dept", "utils.mlog"))
        self.assertIn(
            'pattern SendVoiceReply(chat_id: String, text: String, dept: String) -> String {\n'
            '  // #784 SEC-A ст.2: текст моется на входе',
            u, "SendVoiceReply должен мыть текст на входе (TTS-тело + длины AuditLog)")

    def test_audit_log_washes_dept_details(self):
        u = read(os.path.join(REPO_ROOT, "dept", "utils.mlog"))
        self.assertIn(
            'escape_json(redact(dept, "all")), escape_json(redact(details, "all"))',
            u, "AuditLog должен мыть dept/details до INSERT")

    def test_record_assistant_washes_text_dept(self):
        app = read(APP)
        self.assertIn(
            'pattern RecordAssistantMessage(chat_id: String, dept: String, text: String) -> String {\n'
            '  // #784 SEC-A ст.2',
            app, "RecordAssistantMessage должен мыть text/dept на входе")
        self.assertIn(
            'let text = redact(text, "all")\n  let dept = redact(dept, "all")',
            app, "RecordAssistantMessage: редкие мойки text+dept отсутствуют")

    def test_miniapp_message_washes_text_dept(self):
        m = read(os.path.join(REPO_ROOT, "dept", "miniapp.mlog"))
        self.assertIn(
            'let text = redact(text, "all")\n  let dept = redact(dept, "all")',
            m, "SendReportMiniAppMessage должен мыть text/dept до стоков")



class Stage2bSanitize(unittest.TestCase):
    """Ст.2б (#784): данные-находки моются Store-формой (вход паттерна /
    call-сайт). Мутационная проверка: снятие redact возвращает находки."""

    def _contains(self, path, needle):
        return needle in open(os.path.join(REPO_ROOT, path), encoding="utf-8").read()

    def test_mdv2_washes_text_chat_id(self):
        # #784 ст.4a: let token = TgToken() убран (шлюз :4000/tg-api),
        # якорь — шапка паттерна сразу с мойкой ст.2б
        self.assertTrue(self._contains("app.mlog",
            'pattern SendTelegramReplyMDV2(chat_id: String, text: String) -> String {\n'
            '  // #784 SEC-A ст.2б: текст и chat_id моются на входе'),
            "MDV2 должен мыть text/chat_id на входе")

    def test_send_report_file_branch_washes_body(self):
        self.assertTrue(self._contains("dept/miniapp.mlog",
            'json_encode({doc_id: redact(doc_id, "all"), chat_id: redact(chat_id, "all"), caption: redact(short_with_dept, "all")})'),
            "file-ветка SendReport должна мыть doc_id/chat_id/caption")

    def test_send_telegram_reply_washes_chat_id(self):
        # #784 ст.4a: let token = TgToken() убран (шлюз :4000/tg-api),
        # якорь — шапка ст.4a + сразу мойка ст.2б
        self.assertTrue(self._contains("app.mlog",
            'pattern SendTelegramReply(chat_id: String, text: String) -> String {\n'
            '  // #784 SEC-A ст.4: токен не пересекает mlog-слой — шлюз\n'
            '  // :4000/tg-api/<method> (python держит TELEGRAM_BOT_TOKEN)\n'
            '  // #784 SEC-A ст.2б: chat_id моется на входе'),
            "SendTelegramReply должен мыть chat_id на входе")

    def test_card_seam_verdict_washes_reply(self):
        self.assertTrue(self._contains("dept/card.mlog",
            'pattern CardSeamVerdict(dept: String, reply: String, cost: Float) -> String {\n'
            '  // #784 SEC-A ст.2б: reply моется на входе'),
            "CardSeamVerdict должен мыть reply на входе")

    def test_chain_steps_washes_reply(self):
        self.assertTrue(self._contains("dept/chain.mlog",
            '[redact(substring(step_result, 0.0, 20000.0), "all"), chain_id, count, dept]'),
            "chain_steps UPDATE должен мыть reply степа")

    def test_tavily_cache_washes_response(self):
        self.assertTrue(self._contains("dept/utils.mlog",
            '[ckey, redact(to_string(response), "all")]'),
            "Tavily-кэш должен мыть ответ до INSERT")




def baseline_family(name):
    """Семейство из эталона (общая для классов гвардов, ст.3 #784)."""
    import re as _re
    p = os.path.join(REPO_ROOT, "docs/office/BASELINE_app_mlog.txt")
    for line in open(p, encoding="utf-8"):
        m = _re.match(rf"^{_re.escape(name)} = (\d+)$", line.strip())
        if m:
            return int(m.group(1))
    raise AssertionError(f"нет {name} в эталоне")



class Stage3ForgeClosed(unittest.TestCase):
    """Ст.3 (#784): семья Forge закрыта — секреты не пересекают mlog-слой.

    Мутационная проверка: возвращение KEY="value"-префикса или токена
    в push-URL возвращает SECRET_LEAK/SECRET_TO_EXEC в ценз.
    """

    def _contains(self, path, needle):
        return needle in open(os.path.join(REPO_ROOT, path), encoding="utf-8").read()

    def test_forge_families_zero_in_baseline(self):
        self.assertEqual(baseline_family("SECRET_LEAK"), 0,
                         "SECRET_LEAK должен быть 0 — семья Forge закрыта (ст.3)")
        self.assertEqual(baseline_family("SECRET_TO_EXEC"), 0,
                         "SECRET_TO_EXEC должен быть 0 — семья Forge закрыта (ст.3)")

    def test_run_in_scratch_env_file_architecture(self):
        self.assertTrue(self._contains("dept/forge.mlog",
            'call_python("forge_secrets", "write_env_file"'),
            "_RunInScratch/ForgePreviewUp должны писать env-файл через python")
        self.assertFalse(self._contains("dept/forge.mlog",
            'let env_prefix = env_prefix + " " + env_key'),
            "KEY=\"value\"-префикс не должен возвращаться в скрипты")

    def test_mirror_askpass_no_token_in_url(self):
        self.assertTrue(self._contains("dept/forge.mlog",
            'call_python("forge_secrets", "write_git_askpass"'),
            "ForgeMirror должен писать askpass через python")
        self.assertFalse(self._contains("dept/forge.mlog",
            '"https://x-access-token:" + token'),
            "токен не должен возвращаться в push-URL")

    def test_forge_repos_dir_source_wash(self):
        self.assertTrue(self._contains("dept/forge.mlog",
            "return redact(trim(d), \"all\")"),
            "ForgeReposDir должен мыть env-путь у источника")

    def test_guardian_deny_rows_preserve_behavior(self):
        s = open(os.path.join(REPO_ROOT, "guardian_base.json"), encoding="utf-8").read()
        self.assertIn('"py_forge_secrets_write_env_file"', s)
        self.assertIn('"py_forge_secrets_write_git_askpass"', s)
        # обе строки deny — прежнее поведение (get был deny)
        self.assertIn(
            '"permission": "py_forge_secrets_write_env_file",\n      "action": "deny"', s)

    def test_bridge_whitelist_new_functions(self):
        s = open(os.path.join(REPO_ROOT, "proxy/routes_tail.py"), encoding="utf-8").read()
        self.assertIn('"forge_secrets": {"set", "get", "write_env_file", "write_git_askpass"}', s)



if __name__ == "__main__":
    unittest.main()

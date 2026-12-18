#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #821 BOT-LOOP-1: guardrails самозавода «агент ответил агенту».

Контекст: 13 департаментов + Admin в одном Telegram-контуре; Telegram 10.0
(bot-to-bot, 08.05.2026) и 9.6 (Managed Bots) усилител риска цикла. Решение
владельца 17.12: департаменты — модули одного бота (managed bots НЕ заводятся),
guardrails обязательны. Границы: chain_parallel (инициирован владельцем) не
трогаем; групповые чаты с людьми — GROUP-ROUTER-1.

Гварды:
- СТАТИКА A.1: WebhookBody — never_reply_to_self + no_reply_to_pure_echo ДО
  owner-check (бот-апдейты дропаются даже при численном совпадении с
  владельцем — forwarded); pure echo = via_bot БЕЗ текста, via_bot с текстом
  (inline-выбор владельца) не трогаем; сообщение человека-владельца сбрасывает
  счётчик раундов (TeamLoopHumanReset после owner-check);
- СТАТИКА A.2: NightSlot кладёт в ночную ленту OutboxPut("bot-loop", …) рядом
  с usage-by-key; NightBotLoopLine пуст в тихий день, алерт-форма помечает
  сработавшие лимиты (#821 п.3: алерт в ночной цикл Admin);
- СТАТИКА A.3: TeamConsult — TeamLoopTurnGuard ДО бюджетных гвардов
  (заблокированный раунд не тратит ни консультации, ни LLM-вызовы — DoD
  «бюджет не расходится после остановки»); TeamLoopTurnCharge — после
  состоявшегося ответа; в Guard нет Charge-вызовов; BOT_MAX_ROUNDS_TURN
  default 3.0;
- ИНТЕГРАЦИЯ A.4 (DoD, настоящий bin/mlog serve): смоделированный
  департамент-департамент диалог — 3 раунда проходят, 4-й глохнет с честной
  причиной; reset человеческим сообщением снимает блок; в audit_log есть
  rounds_limit-запись «кто/куда/сколько раундов» (#821 п.4); дневные счётчики
  consults/blocks — основа ночной строки (NightBotLoopLine в харнессе);
- ИНТЕГРАЦИЯ A.5 (п.3, budget-синергия): bot_rounds_today() считает
  consults_ok / rounds_limit_blocks / self_echo_drops за сутки по Минску
  (UTC+3, как TeamLoopDayBump) из audit_log; status_snapshot несёт bot_rounds.

Харнесс — по идиоме test_night_lock.py A.4 (_extract по балансу скобок,
настоящие прод-паттерны + стабы, serve на vm-бэке).
"""
import json
import os
import pathlib
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
MLOG = ROOT / "bin" / "mlog"
APP_MLOG = ROOT / "app.mlog"
TEAM_MLOG = ROOT / "dept" / "team.mlog"

OWNER_ID = "777000777"

# env ДО импорта proxy (конвенция тестов офиса)
os.environ.setdefault("API_SECRET", "test-secret-123")
os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "tg-wh-secret")
os.environ.setdefault("OWNER_TELEGRAM_ID", OWNER_ID)
os.environ.setdefault("ZAI_API_KEY", "fake-key")
os.environ.setdefault("INTERNAL_API_TOKEN", "tok-n821-test-12345678")

sys.path.insert(0, str(ROOT))

APP_SRC = APP_MLOG.read_text(encoding="utf-8")
TEAM_SRC = TEAM_MLOG.read_text(encoding="utf-8")

webhook_pos = APP_SRC.index("pattern WebhookBody()")
webhook_body = APP_SRC[webhook_pos:APP_SRC.index("pattern ", webhook_pos + 10)]
owner_check_pos = webhook_body.index("Owner check")


def _extract(pattern_name, src, extra_assert=None, path="app.mlog"):
    """№588: тело паттерна режем по балансу фигурных скобок."""
    m = re.search(r"pattern %s\(" % pattern_name, src)
    assert m, f"pattern {pattern_name} не найден в {path}"
    depth = 0
    started = False
    for i in range(m.start(), len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
            started = True
        elif ch == "}":
            depth -= 1
            if started and depth == 0:
                text = src[m.start():i + 1]
                break
    else:
        raise AssertionError(f"pattern {pattern_name}: несбалансированные скобки в {path}")
    if extra_assert:
        assert extra_assert in text, f"{pattern_name}: нет {extra_assert!r}"
    return text


# ── СТАТИКА A.1: гварды WebhookBody ────────────────────────────────────────

def test_a1_webhook_self_echo_guards_before_owner_check():
    guard = _extract("WebhookBody", APP_SRC, "never_reply_to_self")
    guard_pos = guard.index("never_reply_to_self")
    owner_pos = guard.index("Owner check")
    assert guard_pos < owner_pos, (
        "гварды self/echo должны стоять ДО owner-check: бот-апдейты дропаются "
        "даже при численном совпадении с владельцем (forwarded)")
    assert 'json_get(data, "message.from.is_bot"' in guard
    assert 'json_get(data, "message.via_bot.id"' in guard
    assert 'AuditLog("bot_loop_guard", "webhook", "drop=self' in guard
    assert 'AuditLog("bot_loop_guard", "webhook", "drop=pure_echo' in guard
    assert 'TeamLoopHumanReset()' in guard, (
        "сообщение человека-владельца должно сбрасывать счётчик раундов")
    # human-reset строго ПОСЛЕ owner-check (сброс — только для владельца-человека)
    reset_pos = guard.index("TeamLoopHumanReset()")
    assert owner_pos < reset_pos
    # pure echo: via_bot с текстом (inline-выбор владельца) НЕ дропается —
    # гвард via_bot вложен в проверку пустого текста
    m = re.search(r'if via_bot_id != "" then \{\s*\n\s*if redact\(to_string\(json_get\(data, "message\.text', guard)
    assert m, "pure echo = via_bot БЕЗ текста: гвард текста должен быть вложен в via_bot"


# ── СТАТИКА A.2: ночная лента (#821 п.3) ───────────────────────────────────

def test_a2_night_slot_bot_loop_line():
    slot = _extract("NightSlot", APP_SRC, 'OutboxPut("bot-loop"')
    assert 'OutboxPut("usage-by-key"' in slot  # рядом с usage-by-key, не вместо
    assert "NightBotLoopLine()" in slot
    line = _extract("NightBotLoopLine", APP_SRC, "bot_loop_day_")
    assert "date('now', '+3 hours')" in line, "дата суток — Минск (+3), как TeamLoopDayBump"
    assert "СРАБОТАЛ ЛИМИТ" in line, "алерт-форма: сработавшие лимиты помечаются явно"
    # тихий день — пустая строка (outbox без мусора)
    assert 'return ""' in line


# ── СТАТИКА A.3: гварды TeamConsult ────────────────────────────────────────

def test_a3_team_consult_guard_order_and_charge():
    consult = _extract("TeamConsult", TEAM_SRC, "TeamLoopTurnGuard", path="dept/team.mlog")
    guard_pos = consult.index("TeamLoopTurnGuard(from_dept")
    budget_pos = consult.index('TeamEnvCount("TEAM_MAX_CONSULTS"')
    assert guard_pos < budget_pos, (
        "гвард раундов ДО бюджетных гвардов: заблокированный раунд не тратит "
        "ни консультации, ни LLM-вызовы (DoD «бюджет не расходится»)")
    charge_pos = consult.index("TeamLoopTurnCharge()")
    budget_charge_pos = consult.index("TeamBudgetCharge()")
    ok_pos = consult.index('"status=ok to="')
    assert budget_charge_pos < charge_pos < ok_pos, (
        "инкремент раунда — только после состоявшегося ответа (charge после "
        "бюджета, до ok-аудита)")
    guard_def = _extract("TeamLoopTurnGuard", TEAM_SRC, "BOT_MAX_ROUNDS_TURN", path="dept/team.mlog")
    assert "TeamBudgetCharge" not in guard_def and "TeamLLMCharge" not in guard_def, (
        "Guard не тратит бюджет — только считает и пишет аудит")
    assert 'TeamEnvCount("BOT_MAX_ROUNDS_TURN", 3.0)' in guard_def
    used_def = _extract("TeamLoopTurnUsed", TEAM_SRC, "bot_loop_turn", path="dept/team.mlog")
    assert "3600.0" in used_def, "TTL 1 ч: при пропавшем сбросе счётчик не застревает навечно"
    bump = _extract("TeamLoopDayBump", TEAM_SRC, "date('now', '+3 hours')", path="dept/team.mlog")
    assert "bot_loop_day_" in bump


# ── ИНТЕГРАЦИЯ A.4: настоящий bin/mlog serve (DoD наряда) ──────────────────

def _harness_mlog(port):
    """Харнесс: НАСТОЯЩИЕ TeamLoop* + TeamEnvCount + NightBotLoopLine;
    AuditLog — стаб, пишущий в настоящую audit_log (схему создаёт Python)."""
    team = TEAM_SRC
    app = APP_SRC
    parts = [
        "// #821 BOT-LOOP-1: автогенерируемый харнесс — настоящие прод-паттерны\n"
        "// гвардов раундов; AuditLog — стаб в настоящую audit_log.\n"
        "// Мост как в entrypoint.sh прода (№391 redact-барьеры).\n"
        'profile legacy { egress: permissive_with_audit }\n\n'
        'db { url: env("DATABASE_URL") }\n\n',
        _extract("TeamIsNumberish", team, "return false", path="dept/team.mlog"),
        "\n\n",
        _extract("TeamEnvCount", team, "env_or", path="dept/team.mlog"),
        "\n\n",
        _extract("TeamLoopTurnUsed", team, "bot_loop_turn", path="dept/team.mlog"),
        "\n\n",
        _extract("TeamLoopTurnGuard", team, "BOT_MAX_ROUNDS_TURN", path="dept/team.mlog"),
        "\n\n",
        _extract("TeamLoopTurnCharge", team, "bot_loop_turn", path="dept/team.mlog"),
        "\n\n",
        _extract("TeamLoopHumanReset", team, "bot_loop_turn", path="dept/team.mlog"),
        "\n\n",
        _extract("TeamLoopDayBump", team, "date('now', '+3 hours')", path="dept/team.mlog"),
        "\n\n",
        _extract("NightBotLoopLine", app, "bot_loop_day_"),
        "\n\n",
        "pattern AuditLog(action: String, dept: String, details: String) -> String {\n"
        "  // стаб прод-формы utils.mlog (action/actor='system'/dept/details/status)\n"
        '  let _ = db_execute("INSERT INTO audit_log (action, actor, dept, details, status) VALUES (?, \'system\', ?, ?, \'ok\')", [action, dept, details])\n'
        '  return "ok"\n'
        "}\n\n"
        + f"mlogserver {{\n  port: {port}\n  host: \"127.0.0.1\"\n\n"
        + '  route "/round" method=GET {\n'
        + "    // полный цикл TeamConsult-раунда: гвард ДО, charge ПОСЛЕ ok.\n"
        + "    // Untrusted query_param — мойка у источника (redact all, идиома\n"
        + "    // №806/gh#1317: TeamConsult моет тело навыка тем же образом),\n"
        + "    // решение if — по мытому значению (гейт UNTRUSTED_DECISION).\n"
        + '    let g = redact(TeamLoopTurnGuard(redact(query_param("from"), "all"), redact(query_param("to"), "all"), redact(query_param("skill"), "all")), "all")\n'
        + '    if starts_with(g, "block|") then { return g }\n'
        + "    let _ = TeamLoopTurnCharge()\n"
        + '    return "ok"\n'
        + "  }\n"
        + '  route "/reset" method=GET {\n'
        + "    return TeamLoopHumanReset()\n"
        + "  }\n"
        + '  route "/day-line" method=GET {\n'
        + "    return NightBotLoopLine()\n"
        + "  }\n"
        + "}\n",
    ]
    return "".join(parts)


def _free_port(preferred):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


class _Serve:
    """bin/mlog serve — по образцу tests/test_night_lock.py A.4."""

    def __init__(self, port):
        self.dir = tempfile.mkdtemp(prefix="n821-serve-")
        self.port = _free_port(port)
        self.db = os.path.join(self.dir, "fosved.db")
        # audit_log создаёт Python (прод-порядок: Flask поднимает схему раньше)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "timestamp TEXT DEFAULT (datetime('now')), action TEXT, actor TEXT, dept TEXT, details TEXT, status TEXT)")
        con.commit()
        con.close()
        src = os.path.join(self.dir, "harness.mlog")
        with open(src, "w", encoding="utf-8") as f:
            f.write(_harness_mlog(self.port))
        env = dict(os.environ)
        env.update({
            "DATABASE_URL": f"sqlite:{self.db}",
            "METALOGOS_ENV_ALLOWLIST": "BOT_MAX_ROUNDS_TURN,DATABASE_URL",
            "METALOGOS_SERVE_BACKEND": "vm",
            "METALOGOS_HTTP_ALLOW_PRIVATE": "1",
            "METALOGOS_DATA_DIR": self.dir,
        })
        os.chmod(MLOG, 0o755)
        self.log = open(os.path.join(self.dir, "serve.log"), "w")
        self.proc = subprocess.Popen(
            [str(MLOG), "serve", src], cwd=self.dir, env=env,
            stdout=self.log, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid)
        self.url = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 90
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = open(self.log.name, errors="replace").read()[-800:]
                raise RuntimeError(f"mlog serve умер при старте:\n{tail}")
            try:
                requests.get(self.url + "/day-line", timeout=2)
                return
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("mlog serve не поднялся за 90 c")

    def stop(self):
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception:
                pass


@pytest.fixture(scope="module")
def serve():
    if os.name != "posix" or not MLOG.exists():
        pytest.skip("нужен bin/mlog (Linux)")
    s = _Serve(10421)
    yield s
    s.stop()


def test_a4a_dialog_stalls_after_3_rounds_without_human(serve):
    """DoD: смоделированный деп-деп диалог глохнет после 3 раундов без человека."""
    url = serve.url + "/round?from=lz&to=qa&skill=risk_review"
    outcomes = [requests.get(url, timeout=10).text for _ in range(4)]
    assert outcomes[:3] == ["ok", "ok", "ok"], outcomes
    assert outcomes[3].startswith("block|"), outcomes
    assert "3 раундов департамент↔департамент без человека" in outcomes[3]
    assert "BOT_MAX_ROUNDS_TURN" in outcomes[3]
    # 5-й тоже блокируется — глохнет, пока не придёт человек
    assert requests.get(url, timeout=10).text.startswith("block|")


def test_a4b_human_message_unblocks_and_budget_not_wasted(serve):
    """DoD: человеческое сообщение снимает блок; остановка не тратила бюджет —
    гвард идёт до бюджетных начислений (A.3) и сам ничего не начисляет."""
    assert requests.get(serve.url + "/reset", timeout=10).text == "ok"
    assert requests.get(serve.url + "/round?from=lz&to=qa&skill=risk_review",
                        timeout=10).text == "ok"


def test_a4c_audit_journal_records_who_where_how_many(serve):
    """#821 п.4: аудит сработавших лимитов — кто инициатор, куда, сколько раундов."""
    con = sqlite3.connect(serve.db)
    rows = con.execute(
        "SELECT dept, details FROM audit_log WHERE action = 'bot_loop_guard' "
        "AND details LIKE '%rounds_limit%'").fetchall()
    con.close()
    assert rows, f"rounds_limit-записей нет; вся audit_log: {sqlite3.connect(serve.db).execute('SELECT action, details FROM audit_log').fetchall()}"
    dept, details = rows[0]
    assert dept == "lz", "инициатор диалога в аудите"
    assert "to=qa" in details and "skill=risk_review" in details
    assert "used=3" in details and "max=3" in details


def test_a4d_night_line_counts_rounds_and_blocks(serve):
    """Ночная строка (п.3): сутки с блокировкой помечены алертом.

    Автономный сценарий (не зависит от порядка тестов): reset (диалог-диалог
    дневные счётчики НЕ сбрасываются — reset гасит только turn-счётчик),
    3 раунда ok + 1 блокированный. При полном прогоне поверх a4a числа выше —
    проверяем форму и минимум."""
    requests.get(serve.url + "/reset", timeout=10)
    url = serve.url + "/round?from=lz&to=qa&skill=risk_review"
    outcomes = [requests.get(url, timeout=10).text for _ in range(4)]
    assert outcomes[:3] == ["ok", "ok", "ok"], outcomes
    assert outcomes[3].startswith("block|"), outcomes
    resp = requests.get(serve.url + "/day-line", timeout=10)
    line = resp.text
    assert line != "", (
        f"day-line пуст: status={resp.status_code}; log tail: "
        f"{open(serve.log.name, errors='replace').read()[-600:]}")
    assert "Бот-раунды (деп↔деп) за сутки" in line
    consults = int(re.search(r"за сутки: (\d+) консультаций", line).group(1))
    blocks = int(re.search(r"СРАБОТАЛ ЛИМИТ: (\d+) блокировок", line).group(1))
    assert consults >= 3 and blocks >= 1, line


# ── ИНТЕГРАЦИЯ A.5: budget-синергия (п.3) ──────────────────────────────────

def test_a5_budget_bot_rounds_snapshot(tmp_path, monkeypatch):
    """bot_rounds_today(): окно суток по Минску; status_snapshot несёт bot_rounds.

    Изоляция БД — monkeypatch по core.DB_FILE (budget берёт из core ФУНКЦИЮ
    _query, она читает глобал на вызове) — БЕЗ importlib.reload: в полном
    прогоне env DATABASE_PATH к моменту теста перетёрт поздними модулями
    коллекции, и reload(core) из env уводил core на ЧУЖУЮ базу навсегда
    (прод 18.12: night_lock «рёбра фазы 3 не закоммичены» — handler писал
    в routes_admin.DB_FILE, тест читал перезаряженный core.DB_FILE)."""
    from proxy import core, budget
    db_dir = tmp_path / "b"
    db_dir.mkdir(parents=True, exist_ok=True)  # core._db() каталог не создаёт
    monkeypatch.setattr(core, "DB_PATH", str(db_dir))
    monkeypatch.setattr(core, "DB_FILE", str(db_dir / "fosved.db"))
    core.init_db()
    day = budget.bot_rounds_today()["day_minsk"]
    con = sqlite3.connect(core.DB_FILE)
    rows = [
        ("team_consult", "lz", "status=ok to=qa skill=risk_review cost_llm=2.0", "datetime('now')"),
        ("team_consult", "lz", "status=ok to=qa skill=risk_review cost_llm=1.0", "datetime('now')"),
        ("team_consult", "qa", "status=cache_hit to=lz skill=forecast", "datetime('now')"),  # не ok
        ("bot_loop_guard", "lz", "rounds_limit to=qa skill=risk_review used=3.0 max=3.0", "datetime('now')"),
        ("bot_loop_guard", "webhook", "drop=pure_echo via_bot=6450177335", "datetime('now')"),
        ("team_consult", "lz", "status=ok to=qa skill=risk_review cost_llm=2.0",
         "datetime('now', '-1 day')"),  # вчера — вне окна Минска
    ]
    for event, dept, details, when in rows:
        con.execute(
            f"INSERT INTO audit_log (action, dept, details, timestamp) "
            f"VALUES (?, ?, ?, {when})", (event, dept, details))
    con.commit()
    con.close()
    snap = budget.bot_rounds_today()
    assert snap["consults_ok"] == 2, snap
    assert snap["rounds_limit_blocks"] == 1, snap
    assert snap["self_echo_drops"] == 1, snap
    assert snap["day_minsk"] == day
    status = budget.status_snapshot()
    assert "bot_rounds" in status, "budget-срез несёт счётчик бот-раундов (#821 п.3)"
    assert status["bot_rounds"]["rounds_limit_blocks"] == 1

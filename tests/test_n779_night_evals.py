#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #779 (NIGHT-EVALS-1, P2): ночные evals не стартуют — «старт не удался (нет job_id)».

Прод-факт 25.11 (две ночи подряд, стабильный): night-tick: …
evals=FAIL(старт не удался (нет job_id)) … night=ok.

Ответ наряда п.1 (какой джоб запускается, где ждётся job_id; причина пустого
job_id — «не создался / не прочитался / гонка»):
- джоб: фоновое задание реестра proxy/jobs (n596 A.2), старт — POST
  /scheduler/golden-evals?async=1 (routes_tail), ждётся job_id в ответе,
  далее PollJobStatus поллит /scheduler/golden-evals/status?job=<id> до done;
- «не создался и не прочитался» — место одно: гард cron_secret_ok на приёме.
  Эра 0.32.0: mlog-слот слал секрет hash-form (redact hash_only, №443), а
  приёмник сверял только [:16]-дайджест → 403 «Forbidden» → у ответа нет
  job_id → строка «старт не удался (нет job_id)» каждую ночь. Фиксы на main:
  #788 «принимаем ОБЕ формы» + #784 ст.4b-1 (loopback-без-XFF = доверенный
  контекст №376) и ст.4b-2 (секрет из URL убран вовсе). Гонки старта нет:
  реестр пишет job_id ДО старта потока (proxy/jobs.start_job).

Здесь (живой прогон, как в прод: bin/mlog serve → Flask :4000):
- A. РЕПРОДУКЦИЯ СИМПТОМА эры 0.32.0: приёмник отвечает 403 на старт →
  ночной тик приносит ровно прод-строку «evals=FAIL(старт не удался (нет
  job_id))» — место пустого job_id воспроизведено (наряд п.1);
- B. ФИКС НА MAIN (наряд п.2+п.3): НАСТОЯЩИЙ NightTickSlot (фаза evals
  целиком из dept/scheduler.mlog) против живого Flask с НАСТОЯЩИМИ
  маршрутами proxy.routes_tail (старт + статус) и НАСТОЯЩИМ реестром
  proxy/jobs; _golden_evals_impl — быстрый стаб (LLM не зовётся).
  Критерий наряда п.3: ДВА прогона ночного тика — evals=ok оба (свежая
  база на прогон: фазы не skip(dup), попытка-гейт чист);
- C. ГВАРД golden-наборов: пустой tests/golden → маршрут отвечает «no
  golden sets found» БЕЗ job_id → тот же симптом вернётся молча. Наборы
  обязаны быть в репо (в прод-образ попадают: COPY . . + .dockerignore
  tests/ не исключает).

Диагностика на живой пробе (зафиксирована, для будущих харнесов): 0.42.0
№845 — http_post это irreversible-carrier, гейт отказывает BE-FORE the
action (IRREVERSIBLE_NO_GRANT) без прод-пермита app.mlog:1
«profile capability { allow_carrier: "http_post" … }». Харнесс несёт
пермит; харнессы прежней эры (без пермита) молча убивают фазы с POST —
их http_get работает, http_post нет.

Мутационный самотест: сломать приёмник (403) — тест A краснеет ровно
прод-строкой; поднять «no golden sets» — гвард C краснеет.
"""
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('OWNER_TELEGRAM_ID', '12345')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n779-evals-test')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')
os.environ.setdefault('CRON_SECRET', 'cron-test-secret-n779')

import llm_proxy  # noqa: E402,F401 — конвенция: env до импорта
from proxy import routes_tail as rt  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MLOG_BIN = os.path.join(REPO, "bin", "mlog")
APP_MLOG = os.path.join(REPO, "app.mlog")
SCHED_MLOG = os.path.join(REPO, "dept", "scheduler.mlog")

TOKEN_N779 = "tok-n779-mlog-12345678"
FLASK_PORT = 4000  # как в прод: mlog-слот зовёт http://127.0.0.1:4000/…


# ── Извлечение прод-паттернов (идиома test_night_lock) ────────────────────

def _extract(pattern_name, src, extra_assert=None, path="app.mlog"):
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


def _harness_mlog(port):
    """Харнесс: НАСТОЯЩИЕ InitDB/OutboxPut/NightTickSlot/PollJobStatus из
    прода; NightSlot/AuditLog/LZ-* — стабы (тихие, не падают: вопрос наряда
    — фаза evals, не ночные сбои других фаз). Декларация БД — как в app.mlog."""
    app_src = open(APP_MLOG, encoding='utf-8').read()
    sched_src = open(SCHED_MLOG, encoding='utf-8').read()
    utils_src = open(os.path.join(REPO, "dept", "utils.mlog"), encoding='utf-8').read()

    init_db_text = _extract("InitDB", app_src,
                            "CREATE TABLE IF NOT EXISTS audit_log")
    outbox_text = _extract("OutboxPut", sched_src, "owner_outbox")
    tick_text = _extract("NightTickSlot", sched_src, 'OutboxPut("night-tick"',
                         path="dept/scheduler.mlog")
    guard_text = (
        _extract("NightPhaseDone", sched_src, 'return "new"', path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightPhaseMark", sched_src, "UPDATE night_run_state", path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightPhaseBegin", sched_src, 'return "acquired"', path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightTickAttemptDay", sched_src, "date('now', '+3 hours')", path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightTickAttemptMax", sched_src, "return 2.0", path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightTickAttemptGate", sched_src, "finished_at IS NULL", path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightTickAttemptOpen", sched_src, "INSERT INTO night_tick_attempts", path="dept/scheduler.mlog")
        + "\n\n"
        + _extract("NightTickAttemptClose", sched_src, "SET finished_at", path="dept/scheduler.mlog")
    )
    tryval_text = _extract("TryVal", utils_src, "return")
    colguard_text = (
        _extract("ColumnExists", utils_src, "pragma_table_info", path="dept/utils.mlog")
        + "\n\n"
        + _extract("AlterColIfMissing", utils_src, "ColumnExists", path="dept/utils.mlog")
    )
    # #620: VM компилирует файл целиком — PollJobStatus нужен НАСТОЯЩИЙ
    poll_text = _extract("PollJobStatus", sched_src, "http_get", path="dept/scheduler.mlog")
    init_db_text = init_db_text.replace("let _ = LZDataMaintain()",
                                        "let _ = LZDataMaintainStub()")
    assert "LZDataMaintainStub()" in init_db_text, "подмена LZDataMaintain не удалась"
    init_db_text = init_db_text.replace("let _ = LZWatchSeedCategory()",
                                        "let _ = LZWatchSeedCategoryStub()")
    assert "LZWatchSeedCategoryStub()" in init_db_text, "подмена LZWatchSeedCategory не удалась"
    # фаза night — тихий стаб: вопрос наряда — фаза evals
    tick_text = tick_text.replace("let tr_night = try NightSlot()",
                                  "let tr_night = try NightSlotStub()")
    assert "NightSlotStub()" in tick_text, "подмена NightSlot не удалась"

    return (
        "// #779: автогенерируемый харнесс — НАСТОЯЩИЕ InitDB/OutboxPut/\n"
        "// NightTickSlot/PollJobStatus из прода; NightSlot/AuditLog/LZ-* —\n"
        "// тихие стабы. Мост как в entrypoint.sh прода.\n"
        "// №845 (0.42.0): http_post — irreversible-carrier, гейт BE-FORE the\n"
        "// action; харнесс несёт прод-пермит из app.mlog:1 (без него фаза\n"
        "// evals умирает IRREVERSIBLE_NO_GRANT — диагностика наряда #779).\n"
        + "profile capability { allow_carrier: \"http_post\" allow_carrier: \"send_message\" allow_carrier: \"exec\" }\n\n"
        + "profile legacy { egress: permissive_with_audit }\n\n"
        + "db { url: env(\"DATABASE_URL\") }\n\n"
        + tryval_text + "\n\n"
        + colguard_text + "\n\n"
        + init_db_text + "\n\n"
        + outbox_text + "\n\n"
        + guard_text + "\n\n"
        + poll_text + "\n\n"
        + tick_text + "\n\n"
        + "pattern NightSlotStub() -> String {\n"
        + "  return \"ok\"\n"
        + "}\n\n"
        + "pattern LZDataMaintainStub() -> String {\n"
        + "  return \"ok\"\n"
        + "}\n\n"
        + "pattern LZWatchSeedCategoryStub() -> String {\n"
        + "  return \"ok\"\n"
        + "}\n\n"
        + "pattern AuditLog(action: String, dept: String, details: String) -> String {\n"
        + "  return \"ok\"\n"
        + "}\n\n"
        + f"mlogserver {{\n  port: {port}\n  host: \"127.0.0.1\"\n\n"
        + "  route \"/ping\" method=GET {\n    return \"pong\"\n  }\n"
        + "  route \"/run-tick\" method=GET {\n    return NightTickSlot()\n  }\n"
        + "}\n"
    )


def _free_port(preferred):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


class _Serve:
    """subprocess bin/mlog serve (по образцу test_night_lock); readiness —
    /ping (не /run-tick: тик — предмет теста, лишний прогон менял бы фазы)."""

    def __init__(self, port):
        self.dir = tempfile.mkdtemp(prefix="n779-serve-")
        self.port = _free_port(port)
        self.db = os.path.join(self.dir, "fosved.db")
        # прод-порядок: Flask поднимает схему раньше первого тика —
        # owner_outbox создаёт Python init_db (в харнессе делаем то же)
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE IF NOT EXISTS owner_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "created_at TEXT DEFAULT (datetime('now')), source TEXT NOT NULL, text TEXT NOT NULL, sent_at TEXT)")
        con.commit()
        con.close()
        src = os.path.join(self.dir, "harness.mlog")
        with open(src, "w", encoding="utf-8") as f:
            f.write(_harness_mlog(self.port))
        env = dict(os.environ)
        env.update({
            "DATABASE_URL": f"sqlite:{self.db}",
            "CRON_SECRET": TOKEN_N779,
            "METALOGOS_ENV_ALLOWLIST": "CRON_SECRET,DATABASE_URL",
            "METALOGOS_SERVE_BACKEND": "vm",
            "METALOGOS_HTTP_ALLOW_PRIVATE": "1",
            "METALOGOS_DATA_DIR": self.dir,
        })
        os.chmod(MLOG_BIN, 0o755)
        self.log = open(os.path.join(self.dir, "serve.log"), "w")
        self.proc = subprocess.Popen(
            [MLOG_BIN, "serve", src], cwd=self.dir, env=env,
            stdout=self.log, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid)
        self.url = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 90
        import requests as _rq
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = open(self.log.name, errors="replace").read()[-800:]
                raise RuntimeError(f"mlog serve умер при старте:\n{tail}")
            try:
                _rq.get(self.url + "/ping", timeout=2)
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
        finally:
            self.log.close()
            shutil.rmtree(self.dir, ignore_errors=True)


# ── Flask-приёмники на :4000 (как прод) ─────────────────────────────────

def _flask_real(monkeypatch):
    """НАСТОЯЩИЕ маршруты routes_tail (старт + статус) на живом Flask
    127.0.0.1:4000; реестр proxy/jobs настоящий; _golden_evals_impl —
    быстрый стаб (LLM не зовётся; наряд про старт, не про прогоны)."""
    from flask import Flask
    from werkzeug.serving import make_server

    flask_app = Flask("n779-probe")
    flask_app.add_url_rule("/scheduler/golden-evals",
                           view_func=rt.scheduler_golden_evals, methods=["POST"])
    flask_app.add_url_rule("/scheduler/golden-evals/status",
                           view_func=rt.scheduler_golden_evals_status, methods=["GET"])

    calls = []

    def _fake_impl(dept_list):
        calls.append(list(dept_list or []))
        return {"status": "ok", "totals": {"tasks_total": 0, "failed": 0},
                "results": []}

    monkeypatch.setattr(rt, "_golden_evals_impl", _fake_impl)

    srv = make_server("127.0.0.1", FLASK_PORT, flask_app, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, calls


def _flask_era403():
    """Симуляция эры 0.32.0: приёмник режет старт 403 «Forbidden» (cron_secret_ok
    не принимал полный дайджест hash_only) — источник прод-симптома."""
    from flask import Flask
    from werkzeug.serving import make_server

    era = Flask("n779-era403")

    def _forbidden():
        return "Forbidden", 403

    era.add_url_rule("/scheduler/golden-evals", view_func=_forbidden, methods=["POST"])
    srv = make_server("127.0.0.1", FLASK_PORT, era, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv


def _port_busy():
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", FLASK_PORT)) == 0


# ── A. РЕПРОДУКЦИЯ СИМПТОМА (наряд п.1) ─────────────────────────────────

@pytest.mark.skipif(not os.path.exists(MLOG_BIN),
                    reason="bin/mlog отсутствует (нестендовая песочница)")
def test_evals_start_era403_reproduces_no_job_id():
    """403 на старте (эра 0.32.0) → тик приносит РОВНО прод-строку
    «evals=FAIL(старт не удался (нет job_id))» — место пустого job_id
    воспроизведено: гард приёмника, ответ без job_id."""
    if _port_busy():
        pytest.skip(f"порт {FLASK_PORT} занят — приёмник не поднять")
    srv = _flask_era403()
    s = _Serve(11217)
    try:
        import requests as _rq
        report = _rq.get(s.url + "/run-tick", timeout=150).text
        assert "evals=FAIL(старт не удался (нет job_id))" in report, (
            "прод-симптом не воспроизведён:\n" + report[:400])
    finally:
        s.stop()
        srv.shutdown()


# ── B. ФИКС НА MAIN: старт живьём, два прогона — evals=ok оба ────────────

@pytest.mark.skipif(not os.path.exists(MLOG_BIN),
                    reason="bin/mlog отсутствует (нестендовая песочница)")
def test_evals_start_ok_two_night_tick_runs(monkeypatch):
    """Наряд #779 п.2+п.3: фаза evals стартует живьём (job_id создан и
    прочитан, реестр настоящий), пишет статус в night-tick-строку; ДВА
    прогона ночного тика — evals=ok оба (критерий наряда)."""
    if _port_busy():
        pytest.skip(f"порт {FLASK_PORT} занят — приёмник не поднять")
    srv, calls = _flask_real(monkeypatch)
    try:
        reports = []
        for _run in range(2):
            s = _Serve(11218)
            try:
                import requests as _rq
                reports.append(_rq.get(s.url + "/run-tick", timeout=150).text)
            finally:
                s.stop()
        for i, report in enumerate(reports, 1):
            assert " evals=ok" in report, (
                f"прогон {i}: фаза evals не ok — старт сломан:\n" + report[:400])
            assert "evals=FAIL" not in report, (
                f"прогон {i}: evals=FAIL вернулся:\n" + report[:400])
            assert "night=ok" in report, (
                f"прогон {i}: тик уронила другая фаза:\n" + report[:400])
        # job_id создан и прочитан: обе ночи завели задание и дождались done
        assert len(calls) == 2, f"прогонов golden-заданий {len(calls)} (ожидалось 2): {calls}"
        assert all(c for c in calls), (
            f"golden-задание стартовало с пустым списком департаментов: {calls}")
    finally:
        srv.shutdown()


# ── C. ГВАРД golden-наборов (молчаливый возврат симптома) ───────────────

def test_golden_sets_present_for_night_evals():
    """#779: пустой tests/golden → маршрут отвечает «no golden sets found»
    БЕЗ job_id → ночная фаза снова молча даст «старт не удался (нет job_id)».
    Наборы обязаны быть в репо; в прод-образ попадают (COPY . . + .dockerignore
    без исключения tests/ — проверено при разборе наряда)."""
    from pathlib import Path
    sets = sorted(p.stem for p in
                  (Path(REPO) / "tests" / "golden").glob("*.json"))
    assert sets, "tests/golden пуст — ночные evals не стартуют (нет job_id)"

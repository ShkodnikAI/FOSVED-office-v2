#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #828 RUNJOURNAL-1: единый журнал прогона ночного цикла.

Гварды (DoD наряда):
- формат: events.jsonl / usage.json / result.json / manifest.json,
  schema_version везде; один ночной цикл = один каталог runs/<дата>/;
- run_id: чеканка при первом событии, прогоны одного дня делят каталог,
  зазор RUNJOURNAL_GAP_SECS разделяет прогоны (догон после рестарта — новый);
- ретраи: повторный вызов фазы в прогоне — attempt N;
- usage: окно прогона, calls_without_usage — 0/0-токены считаются отдельно,
  токенам не приписываются («Counts are not invoices»);
- result: ok / failed (HTTP-код, причина job) / running / unknown,
  overall ok / partial / failed / incomplete;
- DoD «агент упал посреди ночи»: постмортем из трёх файлов без логов —
  где оборвалось видно по последнему событию и срезу result;
- manifest: SHA-256 событий/usage/result + dead-letter ночи, LLM-трейс дня,
  последний бэкап;
- фасад: after_request-хук (phase/task_created/task_status/message_sent),
  отправка исходящих журналируется только в живой прогон (дневной трафик
  прогоны не создаёт), install идемпотентен, отказ — fail-open;
- модуль без flask-импортов на верхнем уровне (doctor/скрипты импортируют
  его без приложения);
- doctor #823 (п.6): журнал — первый чек диагностики, уровни OK/WARN/CRIT.
"""
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from flask import Flask, jsonify, request

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import proxy.run_journal as rj  # noqa: E402


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Изоляция: DATABASE_PATH на tmp (модуль читает env на каждом вызове)."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    monkeypatch.setenv("RUNJOURNAL_GAP_SECS", "10800")
    return tmp_path


def _seed_usage(db_path, rows):
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE IF NOT EXISTS token_usage ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, dept TEXT, provider TEXT, "
        "model TEXT, input_tokens TEXT, output_tokens TEXT, cost_usd TEXT, "
        "request_type TEXT, created_at TEXT DEFAULT (datetime('now')))")
    con.executemany(
        "INSERT INTO token_usage (dept, input_tokens, output_tokens, "
        "cost_usd, created_at) VALUES (?,?,?,?,?)", rows)
    con.commit()
    con.close()


def _facade():
    """Мини-фасад с ночными фазами и отправками (вне тяжёлого core)."""
    app = Flask(__name__)
    app.url_map.strict_slashes = False

    @app.get("/cron/backup")
    def _backup():
        return jsonify({"status": "ok"})

    @app.post("/scheduler/golden-evals")
    def _evals():
        if request.args.get("async") == "1":
            return jsonify({"status": "accepted", "job_id": "job42"})
        return jsonify({"status": "ok"})

    @app.get("/scheduler/golden-evals/status")
    def _evals_status():
        return jsonify({"status": "done"})

    @app.post("/admin-ua/night-cycle/status")
    def _night_status():
        return jsonify({"status": "failed", "error": "grapher chunk"})

    @app.post("/tg-api/<method>")
    def _tg(method):
        return jsonify({"ok": True})

    return app


# ── Формат и файлы каталога ────────────────────────────────────────────────


def test_event_schema_and_catalog_files(data_dir):
    run_id = rj.journal_event("phase", "backup", "/cron/backup",
                              status=200, detail={"method": "GET"})
    assert run_id == "run1"
    date = rj.latest_catalog()
    assert date == rj._minsk_day()  # дата ночи по Минску — ключ каталога
    evs = rj.read_events(date)
    assert len(evs) == 1
    ev = evs[0]
    for key in ("schema_version", "ts", "run_id", "event", "agent", "path",
                "status", "attempt", "detail"):
        assert key in ev, f"events.jsonl без поля {key}"
    assert ev["schema_version"] == 1 and ev["event"] == "phase"
    assert ev["status"] == 200 and ev["attempt"] == 1
    # прогон пишет все файлы каталога (п.1–5 наряда)
    for name in ("events.jsonl", "usage.json", "result.json",
                 "manifest.json", "state.json"):
        assert (data_dir / "runs" / date / name).exists(), f"нет {name}"
    assert rj.read_result(date)["schema_version"] == 1
    assert rj.read_usage(date)["schema_version"] == 1
    man = rj.read_manifest(date)
    assert man["artifacts"]["events.jsonl"]["sha256"] == hashlib.sha256(
        (data_dir / "runs" / date / "events.jsonl").read_bytes()).hexdigest()


# ── run_id: чеканка, зазор, прогоны дня делят каталог ──────────────────────


def test_run_gap_mints_new_run(data_dir, monkeypatch):
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=200)
    date = rj.latest_catalog()
    assert [e["run_id"] for e in rj.read_events(date)] == ["run1", "run1"]
    # догон через часы после смерти контейнера — честно новый прогон (#728)
    monkeypatch.setenv("RUNJOURNAL_GAP_SECS", "0")
    time.sleep(0.01)
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    evs = rj.read_events(date)
    assert [e["run_id"] for e in evs] == ["run1", "run1", "run2"]
    res = rj.read_result(date)
    assert [r["run_id"] for r in res["runs"]] == ["run1", "run2"]


def test_catalog_shared_same_day(data_dir):
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=200)
    evs = rj.read_events(rj.latest_catalog())
    assert {e["run_id"] for e in evs} == {"run1"}


# ── Ретраи: повторный вызов фазы — attempt N ───────────────────────────────


def test_retry_attempt_numbers(data_dir):
    rj.journal_event("phase", "evals", "/scheduler/golden-evals", status=503)
    rj.journal_event("phase", "evals", "/scheduler/golden-evals", status=503)
    rj.journal_event("phase", "evals", "/scheduler/golden-evals", status=200)
    date = rj.latest_catalog()
    evs = rj.read_events(date)
    assert [e["attempt"] for e in evs] == [1, 2, 3]  # ретраи видны
    res = rj.read_result(date)
    task = res["runs"][0]["tasks"][0]
    assert task["status"] == "ok" and task["attempts"] == 3


def test_task_status_polls_are_not_attempts(data_dir):
    rj.journal_event("task_created", "evals", "/scheduler/golden-evals",
                     status=200, detail={"job_id": "j1"})
    rj.journal_event("task_status", "evals", "/scheduler/golden-evals/status",
                     status=200, detail={"job": "j1", "state": "running"})
    rj.journal_event("task_status", "evals", "/scheduler/golden-evals/status",
                     status=200, detail={"job": "j1", "state": "done"})
    evs = rj.read_events(rj.latest_catalog())
    assert [e["event"] for e in evs] == ["task_created", "task_status",
                                        "task_status"]
    assert all(e["attempt"] is None for e in evs[1:])  # поллинг — не попытки
    res = rj.read_result(rj.latest_catalog())
    assert res["runs"][0]["tasks"][0]["attempts"] == 1


# ── usage.json: окно прогона, provider не отдал usage ──────────────────────


def test_usage_window_and_missing_usage(data_dir):
    rj.journal_event("phase", "night", "/admin-ua/night-cycle", status=200)
    t_mid = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()  # naive-UTC, как providers.py
    _seed_usage(data_dir / "fosved.db", [
        ("osp", "1000", "200", "0.01", t_mid),
        ("osp", "500", "50", "0.005", t_mid),
        ("lz", "0", "0", "0.0", t_mid),  # provider не отдал usage
        ("qa", "3000", "400", "0.02",
         (datetime.now(timezone.utc) - timedelta(days=2)).replace(tzinfo=None).isoformat()),  # вне окна
    ])
    rj.journal_event("phase", "keys", "/admin/keys/night-check", status=200)
    usage = rj.read_usage(rj.latest_catalog())
    run = usage["runs"][0]
    assert run["agents"]["osp"]["calls"] == 2
    assert run["agents"]["osp"]["input_tokens"] == 1500
    assert run["agents"]["osp"]["output_tokens"] == 250
    assert run["agents"]["osp"]["cost_usd"] == 0.015
    # 0/0-токены считаются отдельно, токенам не приписываются
    assert run["agents"]["lz"]["calls"] == 1
    assert run["agents"]["lz"]["input_tokens"] == 0
    assert run["calls_without_usage"] == 1
    assert usage["totals"]["calls_without_usage"] == 1
    assert "qa" not in run["agents"]  # вне окна прогона — не считается


def test_usage_without_db_is_honest(data_dir):
    # БД нет — usage.json пишется пустым, без выдуманных чисел
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    usage = rj.read_usage(rj.latest_catalog())
    assert usage["runs"][0]["agents"] == {}
    assert usage["totals"]["calls"] == 0


# ── result.json: статусы задач и overall ───────────────────────────────────


def test_result_statuses_and_partial(data_dir):
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    rj.journal_event("phase", "indicators",
                     "/scheduler/indicator-pre-reminders", status=500)
    rj.journal_event("task_created", "evals", "/scheduler/golden-evals",
                     status=200, detail={"job_id": "j1"})
    rj.journal_event("task_status", "evals",
                     "/scheduler/golden-evals/status", status=200,
                     detail={"job": "j1", "state": "failed",
                             "error": "задание failed: таймаут чанков"})
    res = rj.read_result(rj.latest_catalog())
    tasks = {t["task"]: t for t in res["runs"][0]["tasks"]}
    assert tasks["backup"]["status"] == "ok"
    assert tasks["indicators"]["status"] == "failed"
    assert tasks["indicators"]["reason"] == "HTTP 500"
    assert tasks["evals"]["status"] == "failed"
    assert "таймаут чанков" in tasks["evals"]["reason"]
    assert res["runs"][0]["overall"] == "partial"


def test_result_overall_ok_and_failed(data_dir):
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=200)
    assert rj.read_result(rj.latest_catalog())["runs"][0]["overall"] == "ok"
    rj.journal_event("phase", "keys", "/admin/keys/night-check", status=200)
    # отдельный сценарий «всё упало»: (gap=0 → новый прогон)
    os.environ["RUNJOURNAL_GAP_SECS"] = "0"
    time.sleep(0.01)
    rj.journal_event("phase", "backup", "/cron/backup", status=502)
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=502)
    res = rj.read_result(rj.latest_catalog())
    assert res["runs"][1]["overall"] == "failed"
    assert res["runs"][0]["overall"] == "ok"  # история не переписана


# ── DoD: «агент упал посреди ночи» — постмортем без логов ──────────────────


def test_dod_agent_died_midnight_postmortem(data_dir, monkeypatch):
    # ночь шла: backup ok, evals запущен и поллится running — процесс умер
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    rj.journal_event("task_created", "evals", "/scheduler/golden-evals",
                     status=200, detail={"job_id": "j7"})
    rj.journal_event("task_status", "evals",
                     "/scheduler/golden-evals/status", status=200,
                     detail={"job": "j7", "state": "running"})
    date = rj.latest_catalog()
    # ... контейнер умер: событий больше нет, финализации нет
    # утро: инцидент восстанавливается из журнала без логов
    evs = rj.read_events(date)
    assert evs[-1]["detail"]["state"] == "running"  # где оборвалось
    res = rj.read_result(date)
    tasks = {t["task"]: t for t in res["runs"][0]["tasks"]}
    assert tasks["evals"]["status"] == "running"  # задача не завершена
    assert tasks["backup"]["status"] == "ok"
    assert res["runs"][0]["overall"] == "incomplete"
    # следующая ночь — новый прогон; мёртвый остался в каталоге датой
    monkeypatch.setenv("RUNJOURNAL_GAP_SECS", "0")
    time.sleep(0.01)
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    res2 = rj.read_result(date)
    assert [r["run_id"] for r in res2["runs"]] == ["run1", "run2"]
    assert res2["runs"][0]["overall"] == "incomplete"
    # kill -9 посреди ночи: событие уже на диске (fsync на каждой записи)
    with open(data_dir / "runs" / date / "events.jsonl", encoding="utf-8") as f:
        assert len(f.read().strip().splitlines()) == 4


# ── manifest.json: артефакты ночи с SHA-256 ────────────────────────────────


def test_manifest_day_artifacts(data_dir, monkeypatch):
    # изоляция бэкап-ветки: FORGE_REPOS_DIR прочие сьюты выставляют на свои
    # tmp-стенды — уводим в несуществующий путь, работает fallback data/
    monkeypatch.setenv("FORGE_REPOS_DIR", str(data_dir / "no-forge"))
    date = rj._minsk_day()
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    dl = data_dir / "ingress_queue" / "dead_letter.jsonl"
    dl.parent.mkdir(parents=True)
    dl.write_text('{"ts": 1, "event_id": "u1"}\n', encoding="utf-8")
    tr = data_dir / "traces" / f"llm_{date}.jsonl"
    tr.parent.mkdir(parents=True)
    tr.write_text('{"trace_id": "t1"}\n', encoding="utf-8")
    bundle_dir = data_dir / "forge_exports"
    bundle_dir.mkdir()
    bundle = bundle_dir / "office-20261219.bundle"
    bundle.write_bytes(b"BUNDLE")
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=200)
    man = rj.read_manifest(date)
    arts = man["artifacts"]
    assert {"events.jsonl", "usage.json", "result.json",
            "dead_letter.jsonl", f"llm_{date}.jsonl",
            "office-20261219.bundle"} <= set(arts)
    assert arts["dead_letter.jsonl"]["sha256"] == hashlib.sha256(
        dl.read_bytes()).hexdigest()
    assert arts["office-20261219.bundle"]["sha256"] == hashlib.sha256(
        b"BUNDLE").hexdigest()


# ── Фасад: after_request-наблюдатель ───────────────────────────────────────


def test_facade_hook_journals_phases(data_dir):
    app = _facade()
    rj.install(app)
    c = app.test_client()
    assert c.get("/cron/backup").status_code == 200
    assert c.post("/scheduler/golden-evals?async=1").status_code == 200
    assert c.get("/scheduler/golden-evals/status?job=job42").status_code == 200
    evs = rj.read_events(rj.latest_catalog())
    kinds = [(e["event"], e["agent"], e["status"]) for e in evs]
    assert kinds == [("phase", "backup", 200),
                     ("task_created", "evals", 200),
                     ("task_status", "evals", 200)]
    assert evs[1]["detail"]["job_id"] == "job42"
    assert evs[2]["detail"]["state"] == "done"
    # исход фазы — по статусу задания, не по коду старта (№596 A.2)
    res = rj.read_result(rj.latest_catalog())
    tasks = {t["task"]: t for t in res["runs"][0]["tasks"]}
    assert tasks["evals"]["status"] == "ok"


def test_facade_hook_job_failed_state(data_dir):
    app = _facade()
    rj.install(app)
    c = app.test_client()
    c.post("/scheduler/golden-evals?async=1")
    c.post("/admin-ua/night-cycle/status?job=x")
    evs = rj.read_events(rj.latest_catalog())
    assert evs[-1]["event"] == "task_status"
    assert evs[-1]["detail"]["state"] == "failed"
    res = rj.read_result(rj.latest_catalog())
    tasks = {t["task"]: t for t in res["runs"][0]["tasks"]}
    assert tasks["night"]["status"] == "failed"
    assert "grapher chunk" in tasks["night"]["reason"]


def test_facade_hook_sends_only_in_live_run(data_dir):
    app = _facade()
    rj.install(app)
    c = app.test_client()
    # дневная отправка без прогона — журнал не создаётся
    c.post("/tg-api/sendMessage")
    assert rj.latest_catalog() is None
    # фаза открывает прогон — отправка исходящих журналируется
    c.get("/cron/backup")
    c.post("/tg-api/sendMessage")
    c.post("/tg-api/getFile")          # служебный метод — мимо журнала
    c.post("/tg-api/sendChatAction")
    evs = rj.read_events(rj.latest_catalog())
    kinds = [(e["event"], e["agent"]) for e in evs]
    assert kinds == [("phase", "backup"), ("message_sent", "telegram")]
    assert evs[1]["detail"]["method"] == "sendMessage"


def test_install_idempotent(data_dir):
    app = _facade()
    rj.install(app)
    rj.install(app)
    hooks = [f for f in app.after_request_funcs[None]
             if f.__name__ == "_run_journal_hook"]
    assert len(hooks) == 1


def test_fail_open_unwritable(data_dir, monkeypatch):
    # DATABASE_PATH указывает на файл: записи невозможны — хук не роняет фасад
    blocker = data_dir / "blocker"
    blocker.write_text("x")
    monkeypatch.setenv("DATABASE_PATH", str(blocker))
    assert rj.journal_event("phase", "backup", "/cron/backup",
                            status=200) is None
    app = _facade()
    rj.install(app)
    resp = app.test_client().get("/cron/backup")
    assert resp.status_code == 200  # fail-open (#581)


def test_module_stays_importable_light():
    # doctor/скрипты импортируют модуль без приложения: flask на верхнем
    # уровне запрещён (иначе doctor тянет весь фасад)
    import ast
    tree = ast.parse((REPO_ROOT / "proxy" / "run_journal.py")
                     .read_text(encoding="utf-8"))
    top = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            top.append(node.module or "")
    assert not any(m == "flask" or m.startswith("flask.") for m in top)


# ── Doctor #823 (п.6): журнал — первый чек диагностики ─────────────────────


def _doctor():
    spec = importlib.util.spec_from_file_location(
        "n828_doctor_mod", REPO_ROOT / "scripts" / "doctor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_doctor_journal_first_and_no_journal_ok(data_dir):
    doc = _doctor()
    assert doc.CHECKS[0][0] == "journal"  # диагностика начинается с журнала
    level, lines = doc.check_journal()
    assert level == doc.OK  # журнала нет — свежий стенд (как чек очереди)
    assert any("журнал" in ln for ln in lines)


def test_doctor_journal_crit_on_failed_night(data_dir):
    doc = _doctor()
    rj.journal_event("phase", "backup", "/cron/backup", status=500)
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=500)
    level, lines = doc.check_journal()
    assert level == doc.CRIT
    assert any("backup" in ln and "failed" in ln for ln in lines)
    assert any("overall=failed" in ln for ln in lines)


def test_doctor_journal_warn_partial_and_running(data_dir):
    doc = _doctor()
    rj.journal_event("phase", "backup", "/cron/backup", status=200)
    rj.journal_event("phase", "shop", "/cron/shop-tick", status=500)
    level, _ = doc.check_journal()
    assert level == doc.WARN
    os.environ["RUNJOURNAL_GAP_SECS"] = "0"
    time.sleep(0.01)
    rj.journal_event("task_created", "night", "/admin-ua/night-cycle",
                     status=200, detail={"job_id": "j1"})
    rj.journal_event("task_status", "night",
                     "/admin-ua/night-cycle/status", status=200,
                     detail={"state": "running"})
    level, lines = doc.check_journal()
    assert level == doc.WARN
    assert any("оборван" in ln for ln in lines)


def test_doctor_journal_calls_without_usage_line(data_dir):
    doc = _doctor()
    rj.journal_event("phase", "night", "/admin-ua/night-cycle", status=200)
    t_mid = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    _seed_usage(data_dir / "fosved.db", [("lz", "0", "0", "0.0", t_mid)])
    rj.journal_event("phase", "keys", "/admin/keys/night-check", status=200)
    level, lines = doc.check_journal()
    assert level == doc.OK  # обе фазы ok — ночь здорова, пометка не алерт
    assert any("calls_without_usage=1" in ln for ln in lines)

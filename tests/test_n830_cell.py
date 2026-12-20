#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #830 CELL-1 (research-first): песочница Python-ячеек — гварды.

Проверяется поверхность и лимиты песочницы (scripts/cell_sandbox.py),
пилотные метрики (scripts/cell_pilot.py) и пилот-репорт (DoD наряда):
- sql: только SELECT (INSERT/UPDATE/PRAGMA отклонены; ro+immutable URI);
- import-гвард: socket/requests/urllib/subprocess запрещены; json/math живы;
- fs закрыт дважды: open нет в builtins ячейки; побег read за readlist отклонён;
- лимиты: heap (MemoryError), CPU (бесконечный цикл пойман сигналом),
  потолок вывода (усечение-отказ);
- свежие глобалы: вторая ячейка не видит первую (состояние не разделяется);
- пилот: метрики A/B имеют форму (круги, контекст, экстраполяция токенов),
  надёжность песочницы 10/10 (невалидные пойманы, валидные зелёные);
- репорт DoD: docs/office/research_cell1_pilot.md с четырьмя разделами.
Лимиты в тестах ужаты (heap 32-48 MiB, CPU 1-2 c) — быстрее; прод-значения
в модуле по эталону Hydra.
"""
import json
import os
import sqlite3
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "cell_sandbox", os.path.join(REPO, "scripts", "cell_sandbox.py"))
CS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CS)

_REPORT = os.path.join(REPO, "docs", "office", "research_cell1_pilot.md")


def _db():
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, dept TEXT, v TEXT)")
    con.executemany("INSERT INTO probe (dept, v) VALUES (?,?)",
                    [("osp", "1.5"), ("lz", "2.5"), ("yana", "3.0")])
    con.commit()
    con.close()
    return db


def _cell(db, code, **kw):
    kw.setdefault("heap_mb", 48)
    kw.setdefault("cpu_s", 2)
    kw.setdefault("out_max_b", 8192)
    kw.setdefault("read_roots", [])
    return CS.run_cell(code, db, **kw)


# ── Поверхность: sql только чтение ──────────────────────────────────────────


def test_cell_sql_select_ok_and_readonly_guard():
    db = _db()
    r = _cell(db, "result = tools.sql('SELECT dept, COUNT(*) FROM probe GROUP BY dept')")
    assert r["ok"], r["errors"]
    assert len(r["result"]) == 3
    # запись отклонена (граница наряда: из ячеек — только чтение)
    for bad in ("INSERT INTO probe (dept) VALUES ('x')",
                "UPDATE probe SET dept='x'",
                "DELETE FROM probe",
                "DROP TABLE probe",
                "PRAGMA journal_mode=WAL"):
        r = _cell(db, f"tools.sql({bad!r})")
        assert not r["ok"] and "только SELECT" in r["errors"][0], bad


def test_cell_table_and_tables():
    db = _db()
    r = _cell(db, "result = tools.tables()")
    assert r["ok"] and "probe" in r["result"]
    r = _cell(db, "result = tools.table('probe', 2)")
    assert r["ok"] and r["result"]["columns"] == ["id", "dept", "v"]
    assert len(r["result"]["rows"]) == 2


def test_cell_read_roots_and_escape():
    db = _db()
    r = _cell(db, 'tools.read("../../llm_proxy.py")',
              read_roots=["library"])
    assert not r["ok"] and "readlist" in r["errors"][0]
    r = _cell(db, 'result = tools.read("priority_model.txt")',
              read_roots=["config"])
    assert r["ok"] and isinstance(r["result"], str) and "glm" in r["result"]


# ── Гварды: импорты, fs, лимиты ────────────────────────────────────────────


def test_cell_import_guard_network_and_alive_modules():
    db = _db()
    for mod in ("socket", "requests", "urllib.request", "subprocess"):
        r = _cell(db, f"import {mod}")
        assert not r["ok"] and "import запрещён" in r["errors"][0], mod
    for good in ("json", "math", "decimal", "re"):
        r = _cell(db, f"import {good}\nresult = 'ok'")
        assert r["ok"], (good, r["errors"])


def test_cell_open_and_exec_not_in_builtins():
    db = _db()
    r = _cell(db, 'open("x.txt","w").write("x")')
    assert not r["ok"] and "NameError" in r["errors"][0]
    for name in ("exec", "eval", "compile"):
        r = _cell(db, f'{name}("x=1")')
        assert not r["ok"] and "NameError" in r["errors"][0], name


def test_cell_memory_limit():
    db = _db()
    r = _cell(db, 'x = b"A" * (200 * 1024 * 1024)')
    assert not r["ok"] and "MemoryError" in r["errors"][0]


def test_cell_cpu_limit_breaks_infinite_loop():
    db = _db()
    r = _cell(db, "while True: pass", cpu_s=1)
    assert not r["ok"]
    assert any("cpu" in i for i in r["incidents"]), r["incidents"]


def test_cell_output_cap():
    db = _db()
    r = _cell(db, 'result = "Z" * 50000', out_max_b=8192)
    assert not r["ok"] and "потолка" in r["errors"][0]


def test_cell_fresh_globals_no_shared_state():
    db = _db()
    r1 = _cell(db, "secret = 41")
    assert r1["ok"]
    r2 = _cell(db, "result = secret + 1")  # вторая ячейка НЕ видит первую
    assert not r2["ok"] and "NameError" in r2["errors"][0]


# ── Пилот: форма метрик и надёжность ───────────────────────────────────────


def test_pilot_metrics_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    spec = importlib.util.spec_from_file_location(
        "cell_pilot", os.path.join(REPO, "scripts", "cell_pilot.py"))
    pilot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pilot)
    db = pilot.build_stand_db()
    A = pilot.measure_baseline_A(db)
    B = pilot.measure_cell_B(db, CS)
    assert A["llm_calls"] == 4 and "ctx_chars_total" in A
    assert B["llm_calls"] == 1 and B["ctx_chars_total"] > 0
    assert A["ctx_chars_total"] > 10 * B["ctx_chars_total"]  # данные не в контексте
    assert "ctx_tokens_est" in A and ".." in A["ctx_tokens_est"]  # экстраполяция
    assert B["cell_ok"] is True and B["tool_calls"] == 3
    R = pilot.measure_sandbox_reliability(db, CS)
    assert R["probes"] == 10 and R["invalid_missed"] == 0 and R["valid_broken"] == 0


def test_pilot_report_dod_sections():
    text = open(_REPORT, encoding="utf-8").read()
    for section in ("Спецификация поверхности", "Механизмы песочницы",
                    "Пилот", "Рекомендация", "Honest объём",
                    "immutable", "по его слову", "D4"):
        assert section in text, section
    # метрики репорта соответствуют живому пилоту (свежая цифра в таблице)
    assert "126 091" in text and "234" in text and "10/10" in text

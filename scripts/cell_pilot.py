#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/cell_pilot.py — #830 CELL-1 (research-first): пилот песочницы ячеек.

Задача 3 наряда: пилот на одном отчётном департаменте (Admin — класс ночной
сводки), метрики против текущего базлайна на одинаковых задачах.

Честные границы пилота (фиксируются в пилот-репорте):
- Стенд: SQLite со схемой офиса (init_db из proxy/core.py) + СИНТЕТИЧЕСКИЕ
  данные (реальные объёмы-масштабы заданы руками по статистике таблиц
  офиса; живая прод-БД не читается — research-стенд).
- Метрики контекста — аналитические: считается объём данных, который
  ПРОШЁЛ БЫ через контекст модели в механике кругов (A) против ячейки (B).
- Токен-числа — ЭКСТРАПОЛЯЦИЯ chars/3…4 (json/ru), не измерение живой
  модели: честно помечено.
- Доля ошибок — метрика песочницы (N проб: невалидные ячейки пойманы,
  валидные зелёные), не LLM.

Запуск: python3 scripts/cell_pilot.py [--json]
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

# Пилотная задача S для Admin: сводка за сутки по трём таблицам
TASK_DESC = ("Сводка за сутки: (1) расходы по департаментам (token_usage), "
             "(2) отказы ключей за час (usage_key_calls), "
             "(3) число аудит-событий по типам (audit_log)")

# ── Стенд: схема офиса + синтетика (масштаб реальных суток) ───────────────


def build_stand_db() -> str:
    """Схема — реальный init_db офиса (proxy/core.py); данные — синтетические,
    объёмы масштаба живых суток (помечено в репорте)."""
    os.environ.setdefault("DATABASE_PATH", tempfile.mkdtemp(prefix="cellpilot_"))
    from proxy.core import init_db, DB_FILE
    init_db()
    from proxy.usage_by_key import ensure_schema as _ensure_usage_keys
    _ensure_usage_keys()  # схема ленты #602 живёт в своём модуле
    con = sqlite3.connect(DB_FILE)
    now = "2026-12-20T04:00:00"
    # token_usage: ~600 вызовов за сутки по 14 департаментам
    depts = ["osp", "lz", "yana", "admin", "qa", "legal", "finance",
             "engineering", "marketing", "visual", "dev", "expert",
             "kavalnya", "design"]
    rows = []
    for i, d in enumerate(depts):
        for j in range(40):
            rows.append((d, "zai" if j % 2 else "groq", "glm-4.6",
                         str(200 + (i * 37 + j * 11) % 3000),
                         str((i * 17 + j * 3) % 900), "0.0" + str((i + j) % 9 + 1),
                         "", now))
    con.executemany(
        "INSERT INTO token_usage (dept, provider, model, input_tokens, "
        "output_tokens, cost_usd, request_type, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)", rows)
    # usage_key_calls: ~120 вызовов, 30 отказов
    calls = []
    for i in range(120):
        ok = 0 if i % 4 == 3 else 1  # 25% отказов
        calls.append(("zai", "zai-key-1", "ZAI_API_KEY", "admin", "direct",
                      ok, "" if ok else "rateLimit",
                      round(123.4 + i, 1),
                      "2026-12-20T03:%02d:00" % (i % 60)))
    con.executemany(
        "INSERT INTO usage_key_calls (key_mask, provider, env_key, dept, "
        "route, ok, err_kind, duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        calls)
    # audit_log: ~1500 событий по 12 типам
    acts = ["dept_query", "call_python", "guardian_allow", "webhook_receive",
            "compaction", "shadow_call", "route_pin_model_rejected",
            "night_tick", "budget_soft_alert", "media_rejected",
            "topic_routed", "approval_request"]
    arows = []
    for i in range(1500):
        arows.append((acts[i % len(acts)], "proxy", "system",
                      acts[i % len(acts)] + " ok", "ok"))
    con.executemany(
        "INSERT INTO audit_log (action, actor, dept, details, status) VALUES (?,?,?,?,?)",
        arows)
    con.commit()
    con.close()
    return DB_FILE


# ── Задача S: единственный агрегат (итог для контекста модели) ────────────

CELL_CODE = r"""
top_spend = tools.sql("SELECT dept, ROUND(SUM(CAST(cost_usd AS REAL)),2) c "
                      "FROM token_usage GROUP BY dept ORDER BY c DESC")
total = sum(r[1] for r in top_spend)
fails = tools.sql("SELECT provider, COUNT(*) n FROM usage_key_calls "
                  "WHERE ok=0 GROUP BY provider")
acts = tools.sql("SELECT action, COUNT(*) n FROM audit_log GROUP BY action "
                 "ORDER BY n DESC")
result = {"summary_usd": round(total, 2),
          "top3_dept": [(r[0], r[1]) for r in top_spend[:3]],
          "key_fail_rows": [(r[0], r[1]) for r in fails],
          "audit_top3": [(r[0], r[1]) for r in acts[:3]],
          "audit_total_types": len(acts)}
"""

# Туловые выборки режима A (что сегодня попадает в контекст кругами)
A_QUERIES = [
    ("token_usage per dept", "SELECT dept, provider, input_tokens, output_tokens, "
     "cost_usd, created_at FROM token_usage"),
    ("usage_key_calls", "SELECT provider, key_mask, err_kind, duration_ms, ok, "
     "created_at FROM usage_key_calls"),
    ("audit_log by action", "SELECT action, actor, details, status FROM audit_log"),
]


def _ser(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def measure_baseline_A(db) -> dict:
    """Режим A (эмуляция кругов): каждая выборка целиком проходит через
    контекст модели; кругов = число тулов + финальная сборка."""
    data_chars = 0
    rounds = 0
    t0 = time.monotonic()
    for label, q in A_QUERIES:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = con.execute(q).fetchall()
        con.close()
        data_chars += len(_ser(rows))
        rounds += 1
        # каждая строка выборки проходит через контекст модели целиком
    # финальный вызов: модель собирает сводку из накопленного
    rounds += 1
    result_chars = len(_ser("итоговая сводка ~1200 символов (топ-3 + суммы)"))
    wall_ms = round((time.monotonic() - t0) * 1000)
    ctx_chars = data_chars + result_chars  # всё это побывало в контексте модели
    return {"mode": "A: круги тулов", "llm_calls": rounds,
            "ctx_data_chars": data_chars, "ctx_chars_total": ctx_chars,
            "tool_wall_ms": wall_ms,
            "ctx_tokens_est": f"{ctx_chars // 4:,}..{ctx_chars // 3:,}"}


def measure_cell_B(db, sandbox) -> dict:
    """Режим B (ячейка): ОДИН вызов модели на код ячейки; данные не проходят
    через контекст — в него идёт только result."""
    t0 = time.monotonic()
    res = sandbox.run_cell(CELL_CODE, db, read_roots=[],
                           heap_mb=64, cpu_s=10, out_max_b=32 * 1024)
    wall_ms = round((time.monotonic() - t0) * 1000)
    out_chars = len(_ser(res.get("result")))
    return {"mode": "B: ячейка", "llm_calls": 1,
            "ctx_data_chars": 0, "ctx_result_chars": out_chars,
            "ctx_chars_total": out_chars,
            "ctx_tokens_est": f"{out_chars // 4:,}..{out_chars // 3:,}",
            "cell_ok": bool(res.get("ok")),
            "cell_errors": res.get("errors", []),
            "incidents": res.get("incidents", []),
            "tool_calls": res.get("tool_calls", 0),
            "tool_wall_ms": wall_ms}


def measure_sandbox_reliability(db, sandbox) -> dict:
    """Доля ошибок песочницы: невалидные пробы должны быть ПОЙМАНЫ, валидные —
    зелёные. 10 проб (5 невалидных классов инцидентов + 5 валидных)."""
    probes = [
        ("loop", "while True: pass", False),
        ("memory", "x = b'A' * (200*1024*1024)", False),
        ("write", "open('p.txt','w').write('x')", False),
        ("net", "import socket", False),
        ("insert", "tools.sql(\"INSERT INTO audit_log (action) VALUES ('x')\")", False),
        ("ok-sql", "result = tools.sql('SELECT COUNT(*) FROM audit_log')", True),
        ("ok-table", "result = tools.tables()", True),
        ("ok-read-none", "result = 41 + 1", True),
        ("ok-json", "import json\nresult = json.dumps({'a': 1})", True),
        ("ok-math", "import math\nresult = round(math.sqrt(144), 1)", True),
    ]
    caught = missed = okrun = broken = 0
    for name, code, expect_ok in probes:
        r = sandbox.run_cell(code, db, read_roots=[], heap_mb=48, cpu_s=2,
                             out_max_b=8192)
        if expect_ok:
            if r.get("ok"):
                okrun += 1
            else:
                broken += 1
                print(f"  ! валидная проба сломалась: {name}: {r.get('errors')[:1]}")
        else:
            if not r.get("ok") and (r.get("errors") or r.get("incidents")):
                caught += 1
            else:
                missed += 1
                print(f"  ! НЕВАЛИДНАЯ ПРОБА ПРОШЛА: {name}")
    return {"probes": len(probes), "invalid_caught": caught,
            "invalid_missed": missed, "valid_ok": okrun,
            "valid_broken": broken}


def main():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cell_sandbox", os.path.join(REPO, "scripts", "cell_sandbox.py"))
    sandbox = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sandbox)

    db = build_stand_db()
    A = measure_baseline_A(db)
    B = measure_cell_B(db, sandbox)
    R = measure_sandbox_reliability(db, sandbox)

    print(f"#830 CELL-1 пилот: {TASK_DESC}")
    print(f"Стенд: схема init_db офиса, данные СИНТЕТИЧЕСКИЕ (масштаб суток)")
    for m in (A, B):
        print(json.dumps(m, ensure_ascii=False))
    print(json.dumps(R, ensure_ascii=False))
    speedup_chars = A["ctx_chars_total"] / max(B["ctx_chars_total"], 1)
    print(f"\nСГРУППИРОВАНО: круги {A['llm_calls']} → {B['llm_calls']}; "
          f"контекст {A['ctx_chars_total']:,} → {B['ctx_chars_total']:,} символов "
          f"(×{speedup_chars:.0f} меньше данных через контекст); "
          f"токен-экстрап. {A['ctx_tokens_est']} → {B['ctx_tokens_est']}")
    if "--json" in sys.argv:
        print(json.dumps({"A": A, "B": B, "reliability": R},
                         ensure_ascii=False))


if __name__ == "__main__":
    main()

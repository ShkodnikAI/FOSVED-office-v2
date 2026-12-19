#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #823 OPS-HARDEN-1 п.2+4: сквозные latency-метрики + dead-letter.

Проблема: у офиса не было единого health-вью операционной задержки —
duration_ms LLM-вызовов писался в ленту usage_key_calls (#602), но P50/P95
нигде не считались; события ingress-очереди (#820) содержат полные таймстампы
(created_at → finished_at), но время обработки не агрегировалось; сообщения
из dead-letter не считались «неотвеченными» ни в одном отчёте.

Источники (только чтение, shadow-модель — отчёт не ломает прод):
- usage_key_calls: duration_ms успешных LLM-вызовов за окно — срезы по
  департаменту и провайдеру (DoD «срез по департаменту и провайдеру»);
- ingress_queue (файловая очередь, DATABASE_PATH/ingress_queue): длина по
  состояниям, возраст старейшего незавершённого события, P50/P95 времени
  обработки DONE-событий за окно (created_at → finished_at), dead-letter
  за окно (dead_letter.jsonl) — п.4 наряда: «метрики считают сообщения
  из dead-letter как неотвеченные».

Границы наряда: новых таблиц SQLite НЕ заводим (≈140 и так под нагрузкой —
урок INGRESS-1); автофикс Admin не расширяем — только сигналы.

Доступ: GET /api/latency-metrics (routes_admin, bearer-гвард общего
before_request) + ночная лента в сводку 07:15 (форма #550, OutboxPut
в NightSlot через call_python → night_block(); реестр CALL_PYTHON_ALLOWED
в routes_tail).
"""
import json
import math
import os
import time

from proxy.core import _query, _log_error, log


def percentile(values, p):
    """Персентиль nearest-rank по отсортированному списку. Пусто → None.

    p в процентах (50, 95). Nearest-rank — детерминированный stdlib-метод
    без интерполяции: p95 = значение элемента с индексом ceil(p/100*n)-1.
    """
    try:
        vals = sorted(int(v) for v in values if v is not None)
        if not vals:
            return None
        idx = max(0, math.ceil(p / 100.0 * len(vals)) - 1)
        return vals[idx]
    except Exception as e:  # noqa: BLE001 — метрики не бросают наружу
        log.debug(f"[latency_metrics] percentile failed: {e}")
        return None


# ── LLM-latency: usage_key_calls (#602) ─────────────────────────────────────

def llm_latency(days=1):
    """P50/P95 LLM-вызовов за окно, срезы по департаменту и провайдеру.

    Только ok=1 и duration_ms NOT NULL — латентность отказа не определена
    (не выдумываем). Возвращает {window_days, total, p50_ms, p95_ms,
    by_dept: [...], by_provider: [...]}, каждый срез {name, n, p50_ms, p95_ms}.
    """
    try:
        rows = _query(
            "SELECT dept, provider, duration_ms FROM usage_key_calls "
            "WHERE ok = 1 AND duration_ms IS NOT NULL "
            "AND created_at >= datetime('now', ?)",
            (f"-{int(days)} days",), fetch=True)
        by_dept = {}
        by_prov = {}
        all_ms = []
        for r in rows:
            ms = r["duration_ms"]
            all_ms.append(ms)
            if r["dept"]:
                by_dept.setdefault(r["dept"], []).append(ms)
            if r["provider"]:
                by_prov.setdefault(r["provider"], []).append(ms)
        def _slice(bucket):
            out = []
            for name, ms_list in sorted(bucket.items(),
                                        key=lambda kv: -len(kv[1])):
                out.append({"name": name, "n": len(ms_list),
                            "p50_ms": percentile(ms_list, 50),
                            "p95_ms": percentile(ms_list, 95)})
            return out
        return {"window_days": int(days), "total": len(all_ms),
                "p50_ms": percentile(all_ms, 50),
                "p95_ms": percentile(all_ms, 95),
                "by_dept": _slice(by_dept), "by_provider": _slice(by_prov)}
    except Exception as e:  # noqa: BLE001 — отчёт не роняет учёт
        _log_error(f"latency_metrics llm failed: {e}", dept="admin", kind="db_read")
        return {"window_days": int(days), "total": 0, "p50_ms": None,
                "p95_ms": None, "by_dept": [], "by_provider": []}


# ── Ingress-очередь (#820): состояния, обработка, dead-letter ───────────────

def _queue_dir():
    base = os.environ.get("DATABASE_PATH", "./data")
    return os.path.join(base, "ingress_queue")


def ingress_stats(days=1):
    """Статистика файловой очереди ingress (только чтение каталога).

    Возвращает {queued: {PENDING: n, PROCESSING: n, RETRY: n},
    oldest_pending_age_sec, done_window: {n, p50_ms, p95_ms},
    dead_letter_window: n, dead_letter_total: n}.
    Ошибка чтения каталога — честный {queued: {}, …None…} (очередь могла
    не существовать на свежем стенде — это не сбой).
    """
    out = {"queued": {}, "oldest_pending_age_sec": None,
           "done_window": {"n": 0, "p50_ms": None, "p95_ms": None},
           "dead_letter_window": 0, "dead_letter_total": 0}
    try:
        d = _queue_dir()
        cutoff = time.time() - int(days) * 86400
        if os.path.isdir(d):
            done_ms = []
            for fn in os.listdir(d):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(d, fn), encoding="utf-8") as f:
                        ev = json.load(f)
                except (OSError, ValueError):
                    continue
                state = str(ev.get("state", ""))
                if state in ("PENDING", "PROCESSING", "RETRY"):
                    out["queued"][state] = out["queued"].get(state, 0) + 1
                    ca = ev.get("created_at") or 0
                    if state == "PENDING" and ca:
                        age = time.time() - float(ca)
                        if (out["oldest_pending_age_sec"] is None
                                or age > out["oldest_pending_age_sec"]):
                            out["oldest_pending_age_sec"] = int(age)
                elif state == "DONE":
                    fin = ev.get("finished_at") or 0
                    ca = ev.get("created_at") or 0
                    if fin and ca and fin >= cutoff and fin >= ca:
                        done_ms.append(int((fin - ca) * 1000))
            out["done_window"] = {"n": len(done_ms),
                                  "p50_ms": percentile(done_ms, 50),
                                  "p95_ms": percentile(done_ms, 95)}
            # dead_letter.jsonl — журнал (#820), строки с ts
            dl_path = os.path.join(d, "dead_letter.jsonl")
            if os.path.exists(dl_path):
                with open(dl_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        out["dead_letter_total"] += 1
                        if (rec.get("ts") or 0) >= cutoff:
                            out["dead_letter_window"] += 1
        return out
    except Exception as e:  # noqa: BLE001
        _log_error(f"latency_metrics ingress failed: {e}", dept="admin", kind="queue_read")
        return out


# ── Ночная лента (форма #550) ────────────────────────────────────────────────

def _fmt_ms(v):
    return "?" if v is None else str(v)


def night_block():
    """Блок latency для ночной сводки 07:15 (форма #550 — текстовый OutboxPut).

    П.4 наряда: dead-letter за сутки попадает в блок как «неотвеченные» —
    сообщение ушло в dead-letter значит до департамента не дошло.
    Пустое окно — честное «вызовов нет», лента без мусора.
    """
    try:
        llm = llm_latency(1)
        ing = ingress_stats(1)
        if llm["total"] == 0 and not ing["queued"] and ing["dead_letter_window"] == 0:
            return "⏱ Latency (сутки): вызовов нет, очередь пуста"
        lines = ["⏱ Latency (сутки): LLM-вызовов " + str(llm["total"])
                 + ", P50 " + _fmt_ms(llm["p50_ms"]) + " мс / P95 "
                 + _fmt_ms(llm["p95_ms"]) + " мс"]
        for row in llm["by_dept"][:5]:
            lines.append("· деп " + str(row["name"]) + ": n=" + str(row["n"])
                         + ", P50 " + _fmt_ms(row["p50_ms"]) + " / P95 "
                         + _fmt_ms(row["p95_ms"]) + " мс")
        for row in llm["by_provider"][:5]:
            lines.append("· провайдер " + str(row["name"]) + ": n=" + str(row["n"])
                         + ", P50 " + _fmt_ms(row["p50_ms"]) + " / P95 "
                         + _fmt_ms(row["p95_ms"]) + " мс")
        dw = ing["done_window"]
        if dw["n"]:
            lines.append("· ingress-обработка: n=" + str(dw["n"])
                         + ", P50 " + _fmt_ms(dw["p50_ms"]) + " / P95 "
                         + _fmt_ms(dw["p95_ms"]) + " мс")
        queued_total = sum(ing["queued"].values())
        if queued_total:
            parts = "; ".join(k + "=" + str(v) for k, v in sorted(ing["queued"].items()))
            lines.append("· очередь: " + str(queued_total) + " (" + parts + ")")
            if ing["oldest_pending_age_sec"] is not None:
                lines.append("  старейший PENDING ждёт "
                             + str(ing["oldest_pending_age_sec"]) + " с")
        # п.4: dead-letter = неотвеченные сообщения владельца
        if ing["dead_letter_window"]:
            lines.append("· ⚠️ НЕОТВЕЧЕННЫЕ (dead-letter за сутки): "
                         + str(ing["dead_letter_window"]) + " — всего в журнале "
                         + str(ing["dead_letter_total"]))
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — ночная лента не ломает сводку
        _log_error(f"latency_metrics night_block failed: {e}", dept="system", kind="report_loss")
        return "⏱ Latency: отчёт недоступен (" + str(e)[:80] + ")"

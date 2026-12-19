#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #823 OPS-HARDEN-1 п.3: doctor-скрипт ночного цикла Admin.

Единый health-вью для автопилота: коды выхода 0/1/2 (0 = ок, 1 = warn,
2 = crit) — ночной цикл Admin / crontab может ветвиться по ним, не разбирая
текст (связка с NIGHT-EVALS-1 #779: его сигналы здоровья остаются в mlog-
контуре, doctor — транспортно-независимый питоновский вью поверх тех же
источников; автофикс Admin не расширяется — только сигналы, граница наряда).

Чеки (только чтение, doctor ничего не чинит и не пишет в прод-объекты):
1. SQLite: fosved.db существует, quick_check (новых таблиц не заводим — урок INGRESS-1).
2. Диск: свободный % на разделе каталога данных (warn <15%, crit <5%).
3. Ingress-очередь (#820): длина PENDING/PROCESSING/RETRY, возраст старейшего
   PENDING, dead-letter за сутки (неотвеченные — п.4 наряда).
4. LLM-ключи (лента #602): fail_rate последнего часа (n≥5 — иначе не утверждаем,
   дисциплина usage_by_key.diff_window).

Запуск: python3 scripts/doctor.py [--json]
Env: DATABASE_PATH (каталог с fosved.db и ingress_queue/), пороги
DOCTOR_DISK_WARN_PCT / DOCTOR_QUEUE_WARN / DOCTOR_QUEUE_CRIT.
"""
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

OK, WARN, CRIT = 0, 1, 2


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _queue_dir():
    base = os.environ.get("DATABASE_PATH", "./data")
    return os.path.join(base, "ingress_queue")


def _db_file():
    base = os.environ.get("DATABASE_PATH", "./data")
    return os.path.join(base, "fosved.db")


# ── Чеки: каждый возвращает (level, [строк]) — level OK/WARN/CRIT ───────────

def check_sqlite():
    lines = []
    level = OK
    db = _db_file()
    if not os.path.exists(db):
        return CRIT, [f"✗ sqlite: {db} не найден — офис без БД"]
    size_mb = os.path.getsize(db) / (1024 * 1024)
    lines.append(f"· sqlite: {db} ({size_mb:.1f} МБ)")
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("PRAGMA quick_check").fetchone()
            res = (row[0] if row else "unknown")
            if res == "ok":
                lines.append("· sqlite: quick_check ok")
            else:
                lines.append(f"✗ sqlite: quick_check → {res}")
                level = CRIT
        finally:
            con.close()
    except sqlite3.Error as e:
        lines.append(f"✗ sqlite: не открылся read-only ({e})")
        level = CRIT
    return level, lines


def check_disk():
    lines = []
    level = OK
    base = os.environ.get("DATABASE_PATH", "./data")
    target = base if os.path.isdir(base) else "."
    try:
        usage = shutil.disk_usage(target)
    except OSError as e:
        return WARN, [f"? диск: не измерить ({e})"]
    free_pct = 100.0 * usage.free / usage.total
    warn_pct = _env_int("DOCTOR_DISK_WARN_PCT", 15)
    lines.append(f"· диск ({target}): свободно {free_pct:.1f}% "
                 f"({usage.free // (1024 * 1024)} МБ)")
    if free_pct < 5:
        lines.append("✗ диск: меньше 5% свободно — записи вот-вот начнут падать")
        level = CRIT
    elif free_pct < warn_pct:
        lines.append(f"⚠ диск: свободно <{warn_pct}% — очередь и БД растут")
        level = WARN
    return level, lines


def check_queue():
    lines = []
    level = OK
    d = _queue_dir()
    if not os.path.isdir(d):
        lines.append("· очередь: каталога нет — ingress-поллер ещё не писал (ok на свежем стенде)")
        return level, lines
    queued = {}
    oldest_pending = None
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
            queued[state] = queued.get(state, 0) + 1
            if state == "PENDING":
                ca = ev.get("created_at") or 0
                if ca and (oldest_pending is None or ca < oldest_pending):
                    oldest_pending = ca
    total = sum(queued.values())
    parts = "; ".join(k + "=" + str(v) for k, v in sorted(queued.items())) or "пусто"
    lines.append(f"· очередь: {total} незавершённых ({parts})")
    warn_n = _env_int("DOCTOR_QUEUE_WARN", 10)
    crit_n = _env_int("DOCTOR_QUEUE_CRIT", 50)
    if total > crit_n:
        lines.append(f"✗ очередь: >{crit_n} незавершённых — поллер не справляется или LLM лежит")
        level = CRIT
    elif total > warn_n:
        lines.append(f"⚠ очередь: >{warn_n} незавершённых — проверить poller/провайдеров")
        level = max(level, WARN)
    if oldest_pending is not None:
        age = int(time.time() - oldest_pending)
        lines.append(f"· очередь: старейший PENDING ждёт {age} с")
        if age > 3600:
            lines.append("✗ очередь: PENDING старше часа — сообщения теряют доставку")
            level = CRIT
        elif age > 600:
            lines.append("⚠ очередь: PENDING старше 10 минут — замедление обработки")
            level = max(level, WARN)
    return level, lines


def check_dead_letter():
    lines = []
    level = OK
    dl_path = os.path.join(_queue_dir(), "dead_letter.jsonl")
    if not os.path.exists(dl_path):
        lines.append("· dead-letter: журнала нет — отказов доставки не было")
        return level, lines
    window = 0
    total = 0
    with open(dl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            total += 1
            if (rec.get("ts") or 0) >= time.time() - 86400:
                window += 1
    lines.append(f"· dead-letter: за сутки {window} (всего {total})")
    # п.4 наряда: dead-letter = неотвеченные сообщения
    if window > 10:
        lines.append("✗ dead-letter: >10 неотвеченных за сутки — деградация доставки")
        level = CRIT
    elif window > 0:
        lines.append("⚠ dead-letter: есть неотвеченные за сутки — разобрать журнал")
        level = max(level, WARN)
    return level, lines


def check_keys():
    lines = []
    level = OK
    db = _db_file()
    if not os.path.exists(db):
        return OK, ["· ключи: БД нет — чек пропущен"]
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(
                "SELECT COUNT(*) AS n, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) AS f "
                "FROM usage_key_calls WHERE created_at >= datetime('now', '-1 hour')"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return OK, ["· ключи: лента usage_key_calls недоступна — чек пропущен"]
    n = int(row[0] or 0)
    f = int(row[1] or 0)
    if n < 5:
        lines.append(f"· ключи: вызовов за час {n} (<5) — fail_rate не утверждаем (дисциплина #602)")
        return level, lines
    rate = f / n
    lines.append(f"· ключи: за час {n} вызовов, отказов {f} (fail_rate {rate:.2f})")
    if rate >= 0.8:
        lines.append("✗ ключи: fail_rate ≥0.8 — все ключи отказывают?")
        level = CRIT
    elif rate >= 0.5:
        lines.append("⚠ ключи: fail_rate ≥0.5 — деградация провайдеров/ключей")
        level = max(level, WARN)
    return level, lines


def check_journal():
    """#828 RUNJOURNAL-1 (п.6): журнал последнего прогона — диагностика
    начинается с него: overall прогона, упавшие задачи с причинами,
    возраст последнего события, calls_without_usage."""
    # #823: doctor — транспортно-независимый вью; #828: run_journal без
    # proxy.core-импортов, поднимается без Flask-приложения.
    from proxy.run_journal import latest_catalog, read_result, read_state, read_usage
    lines = []
    level = OK
    cat = latest_catalog()
    if cat is None:
        lines.append("· журнал: каталогов прогонов нет — ночной цикл ещё не писал (ok на свежем стенде)")
        return level, lines
    res = read_result(cat)
    runs = res.get("runs") or []
    lines.append(f"· журнал: последний прогон {cat}")
    if not runs:
        lines.append("⚠ журнал: result.json без прогонов — события писались, срез пуст")
        return WARN, lines
    last = runs[-1]
    overall = last.get("overall", "?")
    # Постмортем без логов: упавшие задачи с причинами — прямо из result.json
    failed = [t for t in last.get("tasks", []) if t.get("status") == "failed"]
    running = [t for t in last.get("tasks", []) if t.get("status") == "running"]
    for t in failed:
        lines.append(f"✗ журнал: задача {t.get('task')} failed "
                     f"(попыток {t.get('attempts', 0)}): {t.get('reason', '?')}")
    for t in running:
        lines.append(f"⚠ журнал: задача {t.get('task')} осталась running — прогон оборван?")
    if overall == "failed":
        lines.append("✗ журнал: overall=failed — все задачи ночи упали")
        level = CRIT
    elif overall in ("partial", "incomplete"):
        lines.append(f"⚠ журнал: overall={overall} — часть задач ночи не доведена")
        level = max(level, WARN)
    else:
        lines.append(f"· журнал: overall={overall} "
                     f"({len(last.get('tasks', []))} задач)")
    # Свежесть: ночь ожидается каждый день (тик 05:00 Минск); после 08:00
    # Минск вчерашней ночи уже быть должно — старше это «ночи не пишутся».
    minsk = datetime.now(timezone.utc) + timedelta(hours=3)
    expected = minsk.strftime("%Y-%m-%d") if minsk.hour >= 8 else \
        (minsk - timedelta(days=1)).strftime("%Y-%m-%d")
    if cat < expected:
        lines.append(f"⚠ журнал: последний прогон {cat} старее ожидаемого {expected} — ночные прогоны не пишутся")
        level = max(level, WARN)
    st = read_state(cat)
    last_ts = st.get("last_event_ts") or 0
    if last_ts:
        age_h = (time.time() - last_ts) / 3600
        lines.append(f"· журнал: последнее событие {age_h:.1f} ч назад")
    usage = read_usage(cat)
    totals = usage.get("totals") or {}
    if totals.get("calls_without_usage"):
        lines.append(f"· журнал: calls_without_usage={totals['calls_without_usage']} "
                     f"— provider не отдал usage (токенам не приписано)")
    return level, lines


CHECKS = [
    ("journal", check_journal),
    ("sqlite", check_sqlite),
    ("disk", check_disk),
    ("queue", check_queue),
    ("dead_letter", check_dead_letter),
    ("keys", check_keys),
]


def main():
    as_json = "--json" in sys.argv
    results = {}
    worst = OK
    for name, fn in CHECKS:
        try:
            level, lines = fn()
        except Exception as e:  # noqa: BLE001 — doctor не падает, а понижается
            level, lines = WARN, [f"? {name}: чек не прошёл сам ({e})"]
        results[name] = {"level": level, "lines": lines}
        worst = max(worst, level)
    if as_json:
        print(json.dumps({"level": worst, "levels": {0: "ok", 1: "warn", 2: "crit"},
                          "checks": results}, ensure_ascii=False, indent=2))
    else:
        verdict = {OK: "OK", WARN: "WARN", CRIT: "CRIT"}[worst]
        print(f"doctor: {verdict}")
        for name, fn in CHECKS:
            for ln in results[name]["lines"]:
                print(ln)
    sys.exit(worst)


if __name__ == "__main__":
    main()

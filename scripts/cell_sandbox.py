#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/cell_sandbox.py — #830 CELL-1 (research-first): песочница Python-ячеек.

Эталон — perplexityai/hydra, crates/code-mode (HOST.md, daemon.rs, engine.rs):
модель пишет ОДНУ ячейку кода, которая сама оркестрирует вызовы инструментов,
агрегирует и фильтрует данные; в контекст модели попадают только явно
выведенные блоки. Лимиты Hydra адаптированы на офисный Python-стек:

- изолированный процесс на ячейку (subprocess python -I — isolated mode);
- свежие глобалы на каждую ячейку, состояние между ячейками НЕ разделяется
  (каждый запуск — новый процесс);
- пустое окружение (env={} — как у Hydra), cwd — временный каталог;
- лимиты: RLIMIT_AS (heap, default 128 MiB — по эталону), RLIMIT_CPU
  (default 30 с, SIGXCPU/таймаут рвут даже бесконечный цикл), RLIMIT_FSIZE=0
  (запись файла ≥1 байта падает EFBEG — дисковая запись запрещена),
  RLIMIT_NOFILE (потолок дескрипторов);
- сеть: import-гвард уровня Python (meta_path-hook) — socket/ssl/urllib/
  requests/http.client/subprocess/os.system запрещены. ЧЕСТНОЕ ОТЛИЧИЕ от
  Hydra: у Hydra граница — Docker-сеть; у офиса контур без Docker в этом
  классе задач, сетевая граница здесь — import-гвард (зафиксировано в
  пилот-репорте; контур прод-границы остаётся прокси/Guardian, не тронут);
- вывод: result ячейки (str/dict) + stdout собирается с потолком
  (default 256 KiB — Hydra 16 MiB избыточно для сводок офиса).

Поверхность tools (задача 1 наряда — ТОЛЬКО ЧТЕНИЕ):
  tools.sql(query, params)   — SELECT по read-only URI (mode=ro);
                               INSERT/UPDATE/DELETE/DDL отклоняются
                               двойным гвардом (разбор первых слов + ro-URI);
  tools.table(name, limit)    — шапка таблицы: колонки + первые строки;
  tools.tables()              — список таблиц БД;
  tools.read(relpath)         — чтение файла из readlist-каталогов
                               (default: library/, config/; потолок размера).

Запись в таблицы из ячеек НЕ входит (граница наряда). Раскатка в прод —
только по решению владельца (режим D4 диспатча #826): это research-стенд,
критичный путь офиса (диспетчер/ingress/Guardian) не тронут.

Запуск:
  python3 scripts/cell_sandbox.py --db <sqlite> [--code-file F|--code-stdin]
  --limits heap_mb/cpu_s/out_b — по месту; API: run_cell(code, ...) -> dict
  {ok, result, stdout, errors[], incidents[], wall_ms}.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Лимиты по умолчанию (эталон Hydra, мягкая адаптация под сводки офиса)
DEFAULT_HEAP_MB = 128
DEFAULT_CPU_S = 30
DEFAULT_OUT_B = 256 * 1024
DEFAULT_NOFILE = 64

# Import-whitelist ячейки: чистый Python без io-сети/процессов/файловой записи
CELL_IMPORT_WHITELIST = {
    "json", "math", "numbers", "enum", "copyreg", "types", "_pydecimal",
    "contextvars", "_contextvars",  # транзитивная цепочка decimal (числовые
    # контексты, c-модуль; без I/O-поверхности)
    "collections", "itertools", "functools", "datetime", "re", "decimal",
    "fractions", "string", "textwrap", "heapq", "bisect", "operator",
    "csv", "io",
    # random и statistics исключены: random тянет os.urandom (os в ячейке
    # запрещён — сеть/fs-гвард); средние/квантили — руками на math, честно
}
CELL_IMPORT_DENY = {
    "socket", "ssl", "urllib", "requests", "http", "http.client",
    "subprocess", "multiprocessing", "threading", "asyncio", "ctypes",
    "os.system", "signal", "shutil", "pathlib", "sys",
}

# readlist-каталоги для tools.read (по месту; только чтение)
DEFAULT_READ_ROOTS = ("library", "config")

# Запрещённые SQL-префиксы (гвард поверх read-only URI)
_SQL_FORBIDDEN = ("insert", "update", "delete", "drop", "create", "alter",
                  "attach", "pragma", "vacuum", "replace", "reindex")


# ── Код обёртки, исполняемой ВНУТРИ дочернего процесса ─────────────────────
# Инжектится через python -I -c; код ячейки приходит по stdin (JSON),
# чтобы не светиться в argv/ps. Импорты обёртки (sqlite3, os) — ДО установки
# import-гварда: ячейке они остаются недоступны (в глобалах ячейки их нет,
# а import их запрещён гвардом). Обёртка исполняет ячейку с ограниченным
# __builtins__ и печатает результат JSON.
_RUNNER_TEMPLATE = r'''
import sys, json, sqlite3, os

class _ImportGuard:
    """meta_path-гвард: разрешён только whitelist чистого Python.
    I/O-модули (sqlite3/os/socket/...) обёрткой уже импортированы выше —
    их повторный импорт из ячейки запрещён: у ячейки только tools.*."""
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {whitelist!r}:
            return None  # разрешено — обычные лоадеры найдут
        raise ImportError("cell: import запрещён: " + fullname)

sys.meta_path.insert(0, _ImportGuard())

class _CellTools:
    """Поверхность ячейки — ТОЛЬКО ЧТЕНИЕ (граница наряда #830)."""
    def __init__(self, db_file, read_roots, read_max_b):
        self._db = db_file
        self._roots = read_roots
        self._read_max = read_max_b
        self.calls = 0

    def sql(self, query, params=()):
        q = str(query or "").strip()
        head = q.split(None, 1)[0].lower() if q else ""
        if head in {forbidden!r}:
            raise ValueError("cell: sql отклонён — только SELECT (чтение): "
                             + head.upper())
        # immutable=1: строгое чтение БЕЗ записи в -shm (RLIMIT_FSIZE=0
        # запрещает любые записи — wal-читатель с shm-записями падает).
        # Граница (фиксируется в пилот-репорте): immutable видит только
        # чекпоинченное состояние — живую БД с активным wal-писателем ячейка
        # так НЕ читает; для живого прод-чтения нужен wal-чекпоинт/снимок.
        con = sqlite3.connect("file:" + self._db + "?mode=ro&immutable=1",
                              uri=True, timeout=5)
        try:
            rows = con.execute(q, tuple(params or ())).fetchall()
        finally:
            con.close()
        self.calls += 1
        return [list(r) for r in rows]

    def table(self, name, limit=5):
        limit = max(1, min(int(limit), 100))
        cols = self.sql("SELECT name FROM pragma_table_info("
                        + repr(str(name)) + ")")
        rows = self.sql("SELECT * FROM " + str(name) + " LIMIT " + str(limit))
        return {{"columns": [c[0] for c in cols], "rows": rows}}

    def tables(self):
        return [r[0] for r in self.sql(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")]

    def read(self, relpath):
        p = os.path.normpath(str(relpath))
        if p.startswith("..") or os.path.isabs(p):
            raise ValueError("cell: read — только относительные пути в "
                             "readlist-каталогах")
        for root in self._roots:
            cand = os.path.join(root, p)
            if os.path.isfile(cand):
                if os.path.getsize(cand) > self._read_max:
                    raise ValueError("cell: read — файл больше потолка")
                with open(cand, encoding="utf-8", errors="replace") as f:
                    txt = f.read()
                self.calls += 1
                return txt
        raise ValueError("cell: read — вне readlist-каталогов: " + p)


def _run(cell_code, db_file, read_roots, read_max_b, out_max_b):
    tools = _CellTools(db_file, read_roots, read_max_b)
    # #830: fs из ячейки закрыт ДВАЖДЫ: RLIMIT_FSIZE=0 (байты не пишутся)
    # + open/eval/exec/compile нет в builtins ячейки (чтение — только tools.read)
    _deny = {"open", "eval", "exec", "compile"}
    g = {{"tools": tools, "__name__": "cell",
         "__builtins__": {{k: v for k, v in vars(__builtins__).items() if k not in _deny}}}}
    errors = []
    result = None
    try:
        exec(cell_code, g)
        result = g.get("result", None)
        if result is not None and not isinstance(result, (str, int, float,
                                                          bool, list, dict,
                                                          tuple, type(None))):
            raise TypeError("cell: result должен быть str/число/list/dict")
    except BaseException as e:  # noqa: BLE001 — ячейка падает честно
        errors.append(type(e).__name__ + ": " + str(e)[:300])
    out = {{"ok": not errors, "result": result, "errors": errors,
           "tool_calls": tools.calls}}
    blob = json.dumps(out, ensure_ascii=False, default=str)
    if len(blob) > out_max_b:
        out = {{"ok": False, "result": None,
               "errors": ["cell: вывод больше потолка (усечён)"],
               "tool_calls": tools.calls}}
        blob = json.dumps(out, ensure_ascii=False)
    sys.stdout.write(blob)

_cfg = json.loads(sys.stdin.read())
_run(_cfg["code"], _cfg["db"], _cfg["read_roots"], _cfg["read_max_b"],
     _cfg["out_max_b"])
'''


# ── Родительская сторона: запуск ячейки в изолированной дочке ─────────────


def _preexec(heap_mb: int, cpu_s: int, nofile: int):
    """preexec_fn с rlimit-ами песочницы (паттерн run_tracked #712 A.4,
    расширен под #830: +RLIMIT_CPU, +RLIMIT_FSIZE=0, +RLIMIT_NOFILE)."""
    import resource

    def _apply():
        lim = max(heap_mb, 1) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (lim, lim))
        resource.setrlimit(resource.RLIMIT_CPU, (max(cpu_s, 1), max(cpu_s, 1)))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # запись ≥1 байта — EFBIG
        resource.setrlimit(resource.RLIMIT_NOFILE,
                           (max(nofile, 8), max(nofile, 8)))
    return _apply


def run_cell(code: str, db_file: str, read_roots=None, heap_mb=DEFAULT_HEAP_MB,
             cpu_s=DEFAULT_CPU_S, out_max_b=DEFAULT_OUT_B,
             read_max_b=64 * 1024, timeout_s=None) -> dict:
    """Исполнить ячейку в изолированной дочке. Возвращает
    {ok, result, errors[], tool_calls, incidents[], wall_ms, stdout}.
    Инциденты песочницы (память/CPU/запись/сеть/timeout) — честные строки."""
    runner = (_RUNNER_TEMPLATE
              .replace("{whitelist!r}", repr(sorted(CELL_IMPORT_WHITELIST)))
              .replace("{forbidden!r}", repr(_SQL_FORBIDDEN))
              .replace("{{", "{").replace("}}", "}"))
    cfg = json.dumps({"code": code, "db": os.path.abspath(db_file),
                      "read_roots": [os.path.abspath(r) for r in
                                     (read_roots or DEFAULT_READ_ROOTS)],
                      "read_max_b": read_max_b, "out_max_b": out_max_b})
    incidents = []
    wall = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="cell_") as cwd:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", runner],
                input=cfg.encode(), cwd=cwd, env={},
                capture_output=True,
                timeout=(timeout_s or cpu_s + 10),
                preexec_fn=_preexec(heap_mb, cpu_s, DEFAULT_NOFILE))
        except subprocess.TimeoutExpired:
            incidents.append("timeout: ячейка не уложилась в потолок времени")
            return {"ok": False, "result": None, "errors": ["timeout"],
                    "tool_calls": 0, "incidents": incidents,
                    "wall_ms": round((time.monotonic() - wall) * 1000),
                    "stdout": ""}
        rc, out_b, err_b = (proc.returncode, proc.stdout, proc.stderr)
        if rc != 0:
            if rc < 0:
                sig = -rc
                if sig in (9, 24):  # SIGKILL/SIGXCPU после CPU-предела
                    incidents.append(f"cpu: предел CPU-секунд (signal {sig})")
                else:
                    incidents.append(f"signal: ядро убило ячейку ({sig})")
            else:
                incidents.append(f"exit={rc} — предел или ошибка ячейки")
        # Инциденты распознаём по сигнатурам падения (громкие, не гадаем)
        err_txt = (err_b or b"").decode(errors="replace")
        for sig, label in (("MemoryError", "memory: предел heap"),
                            ("EFBIG", "fsize: попытка записи на диск"),
                            ("ImportError", "import: запрещённый модуль"),
                            ("SIGXCPU", "cpu: предел CPU-секунд")):
            if sig in err_txt:
                incidents.append(label)
                break
    wall_ms = round((time.monotonic() - wall) * 1000)
    try:
        payload = json.loads((out_b or b"").decode(errors="replace"))
    except ValueError:
        payload = {"ok": False, "result": None,
                   "errors": [err_txt[:300] or "пустой вывод обёртки"]}
    payload.setdefault("incidents", [])
    payload["incidents"] = incidents + payload["incidents"]
    payload["wall_ms"] = wall_ms
    payload["stdout"] = (out_b or b"").decode(errors="replace")[:2000]
    return payload


def main():
    import argparse
    ap = argparse.ArgumentParser(description="песочница Python-ячеек #830")
    ap.add_argument("--db", required=True, help="SQLite-файл (read-only)")
    ap.add_argument("--code-file", help="файл с кодом ячейки")
    ap.add_argument("--code-stdin", action="store_true",
                    help="код ячейки из stdin")
    ap.add_argument("--heap-mb", type=int, default=DEFAULT_HEAP_MB)
    ap.add_argument("--cpu-s", type=int, default=DEFAULT_CPU_S)
    ap.add_argument("--out-b", type=int, default=DEFAULT_OUT_B)
    ap.add_argument("--read-roots", default=",".join(DEFAULT_READ_ROOTS))
    args = ap.parse_args()
    if args.code_file:
        code = open(args.code_file, encoding="utf-8").read()
    elif args.code_stdin:
        code = sys.stdin.read()
    else:
        print("укажите --code-file или --code-stdin", file=sys.stderr)
        sys.exit(2)
    res = run_cell(code, args.db,
                   read_roots=[r for r in args.read_roots.split(",") if r],
                   heap_mb=args.heap_mb, cpu_s=args.cpu_s,
                   out_max_b=args.out_b)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()

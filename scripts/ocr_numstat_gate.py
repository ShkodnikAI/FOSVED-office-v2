#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#787 B.2: гейт полноты numstat-vs-preview — полоса OCR-ревью (non-blocking).

Дефект инструмента (T1, пилот 26.11): провайдер диффа open-code-review молча
потерял файл — его нет ни в reviewable_files, ни в excluded_files (git numstat
файл видит). Компенсация наряда: перед ревью сверить список файлов из
`git show --numstat <sha>` (или `git diff --numstat` для диапазона) с
`ocr delegate preview --format json` (`total_files` + пути). Расхождение →
разница ревьюится вручную и помечается в отчёте волны.

Режимы:
  python3 scripts/ocr_numstat_gate.py --sha <commit>                 # один коммит
  python3 scripts/ocr_numstat_gate.py --base main --head HEAD         # диапазон
  python3 scripts/ocr_numstat_gate.py --sha <sha> --preview-file p.json
                                                                     # preview снят ранее
Без --preview-file вызывается `ocr delegate preview --format json` (OCI-режим
делегирования наряда: ключей не требует, ревью делает агент волны). Гейт —
non-blocking: вывод и rc=2 фиксируются в отчёте волны, мерж не блокируют.

Выход:
  rc=0  OK — множества совпадают (numstat ⊆ preview ∪ excluded)
  rc=2  MISMATCH — файлы, потерянные preview (кейс T1) / лишние в preview
  rc=1  ошибка использования/окружения (ocr недоступен и нет --preview-file)
"""
import argparse
import json
import subprocess
import sys

PREVIEW_CMD = ("ocr", "delegate", "preview", "--format", "json")


def numstat_files(git_args):
    """Файлы по git numstat. Возвращает (sorted список путей, число строк)."""
    out = subprocess.run(["git", "numstat"] + git_args, capture_output=True,
                         text=True, check=True).stdout
    files = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        path = parts[2].strip()
        # rename-строка: "old => new" — берём видимый (новый) путь целиком
        if "=>" in path:
            arrow = path.split("=>")[-1].strip().strip("{}")
            path = arrow
        if path:
            files.add(path)
    return sorted(files), len(files)


def preview_files(preview_json):
    """Файлы из JSON ocr delegate preview: total_files + все пути
    (reviewable_files ∪ excluded_files — T1: файл, отсутствующий в ОБОИХ
    списках при живом numstat, и есть молчаливая потеря)."""
    d = json.loads(preview_json) if isinstance(preview_json, str) else preview_json
    files = set()
    for key in ("reviewable_files", "excluded_files"):
        v = d.get(key) or []
        for f in v:
            if isinstance(f, str):
                files.add(f)
            elif isinstance(f, dict):
                p = f.get("path") or f.get("file") or f.get("name")
                if p:
                    files.add(p)
    total = d.get("total_files")
    return sorted(files), total, d


def run_preview():
    """`ocr delegate preview --format json` (stdout → JSON)."""
    r = subprocess.run(list(PREVIEW_CMD), capture_output=True, text=True)
    if r.returncode != 0:
        return None, r.stderr.strip()[:200]
    try:
        return json.loads(r.stdout), None
    except ValueError as e:
        return None, f"preview output is not JSON: {e}"


def compare(numstat, preview, total):
    numset, prevset = set(numstat), set(preview)
    lost = sorted(numset - prevset)     # кейс T1: numstat видит, preview — нет
    extra = sorted(prevset - numset)   # preview видит то, чего нет в диффе
    total_ok = (total is None) or (int(total) == len(prevset))
    return lost, extra, total_ok


def main():
    ap = argparse.ArgumentParser(description="numstat-vs-preview gate (#787 B.2)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sha", help="commit SHA: git numstat (внутри: show)")
    g.add_argument("--range", dest="range_", help="диапазон A..B (git numstat A..B)")
    ap.add_argument("--preview-file", help="JSON ответа `ocr delegate preview` "
                                           "(снят ранее; без него зовём CLI)")
    args = ap.parse_args()

    if args.sha:
        git_args = [args.sha]
        label = f"numstat {args.sha[:12]}"
    else:
        git_args = [args.range_]
        label = f"numstat {args.range_}"

    try:
        nfiles, ncount = numstat_files(git_args)
    except subprocess.CalledProcessError as e:
        print(f"GATE ERROR: git numstat failed: {e.stderr[:120] if hasattr(e, 'stderr') else e}")
        return 1

    if args.preview_file:
        with open(args.preview_file, encoding="utf-8") as fh:
            pv = json.load(fh)
    else:
        pv, err = run_preview()
        if pv is None:
            print(f"GATE ERROR: `ocr delegate preview` недоступен ({err}); "
                  f"сними JSON вручную (--preview-file) или поставь CLI "
                  f"(npm i @alibaba-group/open-code-review)")
            return 1

    pfiles, total, _ = preview_files(pv)
    lost, extra, total_ok = compare(nfiles, pfiles, total)

    print(f"OCR NUMSTAT GATE ({label})")
    print(f"  numstat файлов: {ncount}; preview total_files: "
          f"{total if total is not None else '?'}; путей в preview: {len(pfiles)}")
    if lost:
        print(f"  ПОТЕРЯНЫ preview (T1 — ревью вручную): {', '.join(lost)}")
    if extra:
        print(f"  только в preview (нет в диффе): {', '.join(extra)}")
    if not total_ok:
        print(f"  total_files ({total}) != путей в списках ({len(pfiles)})")
    if lost or extra or not total_ok:
        print("  VERDICT: MISMATCH (rc=2) — расхождение задокументировать в отчёте волны")
        return 2
    print("  VERDICT: OK — множества совпадают")
    return 0


if __name__ == "__main__":
    sys.exit(main())

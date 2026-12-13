#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#787 B.2: гейт полноты numstat-vs-preview — полоса OCR-ревью (non-blocking).

Дефект инструмента (T1, пилот 26.11): провайдер диффа open-code-review молча
потерял файл — его нет ни в reviewable_files, ни в excluded_files (git numstat
файл видит). Компенсация наряда: перед ревью сверить список файлов из
`git show --numstat <sha>` (или `git diff --numstat` для диапазона) с
`ocr delegate preview --format json` (`total_files` + пути). Расхождение →
разница ревьюится вручную и помечается в отчёте волны.

Живая семантика (прогон на ветке наряда, ocr 1.14.12): union(reviewable_files
∪ excluded_files) = total_files — оба списка вместе обязаны покрывать весь
дифф; файл в numstat, отсутствующий в ОБОИХ списках, и есть молчаливая потеря
T1. Элементы списков — объекты {"path": …, "status": …, "insertions": …}.

Режимы:
  python3 scripts/ocr_numstat_gate.py --sha <commit>              # один коммит
  python3 scripts/ocr_numstat_gate.py --range main..HEAD             # диапазон
  … --preview-file preview.json   # preview снят ранее (ocr недоступен)
Без --preview-file вызывается `ocr delegate preview --format json` с теми же
refs (режим делегирования наряда — LLM-ключей не требует). Гейт non-blocking:
вывод и rc=2 фиксируются в отчёте волны, мерж не блокируют.

Выход:
  rc=0  OK — numstat ⊆ preview-списков, total_files сходится
  rc=2  MISMATCH — потерянные preview (кейс T1) / лишние пути / total расходится
  rc=1  ошибка использования/окружения (ocr недоступен и нет --preview-file)
"""
import argparse
import json
import shutil
import subprocess
import sys

PREVIEW_BIN = "ocr"
PREVIEW_BASE = [PREVIEW_BIN, "delegate", "preview", "--format", "json"]


def numstat_files(git_args, single_commit):
    """Файлы по git numstat: show --numstat <sha> | diff --numstat <range>."""
    cmd = (["git", "show", "--numstat"] + git_args if single_commit
           else ["git", "diff", "--numstat"] + git_args)
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    files = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        path = parts[2].strip()
        # rename-строка "old => new" (с {} при общем префиксе): видимый путь — new
        if "=>" in path:
            path = path.split("=>")[-1].strip().strip("{}")
        if path:
            files.add(path)
    return sorted(files), len(files)


def preview_files(preview_json):
    """Пути из JSON ocr delegate preview: union(reviewable_files ∪ excluded_files)
    + total_files. T1: файл numstat, отсутствующий в объединении, — потерян."""
    d = json.loads(preview_json) if isinstance(preview_json, str) else preview_json
    files = set()
    for key in ("reviewable_files", "excluded_files"):
        for f in (d.get(key) or []):
            if isinstance(f, str):
                files.add(f)
            elif isinstance(f, dict):
                p = f.get("path") or f.get("file") or f.get("name")
                if p:
                    files.add(p)
    return sorted(files), d.get("total_files")


def run_preview(preview_args):
    """`ocr delegate preview --format json` + refs (range/commit — как у numstat)."""
    if shutil.which(PREVIEW_BIN) is None:
        return None, "ocr CLI не в PATH (npm i @alibaba-group/open-code-review)"
    cmd = PREVIEW_BASE + preview_args
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return None, (r.stderr or r.stdout).strip()[:200]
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
    g.add_argument("--sha", help="commit SHA: git show --numstat <sha> vs preview --commit")
    g.add_argument("--range", dest="range_",
                   help="диапазон A..B: git diff --numstat vs preview --from A --to B")
    ap.add_argument("--preview-file", help="JSON ответа `ocr delegate preview`, "
                                           "снятый ранее (без него зовём CLI)")
    args = ap.parse_args()

    if args.sha:
        git_args, preview_args = [args.sha], ["--commit", args.sha]
        label = f"sha {args.sha[:12]}"
    else:
        git_args, preview_args = [args.range_], ["--from", args.range_.split("..")[0],
                                                 "--to", args.range_.split("..")[-1]]
        label = f"range {args.range_}"

    try:
        nfiles, ncount = numstat_files(git_args, single_commit=bool(args.sha))
    except subprocess.CalledProcessError as e:
        print(f"GATE ERROR: git numstat failed: {(e.stderr or '')[:120]}")
        return 1

    if args.preview_file:
        with open(args.preview_file, encoding="utf-8") as fh:
            pv = json.load(fh)
    else:
        pv, err = run_preview(preview_args)
        if pv is None:
            print(f"GATE ERROR: `ocr delegate preview` недоступен ({err}); "
                  f"сними JSON вручную (--preview-file) или поставь CLI")
            return 1

    pfiles, total = preview_files(pv)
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

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #824 PREFLIGHT-1: preflight-раннер ловит дрейф до push.

Гварды:
- A.1: scripts/preflight.sh синтаксически валиден (bash -n) и несёт все этапы
  офлайн-набора CI (pytest, mlog check, FO-007, version, sec3) + дрейф-чек;
- A.2: чек дрейфов зелёный на чистом main (--drift-only за секунды);
- A.3 (DoD наряда): намеренно внесённый дрейф ловится ДО push — живые пробы:
  а) сдвиг счётчика skills-manifest.json → DRIFT manifest;
  б) строка-призрак в таблице §2.4 инвентаря → DRIFT inventory;
  оба пробы восстанавливают файлы в finally (репо остаётся чистым);
- A.4: fix на чистом репо — no-op («синхронизировать нечего»), безмолвных
  автоправок нет; автосинк-список ограничен (инвентарь §2.1/§2.4).
"""
import os
import re
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PREFLIGHT = os.path.join(REPO, "scripts", "preflight.sh")
DRIFT = os.path.join(REPO, "scripts", "preflight_drift.py")
MANIFEST = os.path.join(REPO, "skills-manifest.json")
DOC = os.path.join(REPO, "docs", "office", "interproc_inventory.md")


def _run(script, *args):
    """preflight.sh — через bash; preflight_drift.py — через python3."""
    runner = "bash" if script.endswith(".sh") else sys.executable
    return subprocess.run([runner, script, *args], cwd=REPO,
                          capture_output=True, text=True, timeout=300)


def test_a1_preflight_script_valid_with_all_ci_stages():
    assert os.path.isfile(PREFLIGHT), "scripts/preflight.sh отсутствует"
    r = subprocess.run(["bash", "-n", PREFLIGHT], capture_output=True, text=True)
    assert r.returncode == 0, f"bash -n: {r.stderr[:200]}"
    text = open(PREFLIGHT, encoding="utf-8").read()
    for stage in ("preflight_drift.py", "mlog check app.mlog",
                  "check_silent_excepts.py", "test_sec3.py", "pytest tests/"):
        assert stage in text, f"preflight не гоняет этап CI/дрейфа: {stage}"
    assert "--fast" in text and "--drift-only" in text and "--fix" in text


def test_a2_drift_check_green_on_clean_repo():
    r = _run(DRIFT, "check")
    assert r.returncode == 0, (r.stdout + r.stderr)[:600]
    assert "PREFLIGHT DRIFT: OK" in r.stdout
    assert "OK inventory" in r.stdout and "OK manifest" in r.stdout and "OK adr" in r.stdout


def test_a3a_tampered_manifest_count_caught_before_push():
    bak = MANIFEST + ".bak_n824"
    shutil.copy(MANIFEST, bak)
    try:
        text = open(MANIFEST, encoding="utf-8").read()
        broken = re.sub(r'"skills_count":\s*\d+', '"skills_count": 1', text, count=1)
        assert broken != text, "в манифесте нет skills_count — проба не внесена"
        open(MANIFEST, "w", encoding="utf-8").write(broken)
        r = _run(DRIFT, "check")
        assert r.returncode == 1, "дрейф манифеста не пойман"
        assert "DRIFT manifest" in r.stdout
        assert "skills_count" in r.stdout
    finally:
        shutil.move(bak, MANIFEST)


def test_a3b_tampered_inventory_ghost_row_caught():
    bak = DOC + ".bak_n824"
    shutil.copy(DOC, bak)
    try:
        text = open(DOC, encoding="utf-8").read()
        m = re.search(r"(### 2\.4 .*?\n)", text, re.S)
        assert m, "нет §2.4 — проба не внесена"
        # строка-призрак сразу после шапки таблицы §2.4
        idx = text.index("### 2.4")
        tbl_head = text.index("|---|", idx)
        line_end = text.index("\n", tbl_head) + 1
        broken = text[:line_end] + "| `ZZZ_GHOST_PATTERN` | `app.mlog`:1 | | да |\n" + text[line_end:]
        assert broken != text
        open(DOC, "w", encoding="utf-8").write(broken)
        r = _run(DRIFT, "check")
        assert r.returncode == 1, "дрейф инвентаря не пойман"
        assert "DRIFT inventory" in r.stdout
        assert "ZZZ_GHOST_PATTERN" in r.stdout
    finally:
        shutil.move(bak, DOC)


def test_a4_fix_on_clean_repo_is_noop_without_silent_writes():
    before = open(DOC, "rb").read()
    r = _run(DRIFT, "fix")
    assert r.returncode == 0, (r.stdout + r.stderr)[:400]
    assert "синхронизировать нечего" in r.stdout or "нечего" in r.stdout
    assert open(DOC, "rb").read() == before, "fix на чистом репо тронул файл"


def test_a5_fix_actually_syncs_s24_on_drift():
    """#818 попутный регресс-гвард #824: fix-путь ДОЛЖЕН реально заменять
    §2.1/§2.4 живыми фрагментами. Баг _fragments: md_fragments(d) возвращает
    markdown, а не печатает — прежний код ловил stdout, всегда получал пустой
    буфер и молча пропускал синк («живой фрагмент не вырезан»); обнаружено
    при синке инвентаря наряда #818 (строки SendTelegramReplyThread/
    TopicsBootstrap не добавлялись)."""
    bak = DOC + ".bak_n818"
    shutil.copy(DOC, bak)
    try:
        text = open(DOC, encoding="utf-8").read()
        idx = text.index("### 2.4")
        tbl_head = text.index("|---|", idx)
        line_end = text.index("\n", tbl_head) + 1
        broken = text[:line_end] + "| `ZZZ_GHOST_PATTERN` | `app.mlog`:1 | | да |\n" + text[line_end:]
        assert broken != text, "проба-призрак не внесена"
        open(DOC, "w", encoding="utf-8").write(broken)
        r = _run(DRIFT, "fix")
        assert r.returncode == 0, (r.stdout + r.stderr)[:400]
        assert "автосинк применён" in r.stdout, ("fix не выполнил синк — "
                                                 "живой фрагмент пуст (см. _fragments)")
        fixed = open(DOC, encoding="utf-8").read()
        assert "ZZZ_GHOST_PATTERN" not in fixed, "призрак не вычищен fix-ом"
        assert re.search(r"### 2\.4 Паттерны-стоки \(\d+ уникальных имён\)", fixed), \
            "живой фрагмент §2.4 не на месте"
    finally:
        shutil.move(bak, DOC)

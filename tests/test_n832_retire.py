#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #832 CLEANUP-1: политика похорон кода + ретир-ценз + вычистка кладбищ.

Гварды (DoD наряда):
- политика: METHODOLOGY I.6 несёт секцию «Похороны» (DEPRECATED-маркер, окно
  в две волны, git — архив, ретир-ценз WARN, перевод в FAIL — владелец);
  AGENTS.md — правило одноразовых артефактов (живут в ветке PR);
- ретир-ценз: deadcall WARN при неожидаемых мёртвых вызовах, /cron/-ложняк
  исключается; registry WARN при превышении базлайна, OK при равных;
  WARN не меняет rc (не FAIL — до решения владельца); сбой детектора —
  WARN «не прошёл сам», не исключение;
- fast/drift-only режимы preflight не тянут registry (секундные остаются
  секундными), полный — тянет (--retire в scripts/preflight.sh);
- вычистка: одноразовые артефакты удалены из корня/scripts (git rm, −1935
  строк), живые остались (CI-батарея #519 test_*v3.mlog, test_n588_night,
  report_forge_ui_0/1 из recall_golden.json, пробы с живыми ссылками,
  n717_inventory_scan — сердце инвентаря);
- .gitignore: исключения похороненных nNNN-скриптов сняты.
"""
import importlib.util
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PREFLIGHT_SH = os.path.join(REPO, "scripts", "preflight.sh")
METHODOLOGY = os.path.join(REPO, "METHODOLOGY.md")
AGENTS = os.path.join(REPO, "AGENTS.md")
GITIGNORE = os.path.join(REPO, ".gitignore")


def _drift_mod():
    spec = importlib.util.spec_from_file_location(
        "preflight_drift", os.path.join(REPO, "scripts", "preflight_drift.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_deadcall(monkeypatch, lines):
    def _run(cmd, cwd=None, capture_output=True, text=True, timeout=None):
        class _R:
            stdout = "\n".join(lines)
            returncode = 0
        return _R()
    monkeypatch.setattr("subprocess.run", _run)


# ── Политика в METHODOLOGY.md / AGENTS.md ───────────────────────────────────


def test_methodology_burial_policy_present():
    text = open(METHODOLOGY, encoding="utf-8").read()
    assert "Правило похорон кода" in text, "нет секции «Похороны» в METHODOLOGY"
    for token in ("DEPRECATED", "две волны", "git — архив",
                  "Ретир-ценз", "FAIL — отдельное решение владельца",
                  "test_*v3.mlog"):
        assert token in text, f"METHODOLOGY: политика похорон без «{token}»"


def test_agents_oneoff_artifacts_rule_present():
    text = open(AGENTS, encoding="utf-8").read()
    assert "Одноразовый артефакт наряда живёт в ветке PR" in text
    assert "METHODOLOGY I.6" in text  # ссылка на политику
    assert "ретир-ценз" in text and "--retire" in text


# ── Ретир-ценз: WARN-семантика ──────────────────────────────────────────────


def test_retire_census_deadcall_warn_and_rc_clean(monkeypatch, capsys):
    mod = _drift_mod()
    _fake_deadcall(monkeypatch, [
        "Flask-роутов: 179; вызовов mlog→:4000: 74",
        "МЁРТВЫЕ ВЫЗОВЫ (роута во Flask нет):",
        "  /cron/  ←  dept/scheduler.mlog",        # ложняк — исключается
        "  /ghost9 ←  dept/ghost.mlog",            # новый мёртвый вызов
    ])
    warns = mod.check_retire_census(with_registry=False)
    out = capsys.readouterr().out
    assert any("ghost9" in w for w in warns), "неожидаемый мёртвый вызов не пойман"
    assert any("/cron/" not in w for w in warns)
    assert "WARN retire-census" in out
    assert "WARN-режим" in out  # перевод в FAIL — решение владельца


def test_retire_census_deadcall_clean(monkeypatch, capsys):
    mod = _drift_mod()
    _fake_deadcall(monkeypatch, [
        "Flask-роутов: 179; вызовов mlog→:4000: 74",
        "МЁРТВЫЕ ВЫЗОВЫ (роута во Flask нет):",
        "  /cron/  ←  dept/scheduler.mlog",
    ])
    warns = mod.check_retire_census(with_registry=False)
    out = capsys.readouterr().out
    assert warns == []
    assert "OK retire deadcall: 0 вне ложняка /cron/" in out
    assert "SKIP retire registry" in out  # без --retire тяжёлый не запускается


def test_retire_census_detector_failure_is_warn(monkeypatch, capsys):
    mod = _drift_mod()

    def _boom(*a, **kw):
        raise RuntimeError("detector exploded")

    monkeypatch.setattr("subprocess.run", _boom)
    warns = mod.check_retire_census(with_registry=False)
    assert any("не прошёл сам" in w for w in warns)  # честный WARN, не крэш


def test_retire_census_registry_baselines(monkeypatch, capsys):
    mod = _drift_mod()
    _fake_deadcall(monkeypatch, ["МЁРТВЫХ НЕТ"])
    import types
    fake = types.ModuleType("fake_registry")
    fake.collect = lambda: {"patterns": {
        "Pat1": {"status": "DEAD", "definitions": [{"class": "prod"}],
                 "duplicate": False},
        "Pat2": {"status": "DEAD", "definitions": [{"class": "test"}],
                 "duplicate": False},
    }}
    monkeypatch.setattr(mod, "_load_registry", lambda: fake)
    warns = mod.check_retire_census(with_registry=True)
    out = capsys.readouterr().out
    assert any("прод-замыкании: 1" in w for w in warns)   # Pat1 > базлайна 0
    # 2 ≤ ALL_DEAD_BASELINE — роста долга нет: OK, не WARN
    assert not any("все DEAD-паттерны" in w for w in warns)
    assert "OK retire all-dead: 2" in out
    assert "OK retire prod-dead: 0" not in out  # прод-dead превышен



def test_retire_census_registry_equal_baseline_ok(monkeypatch, capsys):
    mod = _drift_mod()
    _fake_deadcall(monkeypatch, ["МЁРТВЫХ НЕТ"])
    import types

    class _FR:
        @staticmethod
        def collect():
            pats = {}
            for i in range(mod.ALL_DEAD_BASELINE):
                pats[f"P{i}"] = {"status": "DEAD",
                                 "definitions": [{"class": "test"}],
                                 "duplicate": False}
            pats["A"] = {"status": "ALIVE", "definitions": [{"class": "prod"}],
                         "duplicate": False}
            return {"patterns": pats}

    fake = types.ModuleType("fake_registry")
    fake.collect = _FR.collect
    monkeypatch.setattr(mod, "_load_registry", lambda: fake)
    warns = mod.check_retire_census(with_registry=True)
    out = capsys.readouterr().out
    assert warns == []  # ровно базлайн — без WARN (ужесточение со временем)
    assert f"OK retire all-dead: {mod.ALL_DEAD_BASELINE}" in out
    assert "OK retire prod-dead: 0" in out


def test_baselines_are_pinned_numbers():
    mod = _drift_mod()
    assert mod.DEADCALL_BASELINE == 0
    assert mod.PROD_DEAD_BASELINE == 0
    assert mod.ALL_DEAD_BASELINE == 37  # зафиксирован нарядом #832 (2026-12-20)
    assert mod.DUPES_BASELINE == 8       # охранная грамота ADR-0014
    assert mod.DEADCALL_ALLOWED == {"/cron/"}  # известный ложняк


def test_preflight_full_mode_uses_retire_fast_skips():
    text = open(PREFLIGHT_SH, encoding="utf-8").read()
    assert '--retire' in text, "полный preflight не включает ретир-ценз"
    assert 'FAST' in text and 'DRIFT_ONLY' in text
    # fast/drift-only — без registry: условие различает режимы
    assert re.search(r'FAST.*-eq 0.*DRIFT_ONLY.*-eq 0', text, re.S)


# ── Вычистка кладбищ: одноразовые удалены, живые остались ───────────────────


BURIED_ROOT = [
    "test_ddl363.mlog", "test_kavalnya360.mlog", "test_finance357.mlog",
    "test_naryad364.mlog", "test_osplz362.mlog", "test_tavily354.mlog",
    "test_visual356.mlog", "test_visual361.mlog", "test_yana359.mlog",
    "probe366.mlog",
    "report_forge_ui_2.md", "report_forge_ui_3.md", "report_forge_ui_4.md",
    "report_forge_ui_5.md", "report_forge_ui_6.md", "report_forge_ui_7.md",
    "report_forge_ui_8.md", "report_forge_ui_9.md", "report_forge_ui_10.md",
    "report_forge_ui_11.md", "report_forge_ui_12.md", "report_forge_ui_13.md",
]
BURIED_SCRIPTS = [
    "scripts/n712_ua_mutations.py", "scripts/n727_revert_mutations.py",
    "scripts/n734_mutations.py", "scripts/n736_tz_fix.py",
    "scripts/n737_mutations.py", "scripts/n738_mutations.py",
    "scripts/n739_mutations.py", "scripts/n741_mutations.py",
    "scripts/n744_refactor.py", "scripts/n755_mutations.py",
    "scripts/probe423.mlog", "scripts/probe424.mlog",
    "scripts/probe499qa.mlog", "scripts/probe_4b2_callpython.mlog",
]
ALIVE_KEEP = [
    "test_forge1v3.mlog", "test_n588_night.mlog",  # CI-батарея #519
    "test_memory_fo056.mlog", "test_n384_delegation.mlog",  # живые pytest-фикстуры
    "test_narad1v3.mlog",  # живые (test_fo046 + rc_stand_check.sh)
    "report_forge_ui_0.md",  # recall_golden.json
    "scripts/probe021qp.sh",  # test_query_secret_compat + render-dashboard.md
    "scripts/probe318qp.mlog",  # test_fo376 + smoke_349.sh
    "scripts/probe499card.mlog",  # 3 живых теста
    "scripts/n717_inventory_scan.py",  # инвентарь: preflight_drift + тесты
    "scripts/n744_fixture.py", "scripts/n781_fixture.py",  # живые фикстуры
]


def test_buried_files_gone():
    for rel in BURIED_ROOT + BURIED_SCRIPTS:
        assert not os.path.exists(os.path.join(REPO, rel)), \
            f"кладбище не вычищено: {rel}"


def test_alive_harnesses_kept():
    for rel in ALIVE_KEEP:
        assert os.path.exists(os.path.join(REPO, rel)), \
            f"живой артефакт потерян: {rel}"


def test_gitignore_exemptions_for_buried_removed():
    text = open(GITIGNORE, encoding="utf-8").read()
    for gone in ("!scripts/n755_mutations.py", "!scripts/n712_ua_mutations.py"):
        assert gone not in text, f"исключение .gitignore за похороненным: {gone}"
    assert "!scripts/n717_inventory_scan.py" in text  # живой — остаётся


def test_finance_doc_mentions_burial_honestly():
    text = open(os.path.join(REPO, "docs", "departments", "finance.md"),
                encoding="utf-8").read()
    assert "похоронен нарядом #832" in text
    assert "git-история хранит" in text

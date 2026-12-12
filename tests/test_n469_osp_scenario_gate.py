#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #469 (P1): методология ОСП — вероятности сценариев одной величины.

Два уровня проверки:
1. РЕАЛЬНОЕ ИСПОЛНЕНИЕ: test-блоки dept/osp.mlog (гейт, парсер, фильтр числа)
   прогоняются интерпретатором bin/mlog — subprocess в этом файле.
   Мутационные проверки (команды/вывод в отчёте PR, каждая валит минимум
   один test-блок):
   (1) снять проверку суммы 98–102% → инцидент-тест OSP-GOLD-01 валится;
   (2) снять попарную проверку пересечений → одноимённый тест валится;
   (3) снять фильтр формата вероятности → тест «нечисловая вероятность» валится.
2. СТАТИЧЕСКИЕ ГВАРДЫ (конвенция репо): гейт вызывается в OSPDeepAnalyze/
   OSPFullAnalyze после генерации; один повтор с текстом ошибки; повторный
   провал — пометка «не принят к верификации» и OSPDraftAnalysis не
   вызывается; методология library/osp.md содержит правила.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OSP_MLOG_PATH = os.path.join(REPO_ROOT, "dept", "osp.mlog")
OSP_MLOG = open(OSP_MLOG_PATH, encoding="utf-8").read()
OSP_MD = open(os.path.join(REPO_ROOT, "library", "osp.md"), encoding="utf-8").read()


def _pattern_body(source: str, name: str) -> str:
    start = source.index(f"pattern {name}")
    nxt = source.find("\npattern ", start + len(f"pattern {name}"))
    if nxt == -1:
        nxt = source.find("\ntest ", start + 10)
    return source[start:nxt]


# ── 1. Реальное исполнение test-блоков mlog ─────────────────────────────

def test_mlog_test_blocks_pass():
    mlog = os.path.join(REPO_ROOT, "bin", "mlog")
    assert os.path.exists(mlog), "интерпретатор bin/mlog обязан быть в репо"
    os.chmod(mlog, 0o755)
    proc = subprocess.run(
        [mlog, "test", OSP_MLOG_PATH, "--allow-unchecked"],  # переход 0.40.1 (№953): opt-out гейтов Category-A, снятие — #784 п.2
        capture_output=True, text=True, timeout=300, cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, f"test-блоки osp.mlog упали:\n{proc.stdout}\n{proc.stderr}"
    # итоговая строка «N/N tests passed» пишет в stderr
    combined = proc.stdout + proc.stderr
    assert "tests passed" in combined, combined
    assert "0/0" not in combined, "test-блоки гейта должны реально исполняться"
    assert "❌" not in combined, combined


# ── 2. Гейт встроен в генерацию (Deep и Full) ───────────────────────────

@pytest.mark.parametrize("pattern_name,depth", [("OSPDeepAnalyze", "3"), ("OSPFullAnalyze", "4")])
def test_gate_wired_into_generation(pattern_name, depth):
    body = _pattern_body(OSP_MLOG, pattern_name)
    # первый прогон гейта после генерации
    # 0.41.0 (B1/№806, волна 4): биндинг гейта помыт у источника
    assert 'let gate1 = redact(OSPScenarioGateCheck(reply), "all")' in body
    # один повтор с текстом ошибки гейта
    assert body.index('let gate1 = redact(OSPScenarioGateCheck(reply), "all")') < body.index("ОТВЕРГНУТ ГЕЙТОМ КАЧЕСТВА")
    assert "call_llm(prompt_fix, query)" in body
    # финальный прогон и пометка при повторном провале
    assert 'let gate = redact(OSPScenarioGateCheck(reply), "all")' in body
    assert "ПРОГНОЗ НЕ ПРИНЯТ К ВЕРИФИКАЦИИ" in body
    assert "вероятности не согласованы" in body
    # повтор только один: prompt_fix строится единожды
    assert body.count("ОТВЕРГНУТ ГЕЙТОМ КАЧЕСТВА") == 1


@pytest.mark.parametrize("pattern_name", ["OSPDeepAnalyze", "OSPFullAnalyze"])
def test_draft_skipped_when_not_accepted(pattern_name):
    body = _pattern_body(OSP_MLOG, pattern_name)
    # #469 A.3: запись прогноза (Brier) — только при согласованном распределении.
    # #624: строка обновлена фикс-ом затенения — aid присваивается реально
    # (раньше let внутри if терял присваивание, aid всегда был -1 в AuditLog)
    assert 'if not_accepted == "" then { aid = OSPDraftAnalysis(' in body
    assert "scenario_gate=" in body, "гейт обязан попадать в audit-лог"
    idx_draft = body.index("OSPDraftAnalysis")
    idx_notacc = body.index("ПРОГНОЗ НЕ ПРИНЯТ К ВЕРИФИКАЦИИ")
    assert idx_notacc < idx_draft


def test_gate_is_pure_and_self_contained():
    body = _pattern_body(OSP_MLOG, "OSPScenarioGateCheck")
    # гейт не читает env/db/сеть — только разбор текста
    for forbidden in ("env(", "db_", "http_", "call_llm", "query("):
        assert forbidden not in body
    # числовой разбор через форматный фильтр (to_float на мусоре отдаёт 0.0 молча)
    assert "OSPStrIsNumber(" in body


def test_prompt_requires_consent_scenarios():
    # промпты Deep/Full требуют формат P= и сумму 100%
    for marker in ("P=<число>%", "сумма середин = 100%"):
        assert marker in _pattern_body(OSP_MLOG, "OSPDeepAnalyze")
        assert marker in _pattern_body(OSP_MLOG, "OSPFullAnalyze")


# ── 3. Методология library/osp.md ────────────────────────────────────────

def test_methodology_documented():
    for marker in (
        "Сценарии одной величины",
        "100% ±2",
        "≤15 п.п.",
        "метка К числу",
        "null-гипотеза",
        "OSPScenarioGateCheck",
        "ПРОГНОЗ НЕ ПРИНЯТ К ВЕРИФИКАЦИИ",
    ):
        assert marker in OSP_MD, f"методология обязана фиксировать: {marker}"


def test_sherman_kent_scale_untouched():
    # гвард #423/#469/#627: g1–g12 удалены (§7.3, наряд #627); сценарный гейт —
    # ОТДЕЛЬНЫЙ механизм (не «13-й гейт»), живёт в OSPScenarioGateCheck
    assert "pattern OSPCheckQualityGates" not in OSP_MLOG, "g1–g12 удалены нарядом #627 (§7.3)"
    body = _pattern_body(OSP_MLOG, "OSPScenarioGateCheck")
    assert "def " not in body and "sum" in body.lower() or "сумма" in body, "сценарный гейт на месте"
    assert "pattern OSPCardGates" in OSP_MLOG, "карточные гейты публикации на месте"

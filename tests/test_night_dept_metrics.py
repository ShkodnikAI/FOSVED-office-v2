#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NIGHT-DEPT-1 (#869): гварды живых источников ночной фазы 3.

Прод-факт (handoff #856 п.4, ночь 25.12; повтор в свежем ночном отчёте,
реестр диспетчера 30.12): «Tasks by dept: []» в metrics-фазе. Единственный
источник фазы — legacy dialog_history с фильтром role='user'
(dept/admin.mlog, AdminMetricsAnalysis); v2-зеркало (dialog_message,
живое при любой ветке департамента) и реальная LLM-нагрузка отделов
(token_usage) фазой не видны; честная пустота неотличима от сбоя БД.

Гварды (идиома test_n705 — структурные проверки кода, мутации краснеют):
- A.1: три источника в теле AdminMetricsAnalysis — legacy + v2 + token_usage,
  каждый под try, каждый с подписью источника в промпте;
- A.2: честная различимая пустота — «нет задач за окно 24ч…» при всех
  пустых источниках; «недоступны (БД)» остаётся меткой сбоя; пустой
  список распознаётся отдельной веткой ct_eq с "[]";
- граница: промпт фазы 3 по-прежнему содержит «Tasks by dept» (контроль
  handoff #856 п.4 и реестра диспатчера).
"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMIN = (REPO_ROOT / "dept" / "admin.mlog").read_text(encoding="utf-8")


def _code_lines(seg: str) -> list:
    """Некомментарные строки (упоминания в комментариях не считаются)."""
    return [l for l in seg.splitlines() if not l.strip().startswith("//")]


def _segment(src: str, pattern_decl: str) -> str:
    """Тело одного паттерна: от 'pattern NAME' до следующего 'pattern '."""
    start = src.index(pattern_decl)
    rest = src[start + len(pattern_decl):]
    nxt = rest.find("\npattern ")
    return rest[:nxt] if nxt != -1 else rest


def _metrics_body() -> str:
    return "\n".join(_code_lines(_segment(ADMIN, "pattern AdminMetricsAnalysis()")))


def _check_three_sources(body: str) -> list:
    """A.1: legacy + v2 + token_usage — все три запроса в теле, под try."""
    v = []
    legacy_q = "SELECT dept, COUNT(*) as cnt FROM dialog_history WHERE created_at > datetime('now', '-24 hours') AND role = 'user' GROUP BY dept ORDER BY cnt DESC"
    v2_q = "SELECT dept, COUNT(*) as cnt FROM dialog_message WHERE created_at > datetime('now', '-24 hours') AND role = 'user' GROUP BY dept ORDER BY cnt DESC"
    calls_q = "SELECT dept, COUNT(*) as cnt FROM token_usage WHERE created_at > datetime('now', '-24 hours') GROUP BY dept ORDER BY cnt DESC LIMIT 8"
    for name, q in (("legacy", legacy_q), ("v2", v2_q), ("token_usage", calls_q)):
        lines = [l for l in body.splitlines() if q in l]
        if not lines:
            v.append(f"A.1: запрос источника {name} потерян из AdminMetricsAnalysis")
        elif not any("try query(" in l for l in lines):
            v.append(f"A.1: запрос источника {name} не под try (идиома #705 A.4)")
    return v


def _check_labels(body: str) -> list:
    """A.1: подписи источников в строке Tasks by dept — из текста ночного
    отчёта читается, какой источник дал данные."""
    v = []
    for label in ("Tasks by dept [dialog legacy]: ", "\\n[dialog v2]: ",
                  "\\n[dept LLM calls 24h]: "):
        if label not in body:
            v.append(f"A.1: подпись источника потеряна: {label!r}")
    return v


def _check_honest_empty(body: str) -> list:
    """A.2: честная пустота различима от сбоя — пустой список «[]»
    распознаётся отдельной веткой, сводная строка не «[]»."""
    v = []
    if "нет задач за окно 24ч" not in body:
        v.append("A.2: нет честной строки пустого окна в AdminMetricsAnalysis")
    empty_branches = [l for l in body.splitlines() if 'ct_eq(' in l and '"[]"' in l]
    if len(empty_branches) < 3:
        v.append(f"A.2: пустой список распознаётся не для всех источников "
                 f"(найдено {len(empty_branches)} из 3)")
    down = [l for l in body.splitlines() if '"недоступны (БД)"' in l]
    if len(down) < 3:
        v.append(f"A.2: метка сбоя источника потеряна (найдено {len(down)} из 3)")
    if '"нет задач за окно 24ч' in "".join(down):
        v.append("A.2: честная пустота не должна выглядеть как метка сбоя")
    return v


def _check_prompt_control(body: str) -> list:
    """Граница handoff: «Tasks by dept» остаётся в промпте фазы 3 —
    контроль реестра диспатчера grep-ом по ночному отчёту."""
    v = []
    if "Tasks by dept" not in body:
        v.append("граница: «Tasks by dept» потерян из фазы 3 (контроль handoff #856 п.4)")
    if "Analyze office metrics for the last 24 hours" not in body:
        v.append("граница: шапка промпта фазы 3 изменена")
    if "4. Any departments needing attention?" not in body:
        v.append("граница: 4 вопроса LLM фазы 3 изменены")
    return v


def _check_no_inner_let(body: str) -> list:
    """Идиома #705 A.4 в границах фазы: внутри then-блоков — присваивание,
    не let-затенение (мёртвые фолбэки)."""
    v = []
    for l in body.splitlines():
        if re.search(r"then\s*\{\s*let\s+\w+\s*=", l):
            v.append(f"A.4 (#705): let-присваивание внутри then-блока: {l.strip()[:70]}")
    return v


ALL_CHECKS = (_check_three_sources, _check_labels, _check_honest_empty,
              _check_prompt_control, _check_no_inner_let)


def _violations(src: str) -> list:
    body = "\n".join(_code_lines(_segment(src, "pattern AdminMetricsAnalysis()")))
    out = []
    for chk in ALL_CHECKS:
        out.extend(chk(body))
    return out


def test_night_dept_all_guards_green():
    v = _violations(ADMIN)
    assert not v, "нарушения гвардов NIGHT-DEPT-1:\n" + "\n".join(v)


# ── мутационный самотест: каждая мутация обязана краснеть ──

def test_mutation_v2_source_removed():
    """Источник 2 подменён дублем legacy — v2-зеркало больше не читается."""
    v2_line = "  let tr_tasks_v2 = try query(\"SELECT dept, COUNT(*) as cnt FROM dialog_message WHERE created_at > datetime('now', '-24 hours') AND role = 'user' GROUP BY dept ORDER BY cnt DESC\", [])"
    assert v2_line in ADMIN, "v2-строка не найдена — гвард мёртв"
    m = ADMIN.replace(v2_line,
                      "  let tr_tasks_v2 = try query(\"SELECT dept, COUNT(*) as cnt FROM dialog_history WHERE created_at > datetime('now', '-24 hours') AND role = 'user' GROUP BY dept ORDER BY cnt DESC\", [])",
                      1)
    assert m != ADMIN, "мутация не применилась"
    assert any("dialog_message" not in x and "v2" in x for x in _violations(m)) or \
        any("A.1" in x for x in _violations(m)), "мутация v2 не поймана"


def test_mutation_token_usage_source_removed():
    """Источник 3 подменён legacy-запросом — LLM-нагрузка не видна."""
    calls_line = "  let tr_calls = try query(\"SELECT dept, COUNT(*) as cnt FROM token_usage WHERE created_at > datetime('now', '-24 hours') GROUP BY dept ORDER BY cnt DESC LIMIT 8\", [])"
    assert calls_line in ADMIN, "token_usage-строка не найдена"
    m = ADMIN.replace(calls_line,
                      "  let tr_calls = try query(\"SELECT dept, COUNT(*) as cnt FROM dialog_history WHERE created_at > datetime('now', '-24 hours') AND role = 'user' GROUP BY dept ORDER BY cnt DESC\", [])",
                      1)
    assert m != ADMIN
    assert any("token_usage" in x for x in _violations(m)), "мутация token_usage не поймана"


def test_mutation_source_not_under_try():
    """Снятие try с одного источника — идиома #705 A.4 нарушена."""
    m = ADMIN.replace("let tr_tasks_v2 = try query(",
                      "let tr_tasks_v2 = query(", 1)
    assert m != ADMIN
    assert any("не под try" in x for x in _violations(m)), "мутация try не поймана"


def test_mutation_honest_empty_collapsed():
    """Честная пустота свернута в голое «[]» — состояния неразличимы."""
    honest = "  let mut tasks_s = \"нет задач за окно 24ч — реплик владельца нет ни в legacy, ни в v2-зеркале, LLM-вызовов отделов нет (офис молчал)\""
    assert honest in ADMIN, "строка честной пустоты не найдена"
    m = ADMIN.replace(honest, "  let mut tasks_s = \"[]\"", 1)
    assert m != ADMIN
    assert any("A.2" in x for x in _violations(m)), "мутация честной пустоты не поймана"


def test_mutation_labels_removed():
    """Подписи источников убраны — источник данных нечитаем из отчёта."""
    m = ADMIN.replace("Tasks by dept [dialog legacy]: ", "Tasks by dept: ", 1)
    assert m != ADMIN
    assert any("подпись" in x for x in _violations(m)), "мутация подписи не поймана"


def test_mutation_empty_branch_dropped():
    """Ветка распознавания пустого списка убрана — «[]» пойдёт в промпт."""
    branch = '  if ct_eq(tasks_v2, "[]") then { tasks_v2_s = "нет" }'
    assert branch in ADMIN, "ветка «[]» не найдена"
    m = ADMIN.replace(branch, "", 1)
    assert m != ADMIN
    assert any("A.2" in x for x in _violations(m)), "мутация ветки «[]» не поймана"


def test_mutation_dead_let_fallback_introduced():
    """Мёртвый let-фолбэк (класс #705 A.4) — гвард краснеет."""
    m = ADMIN.replace("if ct_eq(tasks_ok, \"()\") == false then { tasks_legacy = tasks_ok }",
                      "if ct_eq(tasks_ok, \"()\") == false then { let tasks_legacy = tasks_ok }", 1)
    assert m != ADMIN
    assert any("then-блока" in x for x in _violations(m)), "мутация let-фолбэка не поймана"


def test_phase3_call_still_wrapped_in_night_cycle():
    """Регресс #705 A.1: вызов фазы 3 в AdminNightCycle — под try."""
    seg = "\n".join(_code_lines(_segment(ADMIN, "pattern AdminNightCycle")))
    lines = [l for l in seg.splitlines() if "AdminMetricsAnalysis()" in l
             and "pattern " not in l]
    assert lines and any("try AdminMetricsAnalysis()" in l for l in lines), \
        "вызов фазы 3 не под try — регресс #705"

#!/usr/bin/env python3
"""VFACTS-1 (наряд #863) — факт-профиль ЛЗ, детерминированный скоринг,
правило сторон (#738 SRC-2), провенанс (#553), disruption-порог, гвард
устава ЛЗ.

Чек-лист наряда: валидатор (позитив + негативы: факт без source_url,
без approved_at, неизвестный scope, approved:true без даты) и CI-джоба
lz-facts; фикстуры скоринга match/contradiction/входящее без данных;
каждый пункт карточки с [источник](URL), «ссылки нет» -> «источник не
указан»; заявление стороны -> позиция стороны и в профиль не пишется
(путь записи отсутствует); гвард уставных формулировок library/lz.md.

Запуск: python -m pytest tests/test_n863_vfacts.py -v
"""
import hashlib
import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from proxy import lz_facts as lf  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "lz_facts_gate", REPO_ROOT / "scripts" / "lz_facts_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def _fact(**over):
    base = {"fact_id": "lz-f-0001",
            "text": "ООН насчитывает 193 государства-члена.",
            "source_url": "https://www.un.org/en/about-us/member-states",
            "approved_at": "2026-12-30", "scope": "politics",
            "status": "active", "approved": False}
    base.update(over)
    return base


# ── A.1: валидатор факт-профиля ───────────────────────────────────────────

def test_validator_positive_and_selftest_and_repo():
    """Позитив: корректный профиль чист; selftest гейта сходится;
    реальный профиль репозитория валиден (репо-позитив)."""
    assert gate.validate_facts({"version": 1, "facts": [_fact()]}) == []
    assert gate.selftest()
    assert gate.check_repo() == []


def test_negative_missing_source_url():
    """Факт без source_url — не существует (устав ЛЗ; наряд A.1)."""
    errs = gate.validate_facts({"version": 1, "facts": [_fact(source_url="")]})
    assert any("без source_url" in e for e in errs)
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(source_url="ftp://x")]})
    assert any("не http(s)-URL" in e for e in errs)


def test_negative_missing_approved_at():
    """Факт без approved_at — ошибка (дата фиксации записи обязательна)."""
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(approved_at=None)]})
    assert "lz-f-0001: без approved_at" in errs


def test_negative_unknown_scope():
    """Неизвестный scope — ошибка (сферы мониторинга ЛЗ)."""
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(scope="gossip")]})
    assert any("неизвестный scope" in e for e in errs)


def test_negative_approved_true_without_date():
    """approved:true без даты — ошибка (наряд A.1)."""
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(approved=True, approved_at=None)]})
    assert any("approved:true без approved_at" in e for e in errs)


def test_negative_duplicate_and_status_and_bool():
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(), _fact()]})
    assert errs == ["lz-f-0001: дубликат fact_id в профиле"]
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(status="draft")]})
    assert any("status вне" in e for e in errs)
    errs = gate.validate_facts(
        {"version": 1, "facts": [_fact(approved="yes")]})
    assert any("approved не bool" in e for e in errs)


def test_ci_job_and_gitignore_whitelist():
    """Джоба lz-facts в CI прогоняет selftest + реальный профиль;
    профиль и гейт в белом списке .gitignore."""
    wf = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8")
    assert "lz-facts:" in wf
    assert "scripts/lz_facts_gate.py --selftest" in wf
    assert "scripts/lz_facts_gate.py" in wf
    gi = (REPO_ROOT / ".gitignore").read_text("utf-8")
    assert "!data/lz_fact_profiles.json" in gi
    assert "!scripts/lz_facts_gate.py" in gi


# ── A.2: детерминированный скоринг (3 кейса наряда) ───────────────────────

def _card(text, url="https://example.com/src"):
    return lf.score_incoming({"text": text, "url": url}, lf.load_profile())


def _verdicts(card):
    return {it["fact_id"]: it["verdict"] for it in card["items"]}


def test_fixture_match():
    """Совпадение: входящее повторяет факт профиля (с URL)."""
    card = _card("Нобелевскую премию по экономике 2022 года получили "
                 "Бернанке, Даймонд и Дибвиг")
    assert _verdicts(card)["lz-f-0004"] == lf.VERDICT_MATCH
    assert card["divergence"] >= 1  # остальные факты — честный unmatched


def test_fixture_contradiction():
    """Противоречие: входящее утверждает другое значение того же
    показателя (194 государства-члена против 193 в профиле)."""
    card = _card("Генассамблея ООН объединяет 194 государства-члена")
    item = next(it for it in card["items"]
                if it["fact_id"] == "lz-f-0003")
    assert item["verdict"] == lf.VERDICT_CONTRA
    assert card["contradictions"] == 1
    assert item["conflicts"], "конфликт значения должен быть показан"
    assert item["conflicts"][0]["profile_value"] == "193"
    assert item["conflicts"][0]["incoming_value"] == "194"


def test_fixture_incoming_without_data():
    """Входящее без данных: скоринговых пунктов нет, честная пометка."""
    card = lf.score_incoming({"text": "   ", "url": "https://e.com/x"},
                             lf.load_profile())
    assert card["items"] == []
    assert "incoming_empty" in card["warnings"]
    assert "source_missing" not in card["warnings"]


def test_incoming_without_url_gets_no_items_and_honest_line():
    """Входящее без URL: пункт в карточку НЕ попадает; warning
    source_missing и строка «источник не указан» (устав ЛЗ)."""
    card = lf.score_incoming(
        {"text": "ООН насчитывает 193 государства-члена"},
        lf.load_profile())
    assert card["items"] == []
    assert "source_missing" in card["warnings"]
    rendered = lf.render_card(card)
    assert "источник не указан" in rendered
    assert "[источник](" not in rendered


def test_card_every_item_carries_source_url():
    """Каждый пункт карточки — с [источник](URL); contradiction несёт
    конфликт значений; unmatched — пометка, не вердикт."""
    card = _card("Генассамблея ООН объединяет 194 государства-члена")
    assert card["items"], "профиль не должен быть пуст"
    for it in card["items"]:
        assert it["fact_url"] and it["fact_url"].startswith("http")
    rendered = lf.render_card(card)
    body_items = [ln for ln in rendered.splitlines() if ln.startswith("- [")]
    assert len(body_items) == len(card["items"])
    for ln in body_items:
        assert "[источник](http" in ln
    assert "РАСХОЖДЕНИЕ" in rendered and "вне профиля" in rendered


def test_card_deterministic_same_input_same_bytes():
    """Детерминированность: тот же вход — та же карточка байт в байт."""
    inc = {"text": "Генассамблея ООН объединяет 194 государства-члена",
           "url": "https://example.com/un", "title": "ООН"}
    c1 = lf.score_incoming(inc, lf.load_profile(), now="2026-12-30T00:00:00Z")
    c2 = lf.score_incoming(inc, lf.load_profile(), now="2026-12-30T00:00:00Z")
    assert lf.render_card(c1) == lf.render_card(c2)


def test_active_facts_filter_and_profile_all_unapproved():
    """retired-факты не участвуют; чек-лист: все факты профиля
    approved:false до вердикта владельца."""
    facts = [_fact(), _fact(fact_id="lz-f-0002", status="retired")]
    assert [f["fact_id"] for f in lf.active_facts(facts)] == ["lz-f-0001"]
    real = lf.load_profile()
    assert real, "профиль репозитория не должен быть пуст"
    assert all(f.get("approved") is False for f in real)


# ── A.3: правило сторон, провенанс, disruption-порог ──────────────────────

def test_party_claim_marked_not_converted():
    """Заявление стороны (#738 SRC-2): помечается «позиция стороны» и в
    профиль НЕ пишется — путь записи у модуля отсутствует физически."""
    path = REPO_ROOT / "data" / "lz_fact_profiles.json"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    inc = {"text": "ООН насчитывает 193 государства-члена",
           "url": "https://example.com/claim",
           "party_statement": True}
    card = lf.score_incoming(inc, lf.load_profile())
    assert card["party_claim"] is True
    assert all(it["party_claim"] for it in card["items"])
    rendered = lf.render_card(card)
    assert "позиция стороны" in rendered
    assert "в факт-профиль" in rendered and "не включено" in rendered
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    writers = [n for n, v in vars(lf).items()
               if callable(v) and any(m in n.lower()
                                      for m in ("save", "write", "append"))]
    assert not writers, f"у модуля не должно быть пути записи: {writers}"


def test_party_claim_via_conflict_party_field():
    inc = {"text": "любой текст", "url": "https://e.com/x",
           "conflict_party": "RU"}
    assert lf.is_party_claim(inc) is True
    assert lf.is_party_claim({"text": "x", "url": "u"}) is False


def test_provenance_present_and_disclaimer():
    """Карточка сопровождается провенансом: движок/параметры/дата (#553);
    провенанс не заменяет ссылку — оговорка в карточке."""
    card = _card("Генассамблея ООН объединяет 194 государства-члена")
    prov = card["provenance"]
    assert prov["engine"] == lf.ENGINE
    assert prov["model"] is None, "LLM-слоя в скоринге нет"
    assert "match_ratio" in prov["params"] and prov["date"]
    rendered = lf.render_card(card)
    assert "Провенанс" in rendered
    assert "не заменяет ссылку" in rendered


def test_disruption_gate_three_independent_confirmations():
    """Жёсткое правило №1 устава: disruption alert — не без мин. 3
    независимых подтверждений; дубли одного хоста независимости не дают."""
    blocked = lf.disruption_gate(
        ["https://a.com/1", "https://a.com/2", "https://b.com/3"])
    assert blocked["allowed"] is False
    assert blocked["reason"]
    allowed = lf.disruption_gate(
        ["https://a.com/1", "https://b.com/3", "https://c.com/4"])
    assert allowed["allowed"] is True and allowed["reason"] == ""
    assert allowed["distinct_hosts"] == ["a.com", "b.com", "c.com"]
    two = lf.disruption_gate(["https://a.com/1", "https://b.com/3"])
    assert two["allowed"] is False


# ── гвард устава ЛЗ (чек-лист: правила #738 SRC-2 и #553 не изменены) ─────

def test_charter_guard_lz_md():
    """Уставные формулировки library/lz.md на месте — наряд механизирует
    правила, не переписывая их."""
    charter = (REPO_ROOT / "library" / "lz.md").read_text("utf-8")
    for phrase in (
        "НЕ придумывай ссылки",
        "источник не указан",
        "позиция стороны",
        "мин. 3 независимых подтверждений",
        "модель, параметры, дата",
        "#553",
        "#738 SRC-2",
        "[источник](URL)",
    ):
        assert phrase in charter, f"уставная формулировка потеряна: {phrase}"


def test_charter_source_rule_literal():
    charter = (REPO_ROOT / "library" / "lz.md").read_text("utf-8")
    assert ("Заявление стороны конфликта без независимого подтверждения — "
            "не факт, а позиция стороны") in charter


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

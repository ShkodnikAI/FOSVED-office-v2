#!/usr/bin/env python3
"""SUPPLY-PRICE-1 (наряд #858, A.1) — журнал исходов ценового дозора.

Чек-лист наряда: запись/чтение NDJSON (поля в фиксированном порядке),
resume-скип источников с outcome=ok, секрет-гейт (строка с токеноподобной
подстрокой не пишется как есть → error/secret_in_report), выживание
рестарта (тот же путь, два прохода записи/чтения), экспорт моста АСС-3.3
(наряд A.5): rows + excluded с лестницей причин.

Запуск: python -m pytest tests/test_n858_price_journal.py -v
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from proxy import shop_price_journal as pj  # noqa: E402


@pytest.fixture(autouse=True)
def journal_dir(monkeypatch):
    """Журнал — во временном DATABASE_PATH (конвенция tests/test_shop7)."""
    td = tempfile.mkdtemp(prefix="fosved-n858-")
    monkeypatch.setenv("DATABASE_PATH", td)
    yield Path(td)


def _row(**kw):
    base = {"run_id": "run-2026-12-30", "position_id": "lopata-sh",
            "source": "21vek", "url": "https://21vek.by/p/1",
            "outcome": "ok", "reason": "", "http_status": 200,
            "fetched_bytes": 123456, "duration_s": 2.5, "offers_count": 4,
            "warnings": [], "completeness": 1.0}
    base.update(kw)
    return base


def test_write_read_roundtrip_fixed_fields():
    res = pj.append_run_rows([_row()])
    assert res["written"] == 1 and res["error"] is None
    path = Path(res["path"])
    assert path.exists() and path.stat().st_size > 0
    line = path.read_text(encoding="utf-8").strip().splitlines()[0]
    row = json.loads(line)
    # поля в фиксированном порядке наряда A.1
    assert list(row.keys()) == list(pj.JOURNAL_FIELDS)
    got = pj.read_rows(run_id="run-2026-12-30")
    assert len(got) == 1 and got[0]["source"] == "21vek"
    assert got[0]["outcome"] == "ok" and got[0]["http_status"] == 200
    assert got[0]["completeness"] == 1.0 and got[0]["warnings"] == []


def test_unknown_outcome_becomes_error():
    pj.append_run_rows([_row(outcome="что-то-странное")])
    got = pj.read_rows(run_id="run-2026-12-30")
    assert got[0]["outcome"] == "error"
    assert got[0]["reason"] == "unknown_outcome:что-то-странное"


def test_null_completeness_gets_warning():
    pj.append_run_rows([_row(completeness=None)])
    got = pj.read_rows(run_id="run-2026-12-30")
    assert got[0]["completeness"] is None
    assert "completeness_unverified" in got[0]["warnings"]


def test_read_filters_by_run_and_outcome():
    pj.append_run_rows([_row(), _row(url="https://oma.by/p/2", source="oma",
                                     outcome="blocked", http_status=403)])
    assert len(pj.read_rows(run_id="run-2026-12-30")) == 2
    assert len(pj.read_rows(run_id="run-2026-12-30", outcome="ok")) == 1
    assert pj.read_rows(run_id="другой-прогон") == []


def test_resume_skips_ok_sources():
    pj.append_run_rows([_row(), _row(url="https://oma.by/p/2", source="oma",
                                     outcome="blocked", http_status=403)])
    done = pj.ok_sources_for_run("run-2026-12-30")
    assert ("21vek", "https://21vek.by/p/1") in done
    assert ("oma", "https://oma.by/p/2") not in done, "blocked ≠ ok, не скип"


def test_secret_gate_credential_param():
    res = pj.append_run_rows([_row(url="https://shop.by/p/1?token=abc123xyz")])
    assert res["replaced_secret"] == 1
    got = pj.read_rows(run_id="run-2026-12-30")
    assert got[0]["outcome"] == "error"
    assert got[0]["reason"] == pj.REASON_SECRET
    assert got[0]["url"] == "https://shop.by/p/1", "query выброшен"
    assert "abc123xyz" not in json.dumps(got), "токен не в журнале"


def test_secret_gate_known_secret_value(monkeypatch):
    """Контур FO-022: литеральное значение известного секрета из env."""
    secret = "a" * 40  # ≥24 символов, чтобы попал в candidat-проверку
    monkeypatch.setenv("FOSVED_N858_TEST_TOKEN", secret)
    res = pj.append_run_rows([_row(reason=f"редирект на https://x.by/{secret}")])
    assert res["replaced_secret"] == 1
    got = pj.read_rows(run_id="run-2026-12-30")
    assert secret not in json.dumps(got)
    assert got[0]["reason"] == pj.REASON_SECRET


def test_clean_row_not_replaced():
    res = pj.append_run_rows([_row()])
    assert res["replaced_secret"] == 0
    assert pj.read_rows()[0]["outcome"] == "ok"


def test_journal_survives_restart(journal_dir):
    """A.6 п.4 (механика пути/тома): два прохода записи с переоткрытием —
    путь тот же, обе строки читаются (рестарт процесса = новые open())."""
    pj.append_run_rows([_row()])
    rows_before = pj.read_rows()
    # «рестарт»: новый вызов journal_path + append по тому же пути
    assert pj.journal_path() == str(journal_dir / pj.JOURNAL_FILENAME)
    pj.append_run_rows([_row(url="https://oma.by/p/2", source="oma",
                             outcome="empty", offers_count=0,
                             completeness=None)])
    rows_after = pj.read_rows()
    assert len(rows_after) == len(rows_before) + 1


def test_append_disk_failure_does_not_raise(monkeypatch):
    """OSError журнала не роняет приём результата (паттерн _audit)."""
    d = tempfile.mkdtemp(prefix="fosved-n858-fail-")
    os.makedirs(os.path.join(d, pj.JOURNAL_FILENAME))  # путь занят каталогом
    monkeypatch.setenv("DATABASE_PATH", d)
    res = pj.append_run_rows([_row()])
    assert res["written"] == 0 and res["error"]


# ── A.5: экспорт моста АСС-3.3 ────────────────────────────────────────────

OFFER_OK = {"platform": "21vek", "platform_code": "21v-1",
            "url": "https://21vek.by/p/1", "title": "Смесь М-200, 25 кг",
            "price_byn": 12.5}
OFFER_CHEAPER_NO_PACK = {"platform": "21vek", "platform_code": "21v-2",
                         "url": "https://21vek.by/p/1",
                         "title": "Смесь М-200 (фасовка не указана)",
                         "price_byn": 9.9}


def _stub_offers(monkeypatch, mapping):
    monkeypatch.setattr(pj, "_offers_for_runs", lambda run_ids: mapping)


def test_export_row_from_cheapest_parsed_offer(monkeypatch):
    pj.append_run_rows([_row()])
    _stub_offers(monkeypatch, {("run-2026-12-30", "https://21vek.by/p/1"):
                               [OFFER_OK, OFFER_CHEAPER_NO_PACK]})
    res = pj.export_for_acc(run_id="run-2026-12-30")
    assert len(res["rows"]) == 1 and res["excluded"] == []
    r = res["rows"][0]
    assert r["url"] == "https://21vek.by/p/1"
    assert r["price_byn"] == 12.5, "цена и фасовка — из ОДНОГО оффера"
    assert r["pack"] == "25 кг"
    assert r["price_per_unit_byn"] == pytest.approx(0.5)
    assert r["outcome"] == "ok"
    assert r["fetched_at"]


def test_export_excluded_pack_unparsed(monkeypatch):
    pj.append_run_rows([_row()])
    _stub_offers(monkeypatch, {("run-2026-12-30", "https://21vek.by/p/1"):
                               [OFFER_CHEAPER_NO_PACK]})
    res = pj.export_for_acc()
    assert res["rows"] == []
    assert res["excluded"] == [{"url": "https://21vek.by/p/1",
                                "outcome": "ok",
                                "reason": "pack_unparsed"}]


def test_export_excluded_price_unparsed_and_empty(monkeypatch):
    pj.append_run_rows([
        _row(url="https://21vek.by/p/1"),
        _row(url="https://oma.by/p/2", source="oma", outcome="partial"),
    ])
    _stub_offers(monkeypatch, {
        ("run-2026-12-30", "https://21vek.by/p/1"):
            [{"platform": "21vek", "platform_code": "21v-1",
              "url": "https://21vek.by/p/1", "title": "Смесь 25 кг",
              "price_byn": None}],
        # для oma офферов нет вообще
    })
    res = pj.export_for_acc()
    assert res["rows"] == []
    reasons = {e["url"]: e["reason"] for e in res["excluded"]}
    assert reasons["https://21vek.by/p/1"] == "price_unparsed"
    assert reasons["https://oma.by/p/2"] == "empty_offers"


def test_export_skips_blocked_and_error_sources(monkeypatch):
    pj.append_run_rows([_row(outcome="blocked", http_status=403),
                        _row(url="https://oma.by/p/2", source="oma")])
    _stub_offers(monkeypatch, {("run-2026-12-30", "https://oma.by/p/2"):
                               [OFFER_OK]})
    res = pj.export_for_acc()
    assert len(res["rows"]) == 1
    assert res["rows"][0]["url"] == "https://oma.by/p/2"

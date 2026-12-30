#!/usr/bin/env python3
"""SUPPLY-PRICE-1 (наряд #858, A.4) — реестр позиций/параметров, гвард,
нарезка прогонов (системность).

Чек-лист наряда: валидатор по образцу существующих реестров (негативы:
отрицательный порог, min_sources < 1 → ошибка; позиция без источников →
warning completeness_unverified); подключение к CI-джобе проверки
(джоба price-watch в .github/workflows/ci.yml); репо-позитив — реальный
реестр валиден; нарезка run_price_watch_due: до утверждения владельцем —
пустая, approved-позиции по частоте (daily/weekly/monthly), resume A.1.

Запуск: python -m pytest tests/test_n858_price_watch_registry.py -v
"""
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('TELEGRAM_BOT_TOKEN', 'test-bot-token')
os.environ.setdefault('OWNER_TELEGRAM_ID', '555000')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n858-registry')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')

from proxy import shop_price_journal as pj  # noqa: E402
from proxy import shop_supply as sup  # noqa: E402
import llm_proxy  # noqa: E402,F401 — регистрация роутов routes_tail на app
from proxy.core import _query, app  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "price_watch_gate",
    REPO_ROOT / "scripts" / "price_watch_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def _params(**over):
    base = {"outlier_pct": 30, "jump_pct": 20, "stale_days": 30,
            "min_sources": 3, "vat": "unknown", "price_kind": "unknown",
            "frequency": "weekly"}
    base.update(over)
    return {k: {"value": v, "approved": False} for k, v in base.items()}


def _position(**over):
    base = {"position": "lopata-shtyk-25kg", "name": "Лопата штыковая",
            "sources": ["https://21vek.by/", "https://oma.by/"],
            "frequency": "weekly", "product_id": None,
            "approved": False, "approved_at": None}
    base.update(over)
    return base


# ── валидатор (негативы наряда) ───────────────────────────────────────────

def test_validator_positive_clean():
    assert gate.validate_params(_params()) == []
    errs, warns = gate.validate_positions([_position()])
    assert errs == [] and warns == []


def test_negative_threshold_is_error():
    errs = gate.validate_params(
        {**_params(), "outlier_pct": {"value": -5, "approved": False}})
    assert "params.outlier_pct: отрицательный порог (-5)" in errs
    errs = gate.validate_params(
        {**_params(), "jump_pct": {"value": -0.1, "approved": False}})
    assert any("jump_pct" in e and "отрицательный" in e for e in errs)


def test_min_sources_below_one_is_error():
    errs = gate.validate_params(
        {**_params(), "min_sources": {"value": 0, "approved": False}})
    assert "params.min_sources: меньше 1" in errs


def test_position_without_sources_is_warning_not_error():
    """A.4: позиция без источников → warning completeness_unverified."""
    errs, warns = gate.validate_positions([_position(sources=[])])
    assert errs == []
    assert "lopata-shtyk-25kg:completeness_unverified" in warns


def test_bad_source_url_and_frequency_and_dup():
    errs, _ = gate.validate_positions([
        _position(sources=["ftp://x", "не url"]),
        _position(position="lopata-shtyk-25kg"),  # дубликат
        _position(position="p2", frequency="hourly"),
        _position(position="p3", product_id="77"),
    ])
    joined = "\n".join(errs)
    assert "не http(s)-URL" in joined and "дубликат" in joined
    assert "p2: frequency вне" in joined
    assert "p3: product_id не int/null" in joined


def test_approved_sync_errors():
    errs, _ = gate.validate_positions([_position(approved=True)])
    assert errs == ["lopata-shtyk-25kg: approved:true без approved_at"]
    errs, _ = gate.validate_positions(
        [_position(approved=False, approved_at="2026-12-30T00:00:00Z")])
    assert errs == ["lopata-shtyk-25kg: approved:false с заполненным approved_at"]


def test_gate_selftest_and_repo_check():
    """Selftest гейта сходится; реальный реестр репо валиден (репо-позитив)."""
    assert gate.selftest()
    errs, _warns = gate.check_repo()
    assert errs == [], errs


def test_ci_job_present():
    wf = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8")
    assert "price-watch:" in wf
    assert "scripts/price_watch_gate.py --selftest" in wf
    assert "scripts/price_watch_gate.py" in wf
    gi = (REPO_ROOT / ".gitignore").read_text("utf-8")
    assert "!data/price_watch_positions.json" in gi
    assert "!scripts/price_watch_gate.py" in gi


# ── нарезка прогонов (системность) ────────────────────────────────────────

def _shop_ddl():
    ddl = (REPO_ROOT / "app.mlog").read_text(encoding="utf-8")
    creates = re.findall(r'db_execute\("(CREATE (?:TABLE|INDEX)[^"]+)"\)', ddl)
    alters = re.findall(r'try db_execute\("(ALTER TABLE shop_[^"]+)"\)', ddl)
    return [s for s in creates if "shop_" in s] + alters


@pytest.fixture(autouse=True)
def shop_db(monkeypatch):
    monkeypatch.setenv("SUPPLY_AGENT_TOKEN", "supply-test-token-abc123")
    db_file = os.path.join(os.environ["DATABASE_PATH"], "fosved.db")
    os.makedirs(os.environ["DATABASE_PATH"], exist_ok=True)
    conn = sqlite3.connect(db_file)
    for stmt in _shop_ddl():
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e):
                raise
    conn.commit()
    conn.close()
    sup.ensure_schema()
    for t in ("shop_price_history", "shop_offers", "shop_sellers",
              "shop_products", "shop_watches", "shop_supply_queue",
              "shop_supply_waves"):
        _query(f"DELETE FROM {t}")
    if os.path.exists(pj.journal_path()):
        os.remove(pj.journal_path())
    yield
    for t in ("shop_price_history", "shop_offers", "shop_sellers",
              "shop_products", "shop_watches", "shop_supply_queue",
              "shop_supply_waves"):
        _query(f"DELETE FROM {t}")
    if os.path.exists(pj.journal_path()):
        os.remove(pj.journal_path())


def _registry_file(params, positions):
    td = tempfile.mkdtemp(prefix="fosved-n858-reg-")
    path = Path(td) / "price_watch_positions.json"
    path.write_text(json.dumps({"params": params, "positions": positions},
                               ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_due_skips_unapproved_params_and_position():
    """Слово владельца «встраивай в системный процесс, чтобы это работало,
    а не повисло» — но до вердиктов нарезка ЧЕСТНО пустая."""
    reg = _registry_file(_params(), [_position()])
    res = sup.run_price_watch_due(registry_path=reg)
    assert res["enqueued"] == []
    assert any("параметры реестра не утверждены" in s["reason"]
               for s in res["skipped"])
    reg2 = _registry_file(
        {k: {**v, "approved": True} for k, v in _params().items()},
        [_position()])  # позиция не утверждена
    res2 = sup.run_price_watch_due(registry_path=reg2)
    assert res2["enqueued"] == []
    assert any("позиция не утверждена" in s["reason"] for s in res2["skipped"])
    assert not _query("SELECT task_id FROM shop_supply_queue WHERE "
                      "type='price_watch'", fetch=True)


def test_due_enqueues_approved_position_with_host_sources():
    """approved всё → задание price_watch; имя источника — хост URL."""
    reg = _registry_file(
        {k: {**v, "approved": True} for k, v in _params().items()},
        [_position(approved=True, approved_at="2026-12-30T00:00:00Z")])
    res = sup.run_price_watch_due(registry_path=reg)
    assert len(res["enqueued"]) == 1
    row = _query("SELECT * FROM shop_supply_queue WHERE task_id=?",
                 (res["enqueued"][0]["task_id"],), fetch=True)[0]
    assert row["type"] == "price_watch" and row["status"] == "pending"
    pkg = json.loads(row["query"])
    assert pkg["position_id"] == "lopata-shtyk-25kg"
    assert pkg["sources"] == [{"source": "21vek.by", "url": "https://21vek.by/"},
                              {"source": "oma.by", "url": "https://oma.by/"}]


def test_due_respects_frequency_interval():
    reg = _registry_file(
        {k: {**v, "approved": True} for k, v in _params().items()},
        [_position(approved=True, approved_at="2026-12-30T00:00:00Z")])
    now = datetime.now(timezone.utc)
    pj.append_run_rows([{"run_id": "pw-old", "position_id": "lopata-shtyk-25kg",
                         "source": "21vek.by", "url": "https://21vek.by/",
                         "outcome": "ok", "ts_iso": (now - timedelta(days=1))
                         .strftime("%Y-%m-%dT%H:%M:%SZ")}])
    res = sup.run_price_watch_due(registry_path=reg, now=now)
    assert res["enqueued"] == [], "ok-прогон сутки назад — weekly не подошёл"
    assert any("не подошёл срок (weekly)" in s["reason"]
               for s in res["skipped"])
    res2 = sup.run_price_watch_due(registry_path=reg,
                                   now=now + timedelta(days=8))
    assert len(res2["enqueued"]) == 1, "через 8 дней срок подошёл"


def test_due_same_minute_no_duplicate_tasks():
    """Двойной вызов нарезки в ту же минуту: открытое задание того же run —
    дубль не ставится (гард по открытым заданиям очереди)."""
    reg = _registry_file(
        {k: {**v, "approved": True} for k, v in _params().items()},
        [_position(approved=True, approved_at="2026-12-30T00:00:00Z")])
    now = datetime.now(timezone.utc)
    res1 = sup.run_price_watch_due(registry_path=reg, now=now)
    assert len(res1["enqueued"]) == 1
    res2 = sup.run_price_watch_due(registry_path=reg, now=now)
    assert res2["enqueued"] == []
    assert any("задание этого прогона уже в очереди" in s["reason"]
               for s in res2["skipped"])


def test_due_fresh_interval_refetches_old_ok_sources():
    """Прошлый прогон ok 30 дней назад: weekly срок подошёл → НОВЫЙ прогон
    ставится (цены могли измениться; resume A.1 — про ТОТ ЖЕ run_id,
    не про вечный пропуск)."""
    reg = _registry_file(
        {k: {**v, "approved": True} for k, v in _params().items()},
        [_position(approved=True, approved_at="2026-12-30T00:00:00Z")])
    now = datetime.now(timezone.utc)
    pj.append_run_rows([{"run_id": "pw-old", "position_id": "lopata-shtyk-25kg",
                         "source": "21vek.by", "url": "https://21vek.by/",
                         "outcome": "ok",
                         "ts_iso": (now - timedelta(days=30))
                         .strftime("%Y-%m-%dT%H:%M:%SZ")}])
    res = sup.run_price_watch_due(registry_path=reg, now=now)
    assert len(res["enqueued"]) == 1, "новый прогон после интервала"


def test_due_same_run_after_result_skips_completed():
    """Повтор нарезки с тем же run после пришедшего результата: все
    источники ok → enqueue возвращает None → честный skip (resume A.1)."""
    reg = _registry_file(
        {k: {**v, "approved": True} for k, v in _params().items()},
        [_position(approved=True, approved_at="2026-12-30T00:00:00Z")])
    now = datetime.now(timezone.utc)
    run_id = f"pw-{now.strftime('%Y%m%dT%H%M')}-lopata-shtyk-25kg"
    pj.append_run_rows([{"run_id": run_id,
                         "position_id": "lopata-shtyk-25kg",
                         "source": "21vek.by", "url": "https://21vek.by/",
                         "outcome": "ok", "ts_iso": "2020-01-01T00:00:00Z"},
                        {"run_id": run_id,
                         "position_id": "lopata-shtyk-25kg",
                         "source": "oma.by", "url": "https://oma.by/",
                         "outcome": "ok", "ts_iso": "2020-01-01T00:00:00Z"}])
    res = sup.run_price_watch_due(registry_path=reg, now=now)
    assert res["enqueued"] == []
    assert any("все источники ok (resume)" in s["reason"]
               for s in res["skipped"])


def test_cron_endpoint_auth_and_shape(client, monkeypatch):
    """/cron/price-watch-run: XFF-внешний без секрета → 403; с секретом →
    200 и честная нарезка (approved:false → пустая, skipped с причиной)."""
    monkeypatch.setenv("CRON_SECRET", "cron-secret-xyz")
    ext = {"X-Forwarded-For": "1.2.3.4"}
    r403 = client.get("/cron/price-watch-run", headers=ext)
    assert r403.status_code == 403
    ok = client.get("/cron/price-watch-run", headers=ext,
                    query_string={"secret": "cron-secret-xyz"})
    assert ok.status_code == 200, ok.get_data(as_text=True)
    body = ok.get_json()
    assert body["enqueued"] == []
    assert any("параметры реестра не утверждены" in s["reason"]
               for s in body["skipped"])


@pytest.fixture()
def client():
    return app.test_client()

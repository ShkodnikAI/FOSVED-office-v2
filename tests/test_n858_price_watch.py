#!/usr/bin/env python3
"""SUPPLY-PRICE-1 (наряд #858, A.3/A.6) — ценовой дозор в очереди снабженца.

Чек-лист наряда: тип задания price_watch (позиция → пакет источников);
/supply/next отдаёт пакет; /supply/result принимает офферы + исходы
источников; каждая строка → журнал A.1; пересбор досье и одно сообщение
владельцу — тем же механизмом волн; resume (повторный прогон с тем же
run_id пропускает ok-источники); протухание → error-строки журнала
(reason=task_timeout). Smoke A.6 пп.1–2 — реальными HTTP-вызовами через
test_client (транспорт и Telegram не используются, сеть не трогается).

Запуск: python -m pytest tests/test_n858_price_watch.py -v
"""
import json
import os
import re
import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('TELEGRAM_BOT_TOKEN', 'test-bot-token')
os.environ.setdefault('OWNER_TELEGRAM_ID', '555000')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n858-watch')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')

from proxy import shop_price_journal as pj  # noqa: E402
from proxy import shop_supply as sup  # noqa: E402
import llm_proxy  # noqa: E402,F401 — регистрация роутов routes_tail на app
from proxy.core import _query, app  # noqa: E402

TOKEN = "supply-test-token-abc123"
HDR = {"Authorization": f"Bearer {TOKEN}"}

SOURCES = [("21vek", "https://21vek.by/p/lopata"),
           ("oma", "https://oma.by/p/lopata")]

OFFER_21VEK = {
    "platform": "21vek", "platform_code": "21v-lop-1",
    "url": "https://21vek.by/p/lopata",
    "title": "Лопата штыковая, 2 шт", "price_byn": 24.9,
}


def _shop_ddl():
    ddl = (REPO_ROOT / "app.mlog").read_text(encoding="utf-8")
    creates = re.findall(r'db_execute\("(CREATE (?:TABLE|INDEX)[^"]+)"\)', ddl)
    alters = re.findall(r'try db_execute\("(ALTER TABLE shop_[^"]+)"\)', ddl)
    return [s for s in creates if "shop_" in s] + alters


@pytest.fixture(autouse=True)
def shop_db(monkeypatch):
    monkeypatch.setenv("SUPPLY_AGENT_TOKEN", TOKEN)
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
    _query("DELETE FROM system_settings WHERE key IN "
           "('supply_platforms', 'supply_last_seen')")
    # журнал — чистый файл в DATABASE_PATH каждого теста
    if os.path.exists(pj.journal_path()):
        os.remove(pj.journal_path())
    sent = []
    monkeypatch.setattr("proxy.shop_supply._send_owner_update",
                        lambda text: sent.append(text) or True)
    yield sent
    for t in ("shop_price_history", "shop_offers", "shop_sellers",
              "shop_products", "shop_watches", "shop_supply_queue",
              "shop_supply_waves"):
        _query(f"DELETE FROM {t}")
    if os.path.exists(pj.journal_path()):
        os.remove(pj.journal_path())


@pytest.fixture()
def client():
    return app.test_client()


def _run_id():
    return f"run-{uuid.uuid4().hex[:8]}"


def test_enqueue_creates_price_watch_task(client):
    """A.6 п.1 (smoke): /supply/next отдаёт задание price_watch с пакетом
    {run_id, position_id, name, sources[]} — ожидаемый JSON."""
    t = sup.enqueue_price_watch(_run_id(), "lopata-sh", "Лопата штыковая",
                                SOURCES)
    r = client.get("/supply/next", headers=HDR)
    assert r.status_code == 200
    task = r.get_json()["task"]
    assert task["task_id"] == t
    assert task["type"] == "price_watch" and task["platform"] == "price_watch"
    pkg = json.loads(task["query"])
    assert pkg["position_id"] == "lopata-sh" and pkg["name"] == "Лопата штыковая"
    assert pkg["sources"] == [{"source": s, "url": u} for s, u in SOURCES]
    row = _query("SELECT * FROM shop_supply_queue WHERE task_id=?",
                 (t,), fetch=True)[0]
    assert row["status"] == "dispatched" and row["url"] is None


def test_result_writes_journal_and_offers(client):
    """A.6 п.2 (smoke): POST /supply/result с оффером → строка в журнале
    на каждый источник, офферы в shop_offers (product_id), одно сообщение."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата штыковая",
                                SOURCES, product_id=77)
    _query("INSERT INTO shop_products (id, title) VALUES (77, 'Лопата')")
    payload = {"task_id": t, "ok": True, "run_id": rid,
               "position_id": "lopata-sh",
               "offers": [OFFER_21VEK],
               "sources": [
                   {"source": "21vek", "url": "https://21vek.by/p/lopata",
                    "outcome": "ok", "reason": "", "http_status": 200,
                    "fetched_bytes": 120000, "duration_s": 2.1,
                    "offers_count": 1, "warnings": [], "completeness": 1.0},
                   {"source": "oma", "url": "https://oma.by/p/lopata",
                    "outcome": "blocked", "reason": "403",
                    "http_status": 403, "fetched_bytes": 512,
                    "duration_s": 0.8, "offers_count": 0,
                    "warnings": [], "completeness": None},
               ]}
    r = client.post("/supply/result", json=payload, headers=HDR)
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["ok"] is True and body["offers_saved"] == 1
    assert body["journal_written"] == 2, "строка журнала на (прогон × источник)"
    rows = pj.read_rows(run_id=rid)
    assert len(rows) == 2
    by_src = {r["source"]: r for r in rows}
    assert by_src["21vek"]["outcome"] == "ok"
    assert by_src["oma"]["outcome"] == "blocked"
    assert by_src["oma"]["http_status"] == 403
    assert by_src["oma"]["completeness"] is None
    assert "completeness_unverified" in by_src["oma"]["warnings"]
    # офферы — тем же _persist_offers (product_id=77, platform из оффера)
    off = _query("SELECT * FROM shop_offers WHERE product_id=77", fetch=True)
    assert len(off) == 1 and off[0]["platform"] == "21vek"
    assert off[0]["price_byn"] == pytest.approx(24.9)
    # досье пересобрано тем же кодом волн — snapshot в БД
    doss = _query("SELECT product_id FROM shop_dossiers WHERE product_id=77",
                  fetch=True)
    assert doss, "досье пересобрано после приёма результата"
    msg = _query("SELECT details FROM audit_log WHERE action='shop_supply' "
                 "ORDER BY rowid DESC LIMIT 1", fetch=True)
    assert msg, "аудит приёма записан"


def test_wave_single_message_with_sources(shop_db, client):
    """Одно сообщение на волну, текст — исходы источников («Ценовой дозор»),
    для позиции без товара — без досье, с именем журнала."""
    sent = shop_db
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата штыковая", SOURCES)
    payload = {"task_id": t, "ok": True, "run_id": rid,
               "position_id": "lopata-sh", "offers": [],
               "sources": [{"source": "21vek",
                            "url": "https://21vek.by/p/lopata",
                            "outcome": "ok", "http_status": 200,
                            "offers_count": 2, "completeness": 1.0},
                           {"source": "oma", "url": "https://oma.by/p/lopata",
                            "outcome": "blocked", "http_status": 403,
                            "offers_count": 0, "completeness": None}]}
    r = client.post("/supply/result", json=payload, headers=HDR)
    assert r.status_code == 200
    assert len(sent) == 1, "ровно одно сообщение на волну"
    text = sent[0]
    assert "Ценовой дозор" in text and "Лопата штыковая" in text
    assert "· 21vek: ok (2 предложения)" in text
    assert "· oma: blocked (HTTP 403)" in text
    assert pj.JOURNAL_FILENAME in text
    assert "Досье обновлено" not in text, "товара нет — досье не изобретается"
    # повторный notify не шлёт (флаг notified)
    sup.notify_wave_if_complete(_query(
        "SELECT wave_id FROM shop_supply_queue WHERE task_id=?",
        (t,), fetch=True)[0]["wave_id"])
    assert len(sent) == 1


def test_resume_skips_ok_sources(client):
    """Повторный прогон с тем же run_id: ok-источники не в пакете; все ok —
    задание не создаётся (None)."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES)
    client.post("/supply/result", json={
        "task_id": t, "ok": True, "run_id": rid, "position_id": "lopata-sh",
        "offers": [], "sources": [
            {"source": "21vek", "url": "https://21vek.by/p/lopata",
             "outcome": "ok", "offers_count": 1, "completeness": 1.0},
            {"source": "oma", "url": "https://oma.by/p/lopata",
             "outcome": "blocked", "http_status": 403, "offers_count": 0,
             "completeness": None}]}, headers=HDR)
    t2 = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES)
    assert t2, "есть не-ok источник — задание создаётся"
    pkg = json.loads(_query("SELECT query FROM shop_supply_queue WHERE "
                            "task_id=?", (t2,), fetch=True)[0]["query"])
    assert pkg["sources"] == [{"source": "oma",
                               "url": "https://oma.by/p/lopata"}], \
        "ok-источник пропущен (resume)"
    client.post("/supply/result", json={
        "task_id": t2, "ok": True, "run_id": rid, "position_id": "lopata-sh",
        "offers": [], "sources": [
            {"source": "oma", "url": "https://oma.by/p/lopata",
             "outcome": "ok", "offers_count": 0, "completeness": 1.0}]},
        headers=HDR)
    assert sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES) is \
        None, "все ok — повторный прогон не создаёт задание"


def test_bad_sources_format_rejected_without_journal(client):
    """ok:true без sources[] → failed result_format, журнал НЕ пишется
    (валидация до записи — resume не получит ложных ok)."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES)
    r = client.post("/supply/result", json={"task_id": t, "ok": True,
                                            "offers": []}, headers=HDR)
    assert r.status_code == 200 and r.get_json()["ok"] is True
    row = _query("SELECT status, kind FROM shop_supply_queue WHERE task_id=?",
                 (t,), fetch=True)[0]
    assert row["status"] == "failed" and row["kind"] == "result_format"
    assert pj.read_rows(run_id=rid) == []
    # sources без source/url — тоже result_format, журнал пуст
    t2 = sup.enqueue_price_watch(rid + "-b", "lopata-sh", "Лопата", SOURCES)
    client.post("/supply/result", json={
        "task_id": t2, "ok": True, "offers": [],
        "sources": [{"source": "21vek", "url": ""}]}, headers=HDR)
    row2 = _query("SELECT kind FROM shop_supply_queue WHERE task_id=?",
                  (t2,), fetch=True)[0]
    assert row2["kind"] == "result_format"
    assert pj.read_rows(run_id=rid + "-b") == []


def test_offers_format_error_keeps_journal_out(client):
    """Кривой оффер → result_format ДО журналирования: строки источников не
    пишутся, чтобы повторный прогон не потерял исходы."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES,
                                product_id=77)
    r = client.post("/supply/result", json={
        "task_id": t, "ok": True, "run_id": rid,
        "position_id": "lopata-sh",
        "offers": [{"platform_code": "", "url": "https://x"}],
        "sources": [{"source": "21vek", "url": "https://21vek.by/p/lopata",
                     "outcome": "ok", "offers_count": 0,
                     "completeness": 1.0}]}, headers=HDR)
    row = _query("SELECT kind FROM shop_supply_queue WHERE task_id=?",
                 (t,), fetch=True)[0]
    assert row["kind"] == "result_format"
    assert pj.read_rows(run_id=rid) == []


def test_price_watch_timeout_journals_task_timeout(client, monkeypatch):
    """Протухшее price_watch → failed/task_timeout + error-строки журнала
    по каждому источнику пакета (run виден даже без ответа снабженца)."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES)
    _query("UPDATE shop_supply_queue SET created_at=datetime('now', "
           "'-999 seconds'), timeout_s=60 WHERE task_id=?", (t,))
    sup.expire_stale_tasks()
    row = _query("SELECT status, kind FROM shop_supply_queue WHERE task_id=?",
                 (t,), fetch=True)[0]
    assert row["status"] == "failed" and row["kind"] == "task_timeout"
    rows = pj.read_rows(run_id=rid)
    assert len(rows) == 2
    assert {r["outcome"] for r in rows} == {"error"}
    assert {r["reason"] for r in rows} == {"task_timeout"}


def test_productless_offers_stay_in_result_json(client):
    """Позиция без product_id: офферы НЕ в shop_offers (product_id NOT NULL),
    остаются в result_json — экспорт моста берёт их оттуда (A.5)."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата", SOURCES)
    client.post("/supply/result", json={
        "task_id": t, "ok": True, "run_id": rid, "position_id": "lopata-sh",
        "offers": [OFFER_21VEK],
        "sources": [{"source": "21vek", "url": "https://21vek.by/p/lopata",
                     "outcome": "ok", "offers_count": 1,
                     "completeness": 1.0}]}, headers=HDR)
    assert not _query("SELECT id FROM shop_offers", fetch=True)
    row = _query("SELECT result_json FROM shop_supply_queue WHERE task_id=?",
                 (t,), fetch=True)[0]
    assert OFFER_21VEK["platform_code"] in row["result_json"]


def test_export_after_full_cycle(client):
    """A.5 сквозняк: полный цикл очередь → результат → журнал → экспорт
    моста АСС (url, fetched_at, price_byn, pack, price_per_unit_byn)."""
    rid = _run_id()
    t = sup.enqueue_price_watch(rid, "lopata-sh", "Лопата штыковая",
                                SOURCES, product_id=77)
    _query("INSERT INTO shop_products (id, title) VALUES (77, 'Лопата')")
    client.post("/supply/result", json={
        "task_id": t, "ok": True, "run_id": rid, "position_id": "lopata-sh",
        "offers": [OFFER_21VEK],
        "sources": [{"source": "21vek", "url": "https://21vek.by/p/lopata",
                     "outcome": "ok", "http_status": 200, "offers_count": 1,
                     "completeness": 1.0},
                    {"source": "oma", "url": "https://oma.by/p/lopata",
                     "outcome": "blocked", "http_status": 403,
                     "offers_count": 0, "completeness": None}]}, headers=HDR)
    res = pj.export_for_acc(run_id=rid)
    assert len(res["rows"]) == 1
    r = res["rows"][0]
    assert r["url"] == "https://21vek.by/p/lopata"
    assert r["price_byn"] == pytest.approx(24.9)
    assert r["pack"] == "2 шт"
    assert r["price_per_unit_byn"] == pytest.approx(12.45)
    assert r["outcome"] == "ok"
    # blocked-источник не в rows (в excluded нет — офферов у него не было)
    assert all(e["url"] != "https://oma.by/p/lopata" for e in res["excluded"])


def test_result_requires_token(client):
    assert client.post("/supply/result", json={"task_id": "x",
                                               "ok": True}).status_code == 401

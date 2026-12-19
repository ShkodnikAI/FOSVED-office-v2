#!/usr/bin/env python3
"""Наряд #823 OPS-HARDEN-1: медиа-харднед + latency-метрики + doctor.

Проверка реальным путём:
- media_guard: капа размера ДО скачивания, extension allowlist (множество
  форматов doc_extract + TG_DOC_EXT_EXTRA), санитизация file_name;
- /extract-document: отказ ДО скачивания при превышении капы / запрещённом
  расширении + audit media_rejected; реальный ok-путь (txt) не сломан;
- _tg_download_file: streaming-гвард — Content-Length-отказ, чанковый
  обрыв по сумме, честный ok;
- latency_metrics: P50/P95 (nearest-rank), срезы деп/провайдер, ingress
  статистика (очередь, dead-letter за сутки), night_block, endpoint;
- scripts/doctor.py: exit-коды 0/1/2 по tmp-стендам.
"""
import base64
import json
import os
import subprocess
import sqlite3
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('API_SECRET', 'test-secret-823')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('TELEGRAM_BOT_TOKEN', 'test-bot-token')
os.environ.setdefault('OWNER_TELEGRAM_ID', '555000')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n823-test')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')

import proxy.routes_core as rc  # noqa: E402
import proxy.telegram as tg  # noqa: E402
import llm_proxy  # noqa: E402,F401 — регистрация хвостовых роутов
from proxy.core import _query, app  # noqa: E402
from proxy.media_guard import (  # noqa: E402
    check_meta, safe_suffix, max_file_bytes, allowed_exts, _extra_exts,
)


def _cleanup_audit():
    for row in _query("SELECT id FROM audit_log WHERE action IN "
                      "('media_rejected', 'telegram_file_downloaded', "
                      "'telegram_file_download_error', 'document_extracted')",
                      (), fetch=True):
        _query("DELETE FROM audit_log WHERE id=?", (row["id"],))


def _last_audit(action):
    rows = _query("SELECT details FROM audit_log WHERE action=? "
                  "ORDER BY id DESC LIMIT 1", (action,), fetch=True)
    return json.loads(rows[0]["details"]) if rows else None


# ── 1. media_guard: капа, allowlist, санитизация ─────────────────────────────

def test_capa_exceeded_rejected_before_download():
    ok, reason = check_meta(25 * 1024 * 1024, "report.pdf")
    assert not ok
    assert "капу" in reason, reason


def test_capa_env_override():
    old = os.environ.get("TG_MAX_FILE_BYTES")
    os.environ["TG_MAX_FILE_BYTES"] = "1024"
    try:
        assert max_file_bytes() == 1024
        ok, reason = check_meta(2048, "a.txt")
        assert not ok and "капу" in reason
        ok, _ = check_meta(1024, "a.txt")
        assert ok
    finally:
        if old is None:
            os.environ.pop("TG_MAX_FILE_BYTES", None)
        else:
            os.environ["TG_MAX_FILE_BYTES"] = old


def test_allowed_ext_passes_and_size_none_ok():
    ok, reason = check_meta(None, "doc.docx")
    assert ok, reason
    ok, _ = check_meta(100, "notes.md")
    assert ok
    assert ".pdf" in allowed_exts() and ".xlsx" in allowed_exts()


def test_forbidden_ext_rejected():
    ok, reason = check_meta(100, "payload.exe")
    assert not ok
    assert "allowlist" in reason, reason
    ok, _ = check_meta(100, "noext")
    assert not ok and "расширение" in reason


def test_extra_exts_from_env():
    old = os.environ.get("TG_DOC_EXT_EXTRA")
    os.environ["TG_DOC_EXT_EXTRA"] = ".heic, webp junk!!"
    try:
        extra = _extra_exts()
        assert ".heic" in extra and ".webp" in extra
        assert ".junk!!" not in extra  # кривые токены отсекаются
        ok, _ = check_meta(10, "img.heic")
        assert ok
    finally:
        if old is None:
            os.environ.pop("TG_DOC_EXT_EXTRA", None)
        else:
            os.environ["TG_DOC_EXT_EXTRA"] = old


def test_safe_suffix_sanitization():
    assert safe_suffix("report.pdf") == ".pdf"
    assert safe_suffix("REPORT.PDF") == ".pdf"
    assert safe_suffix("../../evil.sh") == ".sh"  # слэши отброшены целиком
    assert safe_suffix(".bashrc") == ""           # скрытый файл — без суффикса
    assert safe_suffix("weird..name..txt") == ".txt"
    assert safe_suffix("x.pd\u0304f") == ".pdf"  # NFKD сносит штрих — легальный pdf, обхода нет
    assert safe_suffix("") == ""
    assert safe_suffix(None) == ""
    assert "/" not in (safe_suffix("../a/b/c.txt") or "/")
    assert ".." not in safe_suffix("a..txt")


# ── 2. /extract-document: гварды до скачивания ───────────────────────────────

def test_extract_rejects_oversize_before_download():
    client = app.test_client()
    _cleanup_audit()
    called = {"download": 0}

    def fake_info(file_id):
        return {"file_path": "documents/big.pdf", "file_size": 30 * 1024 * 1024}

    def fake_dl(file_path):
        called["download"] += 1
        return b"should-not-be-called"

    orig_info, orig_dl = rc._tg_get_file_info, rc._tg_download_file
    rc._tg_get_file_info = fake_info
    rc._tg_download_file = fake_dl
    try:
        resp = client.post("/extract-document",
                           json={"file_id": "f1", "file_name": "big.pdf"})
    finally:
        rc._tg_get_file_info, rc._tg_download_file = orig_info, orig_dl
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "error" and "капу" in body["message"]
    assert called["download"] == 0, "файл скачан вопреки гварду капы"
    audit = _last_audit("media_rejected")
    assert audit and "капу" in audit.get("reason", "")


def test_extract_rejects_forbidden_ext_before_download():
    client = app.test_client()
    _cleanup_audit()
    called = {"download": 0}

    def fake_info(file_id):
        return {"file_path": "documents/x.exe", "file_size": 10}

    def fake_dl(file_path):
        called["download"] += 1
        return b"nope"

    orig_info, orig_dl = rc._tg_get_file_info, rc._tg_download_file
    rc._tg_get_file_info = fake_info
    rc._tg_download_file = fake_dl
    try:
        resp = client.post("/extract-document",
                           json={"file_id": "f2", "file_name": "x.exe"})
    finally:
        rc._tg_get_file_info, rc._tg_download_file = orig_info, orig_dl
    body = resp.get_json()
    assert body["status"] == "error" and "allowlist" in body["message"]
    assert called["download"] == 0


def test_extract_real_txt_path_still_works():
    client = app.test_client()
    _cleanup_audit()
    payload = "привет из наряда #823".encode("utf-8")

    def fake_info(file_id):
        return {"file_path": "documents/note.txt", "file_size": len(payload)}

    def fake_dl(file_path):
        return payload

    orig_info, orig_dl = rc._tg_get_file_info, rc._tg_download_file
    rc._tg_get_file_info = fake_info
    rc._tg_download_file = fake_dl
    try:
        resp = client.post("/extract-document",
                           json={"file_id": "f3", "file_name": "note.txt"})
    finally:
        rc._tg_get_file_info, rc._tg_download_file = orig_info, orig_dl
    body = resp.get_json()
    assert body["status"] == "ok", body
    assert "привет из наряда #823" in body["text"]


# ── 3. _tg_download_file: streaming-гвард ────────────────────────────────────

class _FakeResp:
    def __init__(self, headers, chunks):
        self.headers = headers
        self._chunks = chunks
        self.closed = False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=8192):
        yield from self._chunks

    def close(self):
        self.closed = True


def test_download_streaming_content_length_reject(monkeypatch):
    _cleanup_audit()
    cap = max_file_bytes()
    big = _FakeResp({"Content-Length": str(cap + 10)}, [])
    monkeypatch.setattr(tg.http_requests, "get",
                        lambda url, timeout=60, stream=False: big)
    assert tg._tg_download_file("documents/big.bin") is None
    audit = _last_audit("media_rejected")
    assert audit and "Content-Length" in audit.get("reason", "")
    assert big.closed is False  # тело не читалось вовсе


def test_download_streaming_chunk_overflow_reject(monkeypatch):
    _cleanup_audit()
    cap = max_file_bytes()
    chunk = b"x" * (64 * 1024)
    n_chunks = cap // len(chunk) + 2  # гарантированный перелив
    resp = _FakeResp({}, [chunk] * n_chunks)
    monkeypatch.setattr(tg.http_requests, "get",
                        lambda url, timeout=60, stream=False: resp)
    assert tg._tg_download_file("documents/sneaky.bin") is None
    audit = _last_audit("media_rejected")
    assert audit and "при скачивании" in audit.get("reason", "")
    assert resp.closed is True  # соединение закрыто при обрыве


def test_download_streaming_ok(monkeypatch):
    _cleanup_audit()
    payload = b"%PDF-ok-n823"
    resp = _FakeResp({}, [payload])
    monkeypatch.setattr(tg.http_requests, "get",
                        lambda url, timeout=60, stream=False: resp)
    assert tg._tg_download_file("documents/ok.pdf") == payload


# ── 4. latency_metrics ───────────────────────────────────────────────────────

def test_percentile_nearest_rank():
    from proxy.latency_metrics import percentile
    assert percentile([], 50) is None
    vals = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]
    assert percentile(vals, 50) == 500
    assert percentile(vals, 95) == 1000
    assert percentile([5], 95) == 5


def test_llm_latency_slices():
    from proxy.latency_metrics import llm_latency
    from proxy.usage_by_key import ensure_schema as _uk_schema
    _uk_schema()
    _query("DELETE FROM usage_key_calls WHERE dept LIKE 'n823t%'")
    _query("INSERT INTO usage_key_calls (key_mask, provider, dept, ok, duration_ms) "
           "VALUES ('m', 'provA', 'n823t1', 1, 100), "
           "('m', 'provA', 'n823t1', 1, 900), "
           "('m', 'provB', 'n823t2', 1, 500), "
           "('m', 'provB', 'n823t2', 0, 50)", ())
    res = llm_latency(1)
    # total — окно общее с другими тестами процесса (>=3): изолируем
    # по срезам уникального dept (n823t*), а не по глобальному total
    d1 = [r for r in res["by_dept"] if r["name"] == "n823t1"][0]
    assert d1["n"] == 2 and d1["p50_ms"] == 100 and d1["p95_ms"] == 900
    d2 = [r for r in res["by_dept"] if r["name"] == "n823t2"][0]
    assert d2["n"] == 1 and d2["p50_ms"] == 500  # отказ ok=0 в латентность не попадает
    pa = [r for r in res["by_provider"] if r["name"] == "provA"][0]
    assert pa["n"] == 2
    assert res["total"] >= 3
    _query("DELETE FROM usage_key_calls WHERE dept LIKE 'n823t%'")


def test_ingress_stats_and_dead_letter(tmp_path):
    from proxy.latency_metrics import ingress_stats
    qdir = tmp_path / "ingress_queue"
    qdir.mkdir()
    now = time.time()
    evs = [
        {"event_id": "e1", "state": "PENDING", "created_at": now - 3700,
         "payload": {}, "attempts": 0, "next_attempt_at": 0, "updated_at": now},
        {"event_id": "e2", "state": "DONE", "created_at": now - 100,
         "finished_at": now - 99.5, "payload": {}, "attempts": 0,
         "next_attempt_at": 0, "updated_at": now},
        {"event_id": "e3", "state": "DONE", "created_at": now - 10,
         "finished_at": now - 9.6, "payload": {}, "attempts": 0,
         "next_attempt_at": 0, "updated_at": now},
    ]
    for ev in evs:
        (qdir / f"{ev['event_id']}.json").write_text(
            json.dumps(ev), encoding="utf-8")
    with open(qdir / "dead_letter.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now - 60, "event_id": "e0", "source": "webhook",
                            "attempts": 5, "last_error": "boom", "payload": {}}) + "\n")
        f.write(json.dumps({"ts": now - 200000, "event_id": "e-1",
                            "source": "webhook", "attempts": 5,
                            "last_error": "old", "payload": {}}) + "\n")
    os.environ["DATABASE_PATH"] = str(tmp_path)
    try:
        st = ingress_stats(1)
        assert st["queued"].get("PENDING") == 1
        assert st["oldest_pending_age_sec"] is not None and st["oldest_pending_age_sec"] > 3600
        assert st["done_window"]["n"] == 2
        # nearest-rank p50 из [400, 500] = 400; p95 = 500
        assert st["done_window"]["p50_ms"] == 400
        assert st["done_window"]["p95_ms"] == 500
        assert st["dead_letter_window"] == 1 and st["dead_letter_total"] == 2
    finally:
        os.environ["DATABASE_PATH"] = "/tmp/fosved-n823-test"


def test_night_block_mentions_unanswered():
    from proxy.latency_metrics import night_block
    os.environ["DATABASE_PATH"] = "/tmp/fosved-n823-test"
    text = night_block()
    assert text.startswith("⏱") or "Latency" in text
    # пустой стенд — честная строка, не исключение
    assert "вызовов нет" in text or "LLM-вызовов" in text or "очередь" in text


def test_latency_endpoint_alive(monkeypatch):
    # в полном прогоне другой тест мог сменить API_SECRET после импорта core:
    # фиксируем модульную переменную на значение этого модуля (гвард читает её)
    import proxy.core as core_mod
    monkeypatch.setattr(core_mod, "API_SECRET", "test-secret-823", raising=True)
    client = app.test_client()
    resp = client.get("/api/latency-metrics",
                      headers={"Authorization": "Bearer test-secret-823"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "ok"
    assert "llm" in body and "ingress" in body


def test_call_python_whitelist_has_latency_metrics():
    sys.path.insert(0, str(REPO_ROOT))
    import importlib
    rt = importlib.import_module("proxy.routes_tail")
    assert "latency_metrics" in rt.CALL_PYTHON_ALLOWED
    assert "night_block" in rt.CALL_PYTHON_ALLOWED["latency_metrics"]


def test_app_mlog_has_latency_line_slot():
    text = (REPO_ROOT / "app.mlog").read_text(encoding="utf-8")
    assert "pattern NightLatencyLine()" in text
    assert 'call_python("latency_metrics", "night_block", "[]")' in text
    assert 'OutboxPut("latency", NightLatencyLine())' in text


# ── 5. doctor: exit-коды по tmp-стендам ──────────────────────────────────────

def _run_doctor(env_extra, cwd=None):
    env = dict(os.environ)
    env.update(env_extra)
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "doctor.py")],
                          capture_output=True, text=True, timeout=120,
                          env=env, cwd=cwd)
    return proc


def test_doctor_no_db_is_crit():
    proc = _run_doctor({"DATABASE_PATH": "/tmp/fosved-n823-doctor-empty"})
    assert proc.returncode == 2, proc.stdout
    assert "CRIT" in proc.stdout


def test_doctor_healthy_standalone_ok():
    data = "/tmp/fosved-n823-doctor-ok"
    os.makedirs(data, exist_ok=True)
    con = sqlite3.connect(os.path.join(data, "fosved.db"))
    con.execute("CREATE TABLE IF NOT EXISTS t(x)")
    con.commit()
    con.close()
    proc = _run_doctor({"DATABASE_PATH": data})
    assert proc.returncode == 0, proc.stdout
    assert "OK" in proc.stdout and "quick_check ok" in proc.stdout


def test_doctor_queue_overflow_is_crit():
    data = "/tmp/fosved-n823-doctor-queue"
    qdir = os.path.join(data, "ingress_queue")
    os.makedirs(qdir, exist_ok=True)
    con = sqlite3.connect(os.path.join(data, "fosved.db"))
    con.close()
    now = time.time()
    for i in range(60):  # > DOCTOR_QUEUE_CRIT (50)
        ev = {"event_id": f"q{i}", "state": "PENDING", "created_at": now,
              "payload": {}, "attempts": 0, "next_attempt_at": 0,
              "updated_at": now}
        with open(os.path.join(qdir, f"q{i}.json"), "w") as f:
            json.dump(ev, f)
    proc = _run_doctor({"DATABASE_PATH": data})
    assert proc.returncode == 2, proc.stdout
    assert "не справляется" in proc.stdout


def _test_cleanup_guard():
    _cleanup_audit()
    os.environ["DATABASE_PATH"] = "/tmp/fosved-n823-test"

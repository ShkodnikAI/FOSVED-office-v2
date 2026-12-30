#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""INFO-PIPELINE-1 (наряд #860, волна 2: A.3 + A.5 + A.6-локально) —
строки исходов сбора в журнале прогонов и доставка дайджестов.

Чек-лист наряда (волна 2): юнит-тесты записи/resume/секрет-гейта;
интеграционный тест «скан профиля → строки в events.jsonl → result.json
собирает overall»; интеграционный «профиль → бриф»; дубли гасятся
(ровно одно сообщение: пометка reported_items только после успешной
отправки — образец №597/волн notified #858); пустой прогон (empty) в
дайджест не попадает, но строка в журнале остаётся; approved:false не
доставляются и в расписание не встают (негатив-кейс A.6 п.4); формат
записей run_journal не меняется (schema_version), ночное поведение
фаз не задето (гварды).

Запуск: python -m pytest tests/test_n860_collect_journal.py -v
"""
import importlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('TELEGRAM_BOT_TOKEN', 'test-bot-token')
os.environ.setdefault('OWNER_TELEGRAM_ID', '555000')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n860-journal')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')

from proxy import collect_sources as cs  # noqa: E402
from proxy import collect_pipeline as cp  # noqa: E402
from proxy import run_journal as rj  # noqa: E402
from proxy import reported as rpt  # noqa: E402
from proxy.core import _query, app  # noqa: E402
import llm_proxy  # noqa: E402,F401 — регистрация роутов
import proxy.routes_sched as rs  # noqa: E402


VALID_ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Feed</title>
  <entry><title>Один</title><link href="https://j.example/1"/>
    <published>2026-12-30T00:00:00Z</published><summary>s1</summary></entry>
</feed>"""


class _Resp:
    def __init__(self, payload, code=200):
        self._payload = payload
        self.status_code = code
        self.text = (payload if isinstance(payload, str)
                     else json.dumps(payload, ensure_ascii=False))

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._payload, (dict, list)):
            return self._payload
        raise ValueError("not json")


def _fake_http(monkeypatch, url_map, calls=None):
    """url_map: {prefix: payload_str | (payload_str, http_code)}."""
    def fake_get(url, headers=None, timeout=None):
        if calls is not None:
            calls.append(url)
        key = next((k for k in url_map if url.startswith(k)), None)
        if key is None:
            raise RuntimeError(f"unexpected url {url}")
        v = url_map[key]
        payload, code = v if isinstance(v, tuple) else (v, 200)
        return _Resp(payload, code=code)
    monkeypatch.setattr(cs.http_requests, "get", fake_get)


def _prof(pid="lz-default", approved=True, sources=None, cap=10):
    return {"profile_id": pid, "dept": "lz", "schedule": "every_4h",
            "output": "brief_line", "cap_per_digest": cap,
            "approved": approved, "sources": sources or []}


def _rss_src(sid, url, approved=True):
    return {"source_id": sid, "kind": "rss", "url": url,
            "max_items": 8, "approved": approved}


@pytest.fixture()
def jdb(monkeypatch):
    """Изолированный каталог журнала на тест (runs/ не смешиваются)."""
    import tempfile
    d = tempfile.mkdtemp(prefix="fosved-n860w2-")
    monkeypatch.setenv("DATABASE_PATH", d)
    yield Path(d)
    for root, _dirs, files in os.walk(d, topdown=False):
        for f in files:
            os.remove(os.path.join(root, f))
        os.rmdir(root)


# ── A.3: строки collect в журнале ─────────────────────────────────────────

def test_scan_profile_writes_collect_rows_and_result_overall(jdb, monkeypatch):
    """Интеграция наряда: скан профиля → строки в events.jsonl → result.json
    собирает overall; формат записи run_journal не меняется
    (schema_version, ключи события прежние)."""
    _fake_http(monkeypatch, {
        "https://ok.example/rss": VALID_ATOM,
        "https://bad.example/rss": ("{}", 500)})
    prof = _prof(sources=[_rss_src("r-ok", "https://ok.example/rss"),
                          _rss_src("r-bad", "https://bad.example/rss")])
    res = cp.collect_profile_run(prof)
    assert res["run_id"]
    events = [e for e in rj.read_events(rj._minsk_day(0))
              if e["run_id"] == res["run_id"]]
    collect = [e for e in events if e["event"] == "collect"]
    assert len(collect) == 2
    for ev in collect:
        assert ev["schema_version"] == rj.SCHEMA_VERSION
        assert set(ev) == {"schema_version", "ts", "run_id", "event",
                           "agent", "path", "status", "attempt", "detail"}
        assert ev["path"].startswith("lz-default/")
        assert ev["detail"]["items_count"] == len(
            next(r for r in res["per_source"]
                 if r["source_id"] == ev["path"].split("/", 1)[1])["items"])
        assert {"reason", "http_status", "items_count", "duration_s",
                "warnings", "completeness"} <= set(ev["detail"])
    by_path = {e["path"]: e for e in collect}
    assert by_path["lz-default/r-ok"]["status"] == "ok"
    assert by_path["lz-default/r-ok"]["detail"]["completeness"] == 1.0
    assert by_path["lz-default/r-bad"]["status"] == "error"
    assert by_path["lz-default/r-bad"]["detail"]["completeness"] is None
    assert cp.WARN_COMPLETENESS in by_path["lz-default/r-bad"]["detail"]["warnings"]
    # result.json собирает overall по источникам
    result = rj.read_result(rj._minsk_day(0))
    run = next(r for r in result["runs"] if r["run_id"] == res["run_id"])
    tasks = {t["task"]: t for t in run["tasks"]}
    assert tasks["lz-default/r-ok"]["status"] == "ok"
    assert tasks["lz-default/r-bad"]["status"] == "failed"
    assert "500" in tasks["lz-default/r-bad"]["reason"] or "HTTP" in tasks["lz-default/r-bad"]["reason"]
    assert run["overall"] == "partial"


def test_empty_source_in_journal_not_in_items(jdb, monkeypatch):
    """Пустой прогон источника: строка в журнале остаётся (status=empty,
    задача — ok), элемента в выдаче нет."""
    _fake_http(monkeypatch, {"https://empty.example/rss":
                             '<rss version="2.0"><channel></channel></rss>'})
    prof = _prof(sources=[_rss_src("r-empty", "https://empty.example/rss")])
    res = cp.collect_profile_run(prof)
    assert res["items"] == []
    events = rj.read_events_for_run(res["run_id"])
    ev = next(e for e in events if e["event"] == "collect")
    assert ev["status"] == "empty"
    assert ev["detail"]["items_count"] == 0
    result = rj.read_result(rj._minsk_day(0))
    run = next(r for r in result["runs"] if r["run_id"] == res["run_id"])
    assert run["tasks"][0]["status"] == "ok" and run["overall"] == "ok"


def test_secret_gate_masks_text_keeps_counts(jdb, monkeypatch):
    """Секрет-гейт перед записью (тот же гейт, что #858 A.1): текст ошибки
    с credential-паттерном не попадает в журнал — reason=secret_in_report,
    warnings пусты, счётчик элементов остаётся честным."""
    def fake_get(url, headers=None, timeout=None):
        raise RuntimeError("upstream https://x/?api_key=supersecretVALUE123 boom")
    monkeypatch.setattr(cs.http_requests, "get", fake_get)
    prof = _prof(sources=[_rss_src("r-sec", "https://sec.example/rss")])
    res = cp.collect_profile_run(prof)
    ev = next(e for e in rj.read_events_for_run(res["run_id"])
              if e["event"] == "collect")
    assert ev["status"] == "error"
    assert ev["detail"]["reason"] == cp.REASON_SECRET
    assert ev["detail"]["warnings"] == []
    assert "supersecretVALUE123" not in json.dumps(ev, ensure_ascii=False)


def test_resume_skips_ok_sources_within_run(jdb, monkeypatch):
    """Resume: повторный прогон с тем же run_id пропускает источники со
    status=ok — сеть не дёргается, строка журнала не дублируется;
    упавший источник собирается заново."""
    calls = []
    _fake_http(monkeypatch, {
        "https://ok.example/rss": VALID_ATOM,
        "https://bad.example/rss": ("{}", 500)}, calls=calls)
    prof = _prof(sources=[_rss_src("r-ok", "https://ok.example/rss"),
                          _rss_src("r-bad", "https://bad.example/rss")])
    first = cp.collect_profile_run(prof)
    n_ok_urls_first = calls.count("https://ok.example/rss")
    second = cp.collect_profile_run(prof)
    assert second["run_id"] == first["run_id"], "повтор в gap — тот же прогон"
    assert calls.count("https://ok.example/rss") == n_ok_urls_first, \
        "ok-источник не пересобирается (сеть не дёргается)"
    by_id = {r["source_id"]: r for r in second["per_source"]}
    assert by_id["r-ok"]["status"] == "skipped" and by_id["r-ok"]["resumed"]
    assert by_id["r-bad"]["status"] == "error"  # упавший — заново
    # строка журнала по r-ok в этом прогоне ровно одна (не дублируется)
    rows = [e for e in rj.read_events_for_run(first["run_id"])
            if e["event"] == "collect" and e["path"] == "lz-default/r-ok"]
    assert len(rows) == 1


def test_derive_tasks_night_phases_unchanged():
    """Гвард: ночные фазы группируются по agent как раньше (попытки/HTTP),
    collect-строки группируются по path и не смешиваются с фазами."""
    evs = [
        {"run_id": "r1", "event": "phase", "agent": "backup", "path": "/cron/backup",
         "status": 200, "ts": "t1", "detail": {}},
        {"run_id": "r1", "event": "collect", "agent": "collect:lz", "path": "lz/r1",
         "status": "ok", "ts": "t2", "detail": {"reason": ""}},
        {"run_id": "r1", "event": "collect", "agent": "collect:lz", "path": "lz/r2",
         "status": "blocked", "ts": "t3", "detail": {"reason": "источник запретил доступ"}},
        {"run_id": "r1", "event": "collect", "agent": "collect:lz", "path": "lz/r3",
         "status": "empty", "ts": "t4", "detail": {"reason": ""}},
    ]
    tasks = {t["task"]: t for t in rj._derive_tasks(evs, "r1")}
    assert tasks["backup"]["status"] == "ok" and tasks["backup"]["attempts"] == 1
    assert tasks["lz/r1"]["status"] == "ok"
    assert tasks["lz/r2"]["status"] == "failed" and "запретил" in tasks["lz/r2"]["reason"]
    assert tasks["lz/r3"]["status"] == "ok"  # empty — честный ответ, не сбой
    assert rj._overall(list(tasks.values())) == "partial"


# ── A.5: доставка дайджестов ──────────────────────────────────────────────

@pytest.fixture()
def reported_clean():
    _query(rpt.DDL)
    _query("DELETE FROM reported_items WHERE channel=?", (cp.CHANNEL,))
    yield
    _query("DELETE FROM reported_items WHERE channel=?", (cp.CHANNEL,))


def test_digest_one_block_per_profile_cap_and_cross_dedup(monkeypatch, reported_clean):
    """Один блок на профиль; дубли между профилями гасятся; объём ≤
    cap_per_digest; элементы дословно с URL."""
    feed2 = VALID_ATOM.replace("https://j.example/1", "https://j.example/2")
    dup = VALID_ATOM.replace("https://j.example/1", "https://j.example/1")
    _fake_http(monkeypatch, {"https://f1.example/": VALID_ATOM,
                             "https://f2.example/": feed2,
                             "https://f3.example/": dup})
    profiles = [
        _prof("p1", cap=1, sources=[_rss_src("a", "https://f1.example/rss")]),
        _prof("p2", sources=[_rss_src("b", "https://f2.example/rss"),
                             _rss_src("c", "https://f3.example/rss")]),
    ]
    text, keys, total = cp.collect_digest_blocks(profiles)
    assert text.count("🔎 Сбор ") == 2, "ровно один блок на профиль"
    assert total == 2, "дубль p1-элемента в p2 погашен (cap=1 на p1)"
    assert len(keys) == total
    assert "- [a] Один" in text and "https://j.example/1" in text


def test_digest_empty_and_unapproved_not_delivered(monkeypatch, reported_clean):
    """Пустой прогон (empty) блок не создаёт; approved:false не
    доставляется (действие владельца #1) — негатив-кейс A.6 п.4."""
    _fake_http(monkeypatch, {"https://empty.example/":
                             '<rss version="2.0"><channel></channel></rss>',
                             "https://full.example/": VALID_ATOM})
    profiles = [
        _prof("p-empty", sources=[_rss_src("e", "https://empty.example/rss")]),
        _prof("p-unapproved", approved=False,
              sources=[_rss_src("u", "https://full.example/rss")]),
    ]
    text, keys, total = cp.collect_digest_blocks(profiles)
    assert text == "" and keys == [] and total == 0


def test_digest_no_repeat_after_mark(monkeypatch, reported_clean):
    """Дубли ответов гасятся: пометка reported_items (после успешной
    отправки) — второй слот те же элементы не возвращает; сбой отправки
    (без пометки) — элемент уходит в следующий слот."""
    _fake_http(monkeypatch, {"https://f.example/": VALID_ATOM})
    profiles = [_prof(sources=[_rss_src("a", "https://f.example/rss")])]
    _t1, keys, _n = cp.collect_digest_blocks(profiles)
    assert keys
    # сбой отправки: без пометки — элемент всё ещё «не сообщено»
    _t2, keys2, _n2 = cp.collect_digest_blocks(profiles)
    assert keys2 == keys
    rpt.mark_many(cp.CHANNEL, keys)  # = успешная отправка вызывающей стороны
    text3, keys3, n3 = cp.collect_digest_blocks(profiles)
    assert text3 == "" and keys3 == [] and n3 == 0, "повторной доставки нет"


# ── A.5: интеграция «профиль → бриф / вечерняя сводка» ────────────────────

@pytest.fixture()
def brief_isolated():
    _query(rpt.DDL)
    _query("DELETE FROM reported_items WHERE channel IN (?, 'brief_events')",
           (cp.CHANNEL,))
    _query("DELETE FROM audit_log WHERE action='scheduler_morning_brief'")
    _query("DELETE FROM dialog_history WHERE dept='yana' AND role='assistant' "
           "AND content LIKE '%сбор p-brief%'")
    yield
    _query("DELETE FROM reported_items WHERE channel IN (?, 'brief_events')",
           (cp.CHANNEL,))
    _query("DELETE FROM audit_log WHERE action='scheduler_morning_brief'")


def _approved_registry(monkeypatch):
    reg = [_prof("p-brief", sources=[_rss_src("a", "https://f.example/rss")])]
    monkeypatch.setattr(cs, "load_registry", lambda path=None: list(reg))
    _fake_http(monkeypatch, {"https://f.example/": VALID_ATOM})
    return reg


def test_brief_contains_collect_block_and_marks_reported(monkeypatch, brief_isolated):
    """Интеграция «профиль → бриф»: блок дословно в тексте, пометка в
    реестре сообщённого — после успешной отправки; повторный бриф те же
    элементы не повторяет (дубли гасятся)."""
    _approved_registry(monkeypatch)
    monkeypatch.setattr(rs, "call_llm", lambda dept, messages: {
        "reply": "*Утренний отчёт*\n3. 🏢 Офис работает.",
        "provider": "mock", "tokens_in": 0, "tokens_out": 0})
    sent = {}
    monkeypatch.setattr(rs, "_tg_send_formatted",
                        lambda chat_id, text, dept=None: sent.setdefault("text", text) or 42)
    client = app.test_client()
    r1 = client.post("/scheduler/morning-brief", json={"owner_id": "555000"})
    assert r1.status_code == 200, r1.get_data(as_text=True)
    assert "🔎 Сбор p-brief (lz)" in sent["text"], sent["text"][-600:]
    assert "https://j.example/1" in sent["text"]
    assert rpt.is_reported(cp.CHANNEL, "repo:j/j") or \
        rpt.is_reported(cp.CHANNEL, rpt.norm_news_key(url="https://j.example/1")), \
        "пометка «сообщено» стоит после успешной отправки"
    # повторный бриф (обход BRIEF-1 dedup чисткой audit_log) — дубли не возвращаются
    _query("DELETE FROM audit_log WHERE action='scheduler_morning_brief'")
    sent2 = {}
    monkeypatch.setattr(rs, "_tg_send_formatted",
                        lambda chat_id, text, dept=None: sent2.setdefault("text", text) or 42)
    r2 = client.post("/scheduler/morning-brief", json={"owner_id": "555000"})
    assert r2.status_code == 200
    assert sent2.get("text") is not None, "второй бриф отправлен (BRIEF-1 обойдён)"
    assert "Сбор p-brief" not in sent2["text"], "дубль блока погашен"


def test_brief_without_success_marks_not_reported(monkeypatch, brief_isolated):
    """Сбой отправки = «не сообщено»: пометка в реестре не ставится
    (№597: запись только после успешной отправки)."""
    _approved_registry(monkeypatch)
    monkeypatch.setattr(rs, "call_llm", lambda dept, messages: {
        "reply": "отчёт", "provider": "mock", "tokens_in": 0, "tokens_out": 0})
    monkeypatch.setattr(rs, "_tg_send_formatted",
                        lambda chat_id, text, dept=None: None)  # сбой отправки
    client = app.test_client()
    r = client.post("/scheduler/morning-brief", json={"owner_id": "555000"})
    assert r.status_code == 200
    rows = _query("SELECT COUNT(*) AS c FROM reported_items WHERE channel=?",
                  (cp.CHANNEL,), fetch=True)
    assert rows[0]["c"] == 0, "сбой отправки — «не сообщено»"


def test_evening_summary_collect_block_and_dedup(monkeypatch, brief_isolated):
    """Вечерняя сводка: утром отправленное (в реестре) повторно не уходит;
    новый элемент — уходит одним блоком."""
    import proxy.core as core
    _approved_registry(monkeypatch)
    monkeypatch.setattr(rs, "call_llm", lambda dept, messages: {
        "reply": "Вечерний итог.", "provider": "mock",
        "tokens_in": 0, "tokens_out": 0})
    monkeypatch.setattr(core, "TELEGRAM_ARCHIVE_CHANNEL_ID", "")
    sent = {}
    monkeypatch.setattr(rs, "_tg_send_message",
                        lambda chat_id, text, **kw: sent.setdefault("text", text) or 7)
    client = app.test_client()
    r1 = client.post("/scheduler/evening-summary", json={"owner_id": "555000"})
    assert r1.status_code == 200, r1.get_data(as_text=True)
    assert "🔎 Сбор p-brief (lz)" in sent["text"], sent["text"][-600:]
    sent.clear()
    r2 = client.post("/scheduler/evening-summary", json={"owner_id": "555000"})
    assert r2.status_code == 200
    assert "Сбор p-brief" not in sent["text"], "дубль вечером погашен"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

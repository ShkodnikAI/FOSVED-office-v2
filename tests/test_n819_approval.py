#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #819 APPROVAL-1: tamper-proof approval-слой поверх Guardian.

Гварды:
- A.1 payload_hash: SHA-256 canonical JSON — порядок ключей не влияет;
- A.2 risk-классификация: high-ключи из тела #819 (delete/pay/revoke/shell/
  exec/modify_config…), low (read/search/draft/analyze…) — D3: стартовый
  список из тела наряда, расширение — только словом владельца;
- A.3 DoD (tamper): подмена параметра ПОСЛЕ одобрения отклоняется по
  payload_hash;
- A.4 DoD (поток): high-risk с одобрением и верным payload исполняется
  ровно один раз (single-use consume), повтор — deny;
- A.5 expired → auto-deny (TTL 30 мин даже при approve владельца);
- A.6 DoD: высокорисковое действие БЕЗ approval не исполняется (verdict deny,
  approval запрошен); low-risk живёт без одобрений («иначе офис встанет»);
- A.7 слои не обходят друг друга (п.5): в call_python-мосте Guardian-допуск
  стоит РАНЬШЕ approval-гварда; approval сам Guardian не дублирует; отказ
  approval — HTTP 428 с аудит-записью;
- A.8 answer_approval: unknown → ошибка; deny → DENIED; double → already;
  INSERT несёт TTL 30 минут;
- A.9 доставка: прод без ephemeral (10.2) — fallback в личку владельца
  (аудит канала), сетевых вызовов с фейк-токеном нет;
- A.10 mlog-ветка callback (app.mlog WebhookBody): approval:<id>:approve|deny
  — гвард владельца (redact-сравнение, не сырой ct_eq), решение уходит в
  Python /admin/approval/answer, шлюз недоступен — честное сообщение.
"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("API_SECRET", "test-secret-123")
os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "tg-wh-secret")
os.environ.setdefault("OWNER_TELEGRAM_ID", "777000777")
os.environ.setdefault("ZAI_API_KEY", "fake-key")
os.environ.setdefault("INTERNAL_API_TOKEN", "tok-n819-test-12345678")

from proxy import approval  # noqa: E402


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    """Изолированная БД approval-слоя (конвенция test_n821 a5).

    monkeypatch по core.DB_PATH/DB_FILE — БЕЗ importlib.reload: в полном
    прогоне env DATABASE_PATH к моменту теста перетёрт поздними модулями
    коллекции, и reload(core) из env уводил core на ЧУЖУЮ базу навсегда
    (прод 18.12: night_lock «рёбра фазы 3 не закоммичены»). _db() читает
    глобал core.DB_FILE на вызове — monkeypatch достаточно.
    """
    from proxy import core
    db_dir = tmp_path / "db"
    db_dir.mkdir(parents=True, exist_ok=True)  # core._db() каталог не создаёт
    monkeypatch.setattr(core, "DB_PATH", str(db_dir))
    monkeypatch.setattr(core, "DB_FILE", str(db_dir / "fosved.db"))
    core.init_db()
    yield core


# ── A.1: canonical payload_hash ────────────────────────────────────────────

def test_a1_payload_hash_canonical_json(tmp_db):
    h1 = approval.payload_hash({"file": "x.txt", "mode": "single"})
    h2 = approval.payload_hash({"mode": "single", "file": "x.txt"})
    assert h1 == h2, "порядок ключей не влияет (canonical JSON)"
    assert h1 != approval.payload_hash({"file": "y.txt", "mode": "single"})
    assert len(h1) == 64 and isinstance(h1, str)


# ── A.2: risk-классификация (стартовый список #819) ────────────────────────

def test_a2_classify_high_and_low():
    for kw_perm in ("delete", "drop", "pay", "revoke", "shell", "exec",
                    "modify_config", "grant", "chmod", "unlock"):
        assert approval.classify(f"py_db_{kw_perm}_rows") == "high", kw_perm
    assert approval.classify("py_shop_read_status") == "low"
    assert approval.classify("py_lz_search_scan") == "low"
    # ключ payload с high-именем тоже поднимает риск
    assert approval.classify("py_files_touch", {"write_file": "x"}) == "high"
    assert approval.classify("py_files_touch", {"output_path": "x"}) == "low"


# ── A.3/A.4: полный поток — tamper и single-use ────────────────────────────

def test_a3_tampered_payload_rejected_after_approval(tmp_db, monkeypatch):
    monkeypatch.setattr(approval, "_tg_send_message", lambda *a, **k: None)
    payload = {"path": "data/reports/q4.csv", "op": "delete"}
    req = approval.request_approval("dev", "py_files_delete", payload, chat_id="777")
    aid = req["approval_id"]
    res = approval.answer_approval(aid, "approve", message_id=42)
    assert res["verdict"] == "allow", res
    # подмена параметра ПОСЛЕ одобрения — DoD наряда
    tampered = {"path": "data/", "op": "delete"}
    v = approval.verify(aid, tampered)
    assert v["verdict"] == "deny" and "payload_hash mismatch" in v["reason"], v
    # верный payload проходит, но ровно один раз (single-use consume)
    ok = approval.verify(aid, payload)
    assert ok["verdict"] == "allow", ok
    again = approval.verify(aid, payload)
    assert again["verdict"] == "deny" and "single-use" in again["reason"]


def test_a4_enforce_payload_high_without_approval_not_executed(tmp_db, monkeypatch):
    monkeypatch.setattr(approval, "_tg_send_message", lambda *a, **k: None)
    # high-risk без approval: действие не исполняется, approval запрошен
    res = approval.enforce_payload("dev", "py_db_delete_rows",
                                   {"args": ["all"], "kwargs": {}})
    assert res["verdict"] == "deny", res
    assert "approval requested" in res["reason"] and res["approval_id"]
    # владелец одобряет запрошенный approval, мост повторяет вызов с
    # __approval_id; hash фиксировался от РАБОЧИХ параметров (request-вызов
    # был без служебного ключа) — сверка по рабочим параметрам
    assert approval.answer_approval(res["approval_id"], "approve")["verdict"] == "allow"
    res2 = approval.enforce_payload("dev", "py_db_delete_rows",
                                    {"args": ["all"], "kwargs": {},
                                     "__approval_id": res["approval_id"]})
    assert res2["verdict"] == "allow", res2
    # low-risk живёт без одобрений — офис не встаёт
    low = approval.enforce_payload("lz", "py_lz_search_scan", {"args": ["news"]})
    assert low["verdict"] == "allow" and "low-risk" in low["reason"]


def test_a5_expired_auto_deny_even_after_owner_approve(tmp_db, monkeypatch):
    monkeypatch.setattr(approval, "_tg_send_message", lambda *a, **k: None)
    payload = {"cmd": "rm -rf /tmp/build"}
    req = approval.request_approval("dev", "py_os_system", payload, chat_id="777")
    # время уходит вперёд за TTL: expires_at уже в прошлом
    from contextlib import closing
    from proxy.core import _db
    with closing(_db()) as conn, conn:
        conn.execute("UPDATE approvals SET expires_at = datetime('now', '-1 minute') WHERE approval_id = ?",
                     [req["approval_id"]])
    res = approval.answer_approval(req["approval_id"], "approve")
    assert res["verdict"] == "deny" and "expired" in res["note"], res
    v = approval.verify(req["approval_id"], payload)
    assert v["verdict"] == "deny", v
    # INSERT несёт TTL 30 минут (статика потока)
    import inspect
    src = inspect.getsource(approval.request_approval)
    assert "datetime('now', '+30 minutes')" in src


def test_a6_answer_approval_states(tmp_db, monkeypatch):
    monkeypatch.setattr(approval, "_tg_send_message", lambda *a, **k: None)
    assert not approval.answer_approval("no-such-id", "approve")["ok"]
    payload = {"x": 1}
    req = approval.request_approval("dev", "py_files_rm_", payload, chat_id="777")
    # не-PENDING повтор
    approval.answer_approval(req["approval_id"], "approve")
    dup = approval.answer_approval(req["approval_id"], "approve")
    assert not dup["ok"] and "already APPROVED" in dup["error"]
    # deny-ветка отдельной записи
    req2 = approval.request_approval("dev", "py_files_rm_", {"x": 2}, chat_id="777")
    assert approval.answer_approval(req2["approval_id"], "deny")["verdict"] == "deny"
    assert approval.verify(req2["approval_id"], {"x": 2})["verdict"] == "deny"
    # неизвестное решение — ошибка
    req3 = approval.request_approval("dev", "py_files_rm_", {"x": 3}, chat_id="777")
    assert not approval.answer_approval(req3["approval_id"], "maybe")["ok"]


# ── A.7: слои не обходят друг друга (п.5 наряда) ───────────────────────────

def test_a7_guardian_checked_before_approval_in_call_python_bridge():
    tail = open(os.path.join(ROOT, "proxy", "routes_tail.py"), encoding="utf-8").read()
    call_pos = tail.index('route("/call-python' ) if 'route("/call-python' in tail else tail.index("call_python")
    # функция call-python: guardian enforce раньше approval enforce_payload
    guardian_pos = tail.index("from proxy.guardian import enforce", call_pos)
    approval_pos = tail.index("from proxy.approval import enforce_payload", call_pos)
    assert guardian_pos < approval_pos, (
        "Guardian-допуск должен стоять раньше approval-гварда (слои не обходят)")
    assert "call_python_approval_denied" in tail, "отказ approval — с аудит-записью"
    assert "428" in tail[approval_pos:approval_pos + 1200], "approval-отказ — HTTP 428"
    # approval не дублирует Guardian (не зовёт enforce/check Guardian)
    ap_src = open(os.path.join(ROOT, "proxy", "approval.py"), encoding="utf-8").read()
    assert "guardian.enforce" not in ap_src and "guardian.check" not in ap_src


# ── A.9: доставка — fallback при проде без ephemeral (10.2) ────────────────

def test_a9_delivery_falls_back_to_private_without_ephemeral(tmp_db, monkeypatch):
    sent = {}
    monkeypatch.setattr(approval, "_tg_api_call", lambda method, payload: {"ok": False})
    monkeypatch.setattr(approval, "_tg_send_message",
                        lambda chat, text, **k: sent.update({"chat": chat, "kb": k.get("reply_markup")}))
    req = approval.request_approval("dev", "py_db_drop_table", {"table": "x"}, chat_id="777")
    assert req["channel"] == "fallback_private", req
    assert sent["chat"] == "777"
    kb = sent["kb"]["inline_keyboard"][0]
    assert kb[0]["callback_data"] == f"approval:{req['approval_id']}:approve"
    assert kb[1]["callback_data"] == f"approval:{req['approval_id']}:deny"


def test_a9b_ephemeral_channel_used_when_supported(tmp_db, monkeypatch):
    monkeypatch.setattr(approval, "_tg_api_call", lambda method, payload: {"ok": True})
    sent = {}
    monkeypatch.setattr(approval, "_tg_send_message", lambda *a, **k: sent.update({"called": True}))
    req = approval.request_approval("dev", "py_db_drop_table", {"table": "x"}, chat_id="777")
    assert req["channel"] == "ephemeral", req
    assert "called" not in sent, "при живом ephemeral fallback не зовётся"


# ── A.10: mlog-ветка callback (app.mlog WebhookBody) ──────────────────────

def test_a10_mlog_callback_branch_owner_guarded():
    """app.mlog: approval:<id>:approve|deny — гвард владельца ДО Python-вызова
    (redact-сравнение, идиома №327), решение — /admin/approval/answer."""
    src = open(os.path.join(ROOT, "app.mlog"), encoding="utf-8").read()
    m = src.find('starts_with(cb_data, "approval:")')
    assert m != -1, "callback-ветка approval: не найдена в app.mlog"
    block = src[m:m + 2600]
    # гвард владельца: только владелец решает — redact-сравнение (не сырой ==)
    assert 'redact(to_string(json_get(data, "callback_query.from.id", "0")), "all")' in block
    assert "OWNER_TELEGRAM_ID" in block, "гвард владельца отсутствует"
    assert '!= redact(env(' in block, "сравнение должно быть redact-хэш (идиома №327)"
    # решение уходит в Python approval-гейт
    assert "/admin/approval/answer" in block
    # недоступный шлюз — честное сообщение, не молчание
    assert "шлюз решения недоступен" in block
    # кнопочный Toast через answerCallbackQuery (10.2-метод, мягкий вызов)
    assert "answerCallbackQuery" in block
    # ветка стоит в owner-only callback-секции WebhookBody: после определения
    # cb_data (секция callback_query) и до ветки approve_ нарядов
    cb_pos = src.find('callback_query.data", ""')
    narads_pos = src.find('starts_with(cb_data, "approve_")')
    assert cb_pos != -1 and cb_pos < m, "approval-ветка должна быть после cb_data (секция callback)"
    assert narads_pos != -1 and m < narads_pos, "approval-ветка должна быть до веток нарядов"

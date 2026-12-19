#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #817 TG-RICH-1: Rich Messages + sendRichMessageDraft (Bot API 10.1–10.3).

Гварды:
- A.1 rich-draft ядро: _tg_send_rich_draft — (sent, supported); 404/400-marker
  → supported=False (старый клиент); сеть → supported=True (исход неизвестен);
  луп стартует/гасится, _active_rich_drafts не течёт; финализация — done-draft;
- A.2 пилот Yana (D2) в /ask: rich-луп вместо typing-обхода; фолбэк на
  sendChatAction при unsupported (DoD «деградация без потерь»); прочие
  департаменты — прежний FO-013-путь (границы раскатки);
- A.3 MessageGenerationStopped (10.3): /generation/stopped — стоп draft-лупов
  + отмена активных fan-out групп чата; registry-юнит; короткое замыкание
  fan-out (судья не стартует — бюджет синтеза не дожигается);
- A.4 СТАТИКА mlog: ветка WebhookBody message_generation_stopped →
  /generation/stopped (loopback :4000) + AuditLog; mlog-шлюз /tg-api НЕ
  расширен (sendRichMessageDraft вне белого списка — rich живёт в python);
- A.5 rich-блоки: text/details/quote — контракт payload; неизвестный тип —
  громкий ValueError; send_rich_message: ok → message_id, недоступен →
  фолбэк HTML-сообщением (DoD).

Харнесс — конвенция test_fo013_streaming.py (monkeypatch + flask test_client).
"""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_PATH", "/tmp/fosved-n817-test")

import proxy.telegram as tg  # noqa: E402
import proxy.chain_parallel as cp  # noqa: E402


class _FakeResp:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data if data is not None else {"ok": True, "result": {}}

    def json(self):
        return self._data


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_MLOG = os.path.join(ROOT, "app.mlog")
ROUTES_CORE = os.path.join(ROOT, "proxy", "routes_core.py")


def _app_text():
    with open(APP_MLOG, encoding="utf-8") as f:
        return f.read()


def _rc_text():
    with open(ROUTES_CORE, encoding="utf-8") as f:
        return f.read()


# ── A.1: rich-draft ядро ────────────────────────────────────────────────────
class TestRichDraftCore:
    def test_draft_ok_sent_supported(self, monkeypatch):
        seen = []
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None:
                            seen.append(url) or _FakeResp(200, {"ok": True, "result": {}}))
        sent, supported = tg._tg_send_rich_draft("42", "старт")
        assert (sent, supported) == (True, True)
        assert "sendRichMessageDraft" in seen[0]
        assert "tok-n817" not in seen[0].split("/bot")[0]  # URL не утёк в assertion

    def test_draft_404_unsupported(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None: _FakeResp(404, {"ok": False}))
        assert tg._tg_send_rich_draft("42", "x") == (False, False)

    def test_draft_400_marker_unsupported(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None:
                            _FakeResp(400, {"ok": False, "description": "Method not found"}))
        assert tg._tg_send_rich_draft("42", "x") == (False, False)

    def test_draft_network_supported_unknown(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")

        def boom(*a, **k):
            raise RuntimeError("net down")
        monkeypatch.setattr(tg.http_requests, "post", boom)
        # сеть: исход неизвестен — метод НЕ объявляется неподдержанным
        assert tg._tg_send_rich_draft("42", "x") == (False, True)

    def test_draft_loop_runs_stops_cleans(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None: _FakeResp(200, {"ok": True}))
        stop = tg._send_rich_draft_loop("4242", "ждём", interval=0.05)
        assert stop is not None
        time.sleep(0.2)          # луп жив — несколько draft-обновлений
        assert "4242" in tg._active_rich_drafts
        stop.set()
        deadline = time.time() + 2
        while "4242" in tg._active_rich_drafts and time.time() < deadline:
            time.sleep(0.02)     # поток сам вычищает свою запись (течь = гвард)
        assert "4242" not in tg._active_rich_drafts

    def test_draft_loop_unsupported_returns_none(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None: _FakeResp(404, {"ok": False}))
        assert tg._send_rich_draft_loop("42", "ждём") is None

    def test_finalize_sends_done_then_stops(self, monkeypatch):
        calls = []
        monkeypatch.setattr(tg, "_tg_send_rich_draft",
                            lambda cid, text, done=False: calls.append((cid, text, done)) or (True, True))
        stop = threading.Event()
        tg._rich_draft_finalize("42", stop)
        assert calls == [("42", "Готово.", True)]
        assert stop.is_set()

    def test_stop_rich_drafts_counts(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None: _FakeResp(200, {"ok": True}))
        assert tg.stop_rich_drafts("424242") == 0  # нет лупа
        stop = tg._send_rich_draft_loop("424242", "ждём", interval=0.05)
        assert tg.stop_rich_drafts("424242") == 1  # MessageGenerationStopped
        assert stop.is_set()
        time.sleep(0.1)


# ── A.2: пилот Yana в /ask (DoD: стриминг ≥1 департамента + фолбэк) ──────────
class TestAskYanaPilot:
    def _post_ask(self, c, dept):
        return c.post("/ask", json={"dept": dept, "chat_id": "42",
                                    "messages": [{"role": "user", "content": "q"}]})

    def test_ask_yana_rich_draft_no_typing(self, monkeypatch):
        import llm_proxy
        import proxy.routes_core as _rc
        rich, typing, finalize = [], [], []
        monkeypatch.setattr(_rc, "_send_rich_draft_loop",
                            lambda cid, text: rich.append((cid, text)) or threading.Event())
        monkeypatch.setattr(_rc, "_send_chat_action_loop",
                            lambda cid, action="typing": typing.append(cid) or threading.Event())
        monkeypatch.setattr(_rc, "_rich_draft_finalize",
                            lambda cid, stop: finalize.append(cid))
        monkeypatch.setattr(_rc, "tg_status", lambda *a, **k: True)
        monkeypatch.setattr(_rc, "call_llm",
                            lambda dept, messages, model=None, chat_id=None, tools=None, max_tokens=None:
                            {"reply": "ok", "provider": "p", "model": "m",
                             "tokens_in": 1, "tokens_out": 1})
        c = llm_proxy.app.test_client()
        r = self._post_ask(c, "yana")
        assert r.status_code == 200
        assert len(rich) == 1 and "Yana" in rich[0][1]  # D2: пилот — Yana
        assert typing == []                            # typing-обход замещён
        assert finalize == ["42"]                      # индикатор погашен

    def test_ask_yana_fallback_to_typing(self, monkeypatch):
        import llm_proxy
        import proxy.routes_core as _rc
        rich, typing, finalize = [], [], []
        monkeypatch.setattr(_rc, "_send_rich_draft_loop",
                            lambda cid, text: rich.append(cid) or None)  # unsupported
        monkeypatch.setattr(_rc, "_send_chat_action_loop",
                            lambda cid, action="typing": typing.append(cid) or threading.Event())
        monkeypatch.setattr(_rc, "_rich_draft_finalize",
                            lambda cid, stop: finalize.append(cid))
        monkeypatch.setattr(_rc, "tg_status", lambda *a, **k: True)
        monkeypatch.setattr(_rc, "call_llm",
                            lambda dept, messages, model=None, chat_id=None, tools=None, max_tokens=None:
                            {"reply": "ok", "provider": "p", "model": "m",
                             "tokens_in": 1, "tokens_out": 1})
        c = llm_proxy.app.test_client()
        r = self._post_ask(c, "yana")
        assert r.status_code == 200
        assert rich == ["42"] and len(typing) == 1     # DoD: деградация без потерь
        assert finalize == []                          # черновика не было

    def test_ask_other_dept_unchanged_fo013(self, monkeypatch):
        import llm_proxy
        import proxy.routes_core as _rc
        rich, typing = [], []
        monkeypatch.setattr(_rc, "_send_rich_draft_loop",
                            lambda cid, text: rich.append(cid) or threading.Event())
        monkeypatch.setattr(_rc, "_send_chat_action_loop",
                            lambda cid, action="typing": typing.append(cid) or threading.Event())
        monkeypatch.setattr(_rc, "_rich_draft_finalize", lambda cid, stop: None)
        monkeypatch.setattr(_rc, "tg_status", lambda *a, **k: True)
        monkeypatch.setattr(_rc, "call_llm",
                            lambda dept, messages, model=None, chat_id=None, tools=None, max_tokens=None:
                            {"reply": "ok", "provider": "p", "model": "m",
                             "tokens_in": 1, "tokens_out": 1})
        c = llm_proxy.app.test_client()
        r = self._post_ask(c, "osp")
        assert r.status_code == 200
        assert rich == [] and len(typing) == 1         # прежний FO-013-путь


# ── A.3: MessageGenerationStopped → /generation/stopped ─────────────────────
class TestGenerationStopped:
    def test_registry_cancel_unit(self):
        cp._register_group("g-unit", "42")
        try:
            assert cp._group_cancelled("g-unit") is False
            assert cp._cancel_groups_for_chat("42") == 1
            assert cp._group_cancelled("g-unit") is True
            assert cp._cancel_groups_for_chat("42") == 0  # повтор — уже помечена
        finally:
            cp._unregister_group("g-unit")
        assert cp._group_cancelled("g-unit") is False

    def test_endpoint_stops_drafts_and_cancels_groups(self, monkeypatch):
        import llm_proxy
        audits = []
        monkeypatch.setattr(cp, "_log_audit",
                            lambda action, details, dept=None: audits.append((action, details)))
        ev = threading.Event()
        tg._active_rich_drafts["77"] = {"stop": ev}
        cp._register_group("g-n817", "77")
        try:
            c = llm_proxy.app.test_client()
            r = c.post("/generation/stopped", json={"chat_id": "77"})
            data = r.get_json()
            assert r.status_code == 200 and data["status"] == "ok"
            assert data["drafts_stopped"] == 1 and ev.is_set()
            assert data["fanouts_cancelled"] == 1
            assert cp._group_cancelled("g-n817") is True
            assert audits and audits[0][0] == "generation_stopped"
        finally:
            cp._unregister_group("g-n817")
            tg._active_rich_drafts.pop("77", None)

    def test_endpoint_rejects_empty_chat(self):
        import llm_proxy
        c = llm_proxy.app.test_client()
        assert c.post("/generation/stopped", json={}).status_code == 400

    def test_fanout_cancelled_judge_not_started(self, monkeypatch):
        import llm_proxy
        judge_calls, audits = [], []

        def fake_fanout_once(depts, query, chat_id, group_id, round_no=1, peer_for=None):
            # имитация: MessageGenerationStopped пришёл, пока шаги в полёте
            cp._cancel_groups_for_chat(chat_id)
            return {d: f"ответ {d}" for d in depts}, []

        monkeypatch.setattr(cp, "_fanout_once", fake_fanout_once)
        monkeypatch.setattr(cp, "_judge",
                            lambda *a, **k: judge_calls.append(a) or "суд")
        monkeypatch.setattr(cp, "_audit_step",
                            lambda gid, what, details: audits.append(what))
        c = llm_proxy.app.test_client()
        r = c.post("/chain/fanout", json={"mode": "parallel",
                                          "depts": ["qa", "legal"],
                                          "query": "вопрос", "chat_id": "42"})
        data = r.get_json()
        assert data["status"] == "cancelled"
        assert judge_calls == []                      # бюджет синтеза не дожигается
        assert "chain_fanout_cancelled" in audits
        assert cp._fanout_groups == {}                 # registry вычищен (finally)


# ── A.4: СТАТИКА mlog/гейт-гварды ───────────────────────────────────────────
class TestMlogStatic:
    def test_webhook_generation_stopped_branch(self):
        app = _app_text()
        assert 'message_generation_stopped.chat.id' in app
        assert '/generation/stopped' in app
        assert 'AuditLog("generation_stopped"' in app
        # ветка до owner-check: секция идёт раньше строки owner-check
        assert app.index("message_generation_stopped.chat.id") < app.index("// Owner check")

    def test_mlog_gateway_whitelist_not_extended(self):
        rc = _rc_text()
        seg = rc[rc.index("_TG_API_METHODS"):rc.index("}", rc.index("_TG_API_METHODS"))]
        # rich-методы НЕ в mlog-шлюзе: слой python-only (#784 ст.4, #820 гвард)
        assert "sendRichMessageDraft" not in seg and "sendRichMessage" not in seg
        app = _app_text()
        assert "/tg-api/sendRichMessage" not in app


# ── A.5: rich-блоки ─────────────────────────────────────────────────────────
class TestRichBlocks:
    def test_payload_mapping(self):
        blocks = [{"type": "text", "text": "Заголовок отчёта"},
                  {"type": "details", "title": "Детали", "text": "скрытый текст"},
                  {"type": "quote", "text": "цитата источника"}]
        out = tg._rich_blocks_payload(blocks)
        assert [b["type"] for b in out] == ["text", "details", "quote"]
        assert out[1]["title"] == "Детали"
        assert out[2]["collapsible"] is True

    def test_unknown_block_raises(self):
        with pytest.raises(ValueError):
            tg._rich_blocks_payload([{"type": "table", "rows": []}])

    def test_empty_blocks_raises(self):
        with pytest.raises(ValueError):
            tg._rich_blocks_payload([])

    def test_send_rich_message_ok(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None:
                            _FakeResp(200, {"ok": True, "result": {"message_id": 5}}))
        sent = []
        monkeypatch.setattr(tg, "_tg_send_formatted",
                            lambda cid, text, dept=None: sent.append(text) or None)
        mid = tg.send_rich_message("42", [{"type": "text", "text": "привет"}])
        assert mid == 5 and sent == []                 # фолбэк не понадобился

    def test_send_rich_message_fallback_html(self, monkeypatch):
        monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "tok-n817")
        monkeypatch.setattr(tg.http_requests, "post",
                            lambda url, json=None, timeout=None:
                            _FakeResp(404, {"ok": False, "description": "Method not found"}))
        sent = []
        monkeypatch.setattr(tg, "_tg_send_formatted",
                            lambda cid, text, dept=None: sent.append((cid, text)) or "mid9")
        mid = tg.send_rich_message("42", [{"type": "text", "text": "привет"},
                                          {"type": "quote", "text": "цитата"}],
                                   fallback_text="plain-версия")
        assert mid == "mid9"
        assert sent == [("42", "plain-версия")]        # DoD: HTML-фолбэк без потерь

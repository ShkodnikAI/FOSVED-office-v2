#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #829 PROXY-PIN-1: закалка egress к LLM API (эталон hydra relay).

Гварды (DoD наряда):
- запрос с подменённой моделью ОТКЛОНЁН (fail-closed, не подменяется);
  модель из конфига владельца (override_<dept>.txt / priority_model / tier /
  departments model:) проходит; route_pins.json добавки учитываются;
- output-cap не поднимается агентом: max_tokens > пина — отклонение запроса
  (решение наряда), ≤ пина — допускается; пин сужает дефолты маршрута
  (combo/race/fallback), потолок провайдера остаётся;
- агрегатный потолок запросов останавливает цикл: счётчик upstream-запросов
  (включая ретраи/race-дубли) в system_settings; исчерпание — отказ до конца
  цикла (сутки по Минску); аварийные команды и dept admin не стопятся;
- redirect не следует: allow_redirects=False на модельных POST (LLM, image,
  STT), тело и авторизация не уезжают на другой хост;
- ретраи двух параллельных агентов расслоены: джиттер до одного
  backoff-интервала на retry_after-кулдауне (детерминированная подача);
- fail-open: сбой самой проверки пинов не роняет вызов;
- /ask прокидывает max_tokens агента в call_llm.
"""
import json
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import proxy.providers as providers  # noqa: E402
import proxy.resilience as resilience  # noqa: E402
import proxy.route_pins as rp  # noqa: E402
from proxy.core import app  # noqa: E402


@pytest.fixture
def clean_pins(monkeypatch):
    """Изоляция пинов: без route_pins.json; счётчик цикла — в памяти."""
    monkeypatch.setattr(rp, "_load_pins", lambda: {})
    monkeypatch.setattr(rp, "requests_today", lambda day=None: 0)
    store = {"n": 0}

    def _note(day=None, now=None):
        store["n"] += 1
        return store["n"]

    monkeypatch.setattr(rp, "note_request", _note)
    return store


@pytest.fixture
def allowed_glm(monkeypatch):
    """Пин моделей департамента osp: только glm-4.6 (конфиг-источник)."""
    monkeypatch.setattr(rp, "allowed_models_for",
                        lambda dept, now=None: {"glm-4.6"} if dept == "osp" else set())


@pytest.fixture
def budget_ok(monkeypatch):
    monkeypatch.setattr(providers, "_maybe_reload_cfg", lambda: None)

    import proxy.budget as budget
    monkeypatch.setattr(budget, "enforce",
                        lambda dept, command="": {"state": "ok"})
    monkeypatch.setattr(providers, "compact_context",
                        lambda messages, dept, chain=None, summarize_fn=None,
                        chat_id=None: (messages, {"tokens_before": 0, "tokens_after": 0}))


@pytest.fixture
def upstream_stub(monkeypatch):
    """Подмена низового вызова: возвращает reply, фиксирует args/kwargs."""
    calls = []

    def _stub(provider_name, model, messages, dept="yana", max_tokens=4096,
              is_internal=False, route="", tools=None):  # #827: tools kwarg
        calls.append({"provider": provider_name, "model": model,
                      "dept": dept, "max_tokens": max_tokens, "route": route,
                      "is_internal": is_internal})
        return {"reply": "ok", "provider": provider_name, "model": model,
                "tokens_in": 1, "tokens_out": 1}

    monkeypatch.setattr(providers, "_call_single_provider", _stub)
    return calls


# ── Пин модели: подмена отклонена, конфиг проходит ────────────────────────


def test_substituted_model_rejected(clean_pins, allowed_glm, budget_ok,
                                    upstream_stub):
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}],
                                   model_override="claude-sonnet-4-20250514")
    # fail-closed: отклонено, не подменено, до upstream не дошло
    assert res.get("route_pin_state") == "model_rejected"
    assert upstream_stub == []
    assert "claude" in res["reply"]


def test_pinned_model_from_config_passes(clean_pins, allowed_glm, budget_ok,
                                         upstream_stub):
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}],
                                   model_override="glm-4.6")
    assert res["reply"] == "ok"
    assert len(upstream_stub) == 1
    assert upstream_stub[0]["model"] == "glm-4.6"


def test_model_none_leaves_route_to_config(clean_pins, allowed_glm, budget_ok,
                                           upstream_stub):
    # без явной модели агент не нарушает пин: маршрут выбирает конфиг (combo)
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}])
    assert res["reply"] == "ok"
    assert upstream_stub[0]["route"].startswith(("race", "combo"))


def test_route_pins_json_models_extend_pin(monkeypatch):
    monkeypatch.setattr(rp, "allowed_models_for",
                        lambda dept, now=None: ({"glm-4.6", "gpt-oss-120b"}
                                                if dept == "osp" else set()))
    ok, reason = rp.check_model("osp", "gpt-oss-120b")
    assert ok and reason == ""
    ok, _ = rp.check_model("osp", "mistral-large")
    assert not ok


def test_check_model_explicit_provider_form_matches(monkeypatch):
    monkeypatch.setattr(rp, "allowed_models_for",
                        lambda dept, now=None: {"openai/gpt-oss-20b"})
    ok, _ = rp.check_model("osp", "groq:openai/gpt-oss-20b")
    assert ok  # явная форма «провайдер:модель» сверяется хвостом
    ok, _ = rp.check_model("osp", "openai/gpt-oss-20b")
    assert ok


# ── Пин output-cap: агент не поднимает ────────────────────────────────────


def test_output_cap_not_raised_by_agent(clean_pins, monkeypatch, budget_ok,
                                        upstream_stub):
    monkeypatch.setattr(rp, "output_cap_for", lambda dept: 100)
    # превышение пина — отклонение запроса (решение наряда), не обрезка
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}],
                                   max_tokens=5000)
    assert res.get("route_pin_state") == "output_cap_rejected"
    assert upstream_stub == []
    # в пределах пина — допускается
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}],
                                   max_tokens=100)
    assert res["reply"] == "ok"


def test_pin_caps_combo_and_fallback(clean_pins, monkeypatch, budget_ok,
                                     upstream_stub):
    monkeypatch.setattr(rp, "output_cap_for", lambda dept: 2048)
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}])
    assert res["reply"] == "ok"
    assert upstream_stub[0]["max_tokens"] <= 2048  # пин сужает 16384


def test_check_max_tokens_edges(clean_pins, monkeypatch):
    monkeypatch.setattr(rp, "output_cap_for", lambda dept: 100)
    ok, _ = rp.check_max_tokens("osp", None)
    assert ok  # агент не просил — маршрут идёт со своими дефолтами
    ok, _ = rp.check_max_tokens("osp", 100)
    assert ok
    ok, reason = rp.check_max_tokens("osp", 101)
    assert not ok and "не обрезан" in reason
    ok, _ = rp.check_max_tokens("osp", "abc")
    assert not ok
    ok, _ = rp.check_max_tokens("osp", 0)
    assert not ok


# ── Агрегатный потолок запросов на цикл ───────────────────────────────────


def test_aggregate_ceiling_stops_cycle(clean_pins, allowed_glm, budget_ok,
                                       upstream_stub, monkeypatch):
    state = {"n": 0}
    monkeypatch.setattr(rp, "requests_today", lambda day=None: state["n"])

    def _note(day=None, now=None):
        state["n"] += 1
        return state["n"]

    monkeypatch.setattr(rp, "note_request", _note)
    monkeypatch.setattr(rp, "ceiling", lambda: 2)
    # 0 < 2 — открыто; 1 < 2 — открыто; 2 >= 2 — отказ до конца цикла
    assert rp.cycle_gate("osp") is None
    _note()
    assert rp.cycle_gate("osp") is None
    _note()
    rej = rp.cycle_gate("osp")
    assert rej is not None and rej.get("route_pin_state") == "cycle_exhausted"
    assert "2 из 2" in rej["reply"]
    # ключ счётчика — цикл (сутки по Минску), не запрос агента
    assert rp.cycle_key("2026-12-19") == "proxy_pin_requests_2026-12-19"


def test_cycle_gate_end_to_end_via_impl(clean_pins, allowed_glm, budget_ok,
                                        upstream_stub, monkeypatch):
    monkeypatch.setattr(rp, "ceiling", lambda: 1)
    # первый вызов — открыт (gate: 0 < 1); race даёт до 2 upstream-вызовов
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}])
    assert res["reply"] == "ok"
    calls_after_first = len(upstream_stub)
    # исчерпание: счётчик >= потолка — второй запрос до upstream не доходит
    monkeypatch.setattr(rp, "requests_today", lambda day=None: calls_after_first)
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}])
    assert res.get("route_pin_state") == "cycle_exhausted"
    assert len(upstream_stub) == calls_after_first  # новых upstream нет


def test_emergency_commands_exempt_from_cycle(clean_pins, allowed_glm,
                                              budget_ok, upstream_stub,
                                              monkeypatch):
    monkeypatch.setattr(rp, "requests_today", lambda day=None: 10**9)
    monkeypatch.setattr(rp, "ceiling", lambda: 5)
    # аварийные команды не стопятся (класс budget.enforce)
    assert rp.cycle_gate("osp", command="/status") is None
    assert rp.cycle_gate("admin") is None
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}],
                                   command="/status")
    assert res["reply"] == "ok"


def test_note_request_persists_shape(monkeypatch):
    """Счётчик ходит в system_settings через _query (INSERT OR REPLACE)."""
    seen = []

    def _fake_query(sql, params=(), fetch=False):
        seen.append((sql.strip().split()[0:3], params))
        return []

    monkeypatch.setattr(rp, "_query", _fake_query)
    monkeypatch.setattr(rp, "requests_today", lambda day=None: 41)
    rp.note_request(day="2026-12-19")
    assert seen, "note_request не пишет счётчик"
    sql_head, params = seen[0]
    assert sql_head[0] == "INSERT" and sql_head[1] == "OR"
    assert params[0] == "proxy_pin_requests_2026-12-19" and params[1] == "42"


def test_single_provider_counts_upstream(monkeypatch):
    """Каждый не-internal upstream POST считается (включая ретраи/race)."""
    counted = []

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    captured = {}

    def _fake_post(url, headers=None, json=None, timeout=None,
                   allow_redirects=None, **kw):
        captured["allow_redirects"] = allow_redirects
        return _Resp()

    monkeypatch.setattr(providers, "http_requests", type("H", (), {
        "post": staticmethod(_fake_post),
        "exceptions": __import__("requests").exceptions,
    }))
    # гигиена: не писать в общую тестовую БД/трейсы (порядковая интерференция)
    monkeypatch.setattr(providers, "_query", lambda *a, **kw: [])
    monkeypatch.setattr(providers, "_write_llm_trace", lambda *a, **kw: None)
    monkeypatch.setattr(providers, "_log_error", lambda *a, **kw: None)
    monkeypatch.setattr(rp, "note_request",
                        lambda day=None, now=None: counted.append(1) or 1)
    monkeypatch.setattr(providers, "get_secret", lambda key: "sk-test")
    monkeypatch.setattr(providers, "_breaker",
                        type("B", (), {"can_call": staticmethod(lambda p: True),
                                       "record_success": staticmethod(lambda p: None),
                                       "record_failure": staticmethod(lambda p: None)}))
    res = providers._call_single_provider("zai", "glm-4.6",
                                          [{"role": "user", "content": "hi"}],
                                          dept="osp", max_tokens=10)
    assert res and res.get("reply") == "ok"
    assert counted == [1]  # upstream учтён
    assert captured["allow_redirects"] is False  # redirect не следует
    # internal-проба не считается
    res = providers._call_single_provider("zai", "glm-4.6",
                                          [{"role": "user", "content": "hi"}],
                                          dept="osp", max_tokens=10,
                                          is_internal=True)
    assert res and res.get("reply") == "ok"
    assert counted == [1]


# ── Redirect не следует (модельные POST) ──────────────────────────────────


def test_llm_post_no_redirect(monkeypatch):
    captured = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    def _fake_post(url, headers=None, json=None, timeout=None,
                   allow_redirects=None, **kw):
        captured["allow_redirects"] = allow_redirects
        captured["url"] = url
        return _Resp()

    monkeypatch.setattr(providers, "http_requests", type("H", (), {
        "post": staticmethod(_fake_post),
        "exceptions": __import__("requests").exceptions,
    }))
    # гигиена: не писать в общую тестовую БД/трейсы (порядковая интерференция)
    monkeypatch.setattr(providers, "_query", lambda *a, **kw: [])
    monkeypatch.setattr(providers, "_write_llm_trace", lambda *a, **kw: None)
    monkeypatch.setattr(providers, "_log_error", lambda *a, **kw: None)
    monkeypatch.setattr(providers, "get_secret", lambda key: "sk-test")
    monkeypatch.setattr(providers, "_breaker",
                        type("B", (), {"can_call": staticmethod(lambda p: True),
                                       "record_success": staticmethod(lambda p: None),
                                       "record_failure": staticmethod(lambda p: None)}))
    res = providers._call_single_provider("zai", "glm-4.6",
                                          [{"role": "user", "content": "hi"}],
                                          dept="osp", max_tokens=10)
    assert res.get("reply") == "ok"
    assert captured["allow_redirects"] is False  # тело и авторизация не уедут


# ── Джиттер ретраев 429: параллельные агенты расслоены ───────────────────


def test_429_jitter_staggers_parallel_agents():
    q1 = resilience.QuotaTracker()
    q2 = resilience.QuotaTracker()
    headers = {"Retry-After": "60"}
    t0 = 1000.0
    # два «агента» поймали 429 в один момент; фракции джиттера разные
    u1 = q1.note_rate_limited("zai", "glm-4.6", headers=headers, now=t0,
                              jitter=lambda: 0.0)
    u2 = q2.note_rate_limited("zai", "glm-4.6", headers=headers, now=t0,
                              jitter=lambda: 0.5)
    assert u1 == t0 + 60.0            # без джиттера — ровно backoff
    assert u2 == t0 + 60.0 + 30.0     # расслоение: +половина интервала
    assert u2 > u1                    # стадо разошлось по времени


def test_429_jitter_reason_and_bounds():
    q = resilience.QuotaTracker()
    headers = {"Retry-After": "30"}
    u0 = q.note_rate_limited("groq", "m1", headers=headers, now=0.0,
                             jitter=lambda: 0.0)
    rec0 = q.status(now=1.0)["groq/m1"]
    assert "jitter" not in rec0["reason"]
    u_full = resilience.note_rate_limited("groq", "m2", headers=headers,
                                          now=0.0, jitter=lambda: 0.999)
    # джиттер не превышает один backoff-интервал
    assert u_full <= 30.0 + 30.0 + 1e-9


def test_429_no_tier_and_rollover_untouched_by_jitter(monkeypatch):
    q = resilience.QuotaTracker()
    u = q.note_rate_limited("zai", "m3",
                            body_text="limit:0 — модель не offered",
                            now=0.0, jitter=lambda: 0.99)
    st = q.status(now=1.0)["zai/m3"]
    assert st["kind"] == "no_tier"  # кэш «никогда» без джиттера (граница)
    monkeypatch.setattr(resilience, "next_rollover", lambda p, now: 700.0)
    u2 = q.note_rate_limited("zai", "m4", body_text="", now=0.0,
                             jitter=lambda: 0.99)
    st2 = q.status(now=1.0)["zai/m4"]
    assert st2["kind"] == "rollover"  # квотный день без джиттера (граница)


# ── Fail-open и прокидка /ask ─────────────────────────────────────────────


def test_pin_check_fail_open(clean_pins, budget_ok, upstream_stub,
                             monkeypatch):
    # сбой самой проверки — вызов живёт (гвард класса #581)
    def _boom(*a, **kw):
        raise RuntimeError("route pins exploded")

    monkeypatch.setattr(rp, "enforce_route_policy", _boom)
    res = providers._call_llm_impl("osp", [{"role": "user", "content": "hi"}],
                                   model_override="whatever-model")
    assert res["reply"] == "ok"  # пины пропущены, маршрут открыт
    assert upstream_stub, "fail-open должен был дойти до upstream"


def test_ask_passes_max_tokens(monkeypatch):
    captured = {}

    def _fake_call_llm(dept, messages, model_override=None, chat_id=None,
                       tools=None, max_tokens=None):
        captured.update({"dept": dept, "model": model_override,
                         "max_tokens": max_tokens, "tools": tools})
        return {"reply": "ok", "provider": "zai", "model": "glm-4.6",
                "tokens_in": 1, "tokens_out": 1}

    import proxy.routes_core as rc
    monkeypatch.setattr(rc, "call_llm", _fake_call_llm)
    monkeypatch.setattr(rc, "_send_chat_action_loop", lambda chat_id: None)
    monkeypatch.setattr(rc, "tg_status", lambda *a, **kw: None)
    client = app.test_client()
    rv = client.post("/ask", json={"dept": "osp",
                                   "messages": [{"role": "user", "content": "hi"}],
                                   "model": "glm-4.6", "max_tokens": 8000})
    assert rv.status_code == 200
    assert captured["max_tokens"] == 8000
    assert captured["model"] == "glm-4.6"

#!/usr/bin/env python3
"""#827 BUDGET-1 tests: мягкое исчерпание бюджета LLM-вызовов (hydra step_budget).

Наряд #827 (диспатч #826, дорожка H п.1). DoD:
- счётчики 0/50/75/90/95% траты вставляются в контекст агента и видны в
  журнале вызовов (FO-004 JSONL-трейс, event=budget_counter);
- поведение при исчерпании зафиксировано тестом: агент отвечает текстом,
  инструмент отклонён (fail-closed на финальном вызове);
- резерв +2 вызова проверен тестом (третий вызов после исчерпания — обрыв);
- инструкция «сохраняй промежуточные результаты» переживает компакцию.

Границы наряда в гвардах: пороги FO-024 не ослаблены (0.8/1.0/1.2),
спенд-лимиты не введены, компакция не изменена (monkeypatch только бюджета
контекста, не кода компакции).
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ['API_SECRET'] = 'test-secret-123'
os.environ['TELEGRAM_WEBHOOK_SECRET'] = 'tg-wh-secret'
os.environ['TELEGRAM_BOT_TOKEN'] = 'test-bot-token'
os.environ['OWNER_TELEGRAM_ID'] = '12345'
os.environ['DATABASE_PATH'] = '/tmp/fosved-n827-test'
os.environ['ZAI_API_KEY'] = 'fake-key'

import llm_proxy  # noqa: E402,F401
from proxy import budget as bud  # noqa: E402
from proxy import budget_soft as soft  # noqa: E402
from proxy.core import _query, _get_setting  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clean_budget():
    _query("DELETE FROM token_usage")
    _query("DELETE FROM audit_log WHERE action LIKE 'budget_%'")
    _query("DELETE FROM system_settings WHERE key LIKE 'daily_budget%' "
           "OR key LIKE 'budget_soft_alert%' OR key LIKE 'budget_ms_%' "
           "OR key LIKE 'budget_final_%'")
    bud.invalidate()
    yield
    bud.invalidate()


def _usage(dept, cost):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    _query("INSERT INTO token_usage (provider,model,input_tokens,output_tokens,cost_usd,dept,created_at,request_type) "
           "VALUES ('mock','mock','10','10',?,?,?,NULL)",
           (str(cost), dept, ts))
    bud.invalidate()


def _set_limit(dept, value):
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)",
           (f"daily_budget_{dept}", str(value)))


def _injected_text(out):
    return " ".join(str(m.get("content", "")) for m in out.get("inject", []))


# ── Гварды границ наряда: FO-024 не ослаблен, Hydra-константы на месте ────
def test_fo024_thresholds_untouched():
    assert (bud.SOFT_RATIO, bud.HARD_RATIO, bud.STOP_RATIO) == (0.8, 1.0, 1.2)
    assert soft.FINAL_RESERVE_CALLS == 2
    assert soft.MILESTONES == (0.50, 0.75, 0.90, 0.95)


# ── Задача 1: майлстоун-счётчики 0/50/75/90/95% ──────────────────────────
def test_first_call_band0_counter_and_marker():
    _set_limit("dev", 1.0)
    out = soft.budget_gate("dev", bud.enforce("dev"), [{"role": "user", "content": "q"}])
    text = _injected_text(out)
    assert "вызов LLM №1" in text and "0% бюджета пройдено" in text
    assert "финальный ответ без инструментов" in text          # пояснение Hydra-формы
    assert "Бюджетный режим" in text                          # задача 4 — инструкция
    assert _get_setting(soft._ms_key("dev"), "") == "0.0"     # маркер полосы записан


def test_milestone_bands_monotonic_once_per_band():
    _set_limit("dev", 1.0)
    soft.budget_gate("dev", bud.enforce("dev"), [])           # 0% — первый вызов

    _usage("dev", 0.51)                                        # 51% → полоса 0.5
    out = soft.budget_gate("dev", bud.enforce("dev"), [])
    assert "50% бюджета пройдено" in _injected_text(out)

    _usage("dev", 0.04)                                        # 55% — полоса та же
    out = soft.budget_gate("dev", bud.enforce("dev"), [])
    assert "вызов LLM №" not in _injected_text(out)             # счётчик не повторяется

    _usage("dev", 0.21)                                        # 76% → полоса 0.75
    out = soft.budget_gate("dev", bud.enforce("dev"), [])
    assert "75% бюджета пройдено" in _injected_text(out)

    _usage("dev", 0.15)                                        # 91% → полоса 0.9
    out = soft.budget_gate("dev", bud.enforce("dev"), [])
    assert "90% бюджета пройдено" in _injected_text(out)

    _usage("dev", 0.05)                                        # 96% → полоса 0.95
    out = soft.budget_gate("dev", bud.enforce("dev"), [])
    assert "95% бюджета пройдено" in _injected_text(out)


def test_unlimited_and_exempt_no_injection():
    out = soft.budget_gate("dev", bud.enforce("dev"), [])      # лимита нет
    assert out["inject"] == [] and out["final"] is False and out["cutoff"] is False

    _set_limit("admin", 1.0)                                   # admin — exempt-канал
    out = soft.budget_gate("admin", bud.enforce("admin", command="/status"), [])
    assert out["inject"] == []


def test_instruction_not_duplicated_when_present():
    _set_limit("dev", 1.0)
    messages = [{"role": "system", "content": soft._INSTRUCTION},
                {"role": "user", "content": "q"}]
    out = soft.budget_gate("dev", bud.enforce("dev"), messages)
    assert sum(1 for m in out["inject"]
               if str(m["content"]).startswith("[Бюджетный режим]")) == 0


def test_gate_failopen_on_db_error(monkeypatch):
    """Отказ слоя не роняет вызов: без блоков, tools как были (fail-open)."""
    _set_limit("dev", 1.0)

    def boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(soft, "_query", boom)
    out = soft.budget_gate("dev", bud.enforce("dev"), [], tools=["t"])
    assert out["inject"] == [] and out["final"] is False and out["cutoff"] is False
    assert out["tools"] == ["t"]


# ── Задача 2 + 3: финальный вызов без инструментов, резерв +2, обрыв ────
def test_final_call_note_tools_denied_reserve_charged():
    _set_limit("dev", 1.0)
    _usage("dev", 1.05)                                        # исчерпание (hard, не stop)
    tools = ["search_web", {"name": "tavily_search"}]
    out = soft.budget_gate("dev", bud.enforce("dev"),
                           [{"role": "user", "content": "q"}], tools=tools)
    assert out["final"] is True and out["tools"] is None       # fail-closed
    text = _injected_text(out)
    assert "финальный вызов" in text and "инструменты отключены" in text
    assert "резерв 1 из 2" in text
    assert soft.reserve_used("dev") == 1
    rows = _query("SELECT COUNT(*) AS c FROM audit_log WHERE action='budget_final_call'", fetch=True)
    assert rows[0]["c"] == 1
    rows = _query("SELECT COUNT(*) AS c FROM audit_log WHERE action='budget_final_tools_denied'", fetch=True)
    assert rows[0]["c"] == 1


def test_second_final_call_then_cutoff():
    _set_limit("dev", 1.0)
    _usage("dev", 1.05)
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, '2')",
           (soft._reserve_key("dev"),))                       # резерв израсходован
    out = soft.budget_gate("dev", bud.enforce("dev"), [], tools=["x"])
    assert out["cutoff"] is True and out["final"] is False


def test_reserve_rollover_new_day():
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, '2')",
           (f"budget_final_dev_{yesterday}",))
    _set_limit("dev", 1.0)
    _usage("dev", 1.05)
    assert soft.reserve_used("dev") == 0                       # вчерашний ключ не считается


def test_cutoff_text_is_honest():
    assert "[Budget]" in soft.CUTOFF_REPLY and "резерв финализации" in soft.CUTOFF_REPLY
    assert "(/status /budget /admin) живы" in soft.CUTOFF_REPLY


# ── DoD реальным путём: call_llm ─────────────────────────────────────────
def _fake_single_factory(captured):
    def fake_single(provider, model, messages, dept="yana", max_tokens=4096,
                    is_internal=False, **kw):
        captured["messages"] = messages
        captured["provider"] = provider
        return {"reply": "Финальный ответ на основе сделанного.",
                "provider": provider, "model": model,
                "tokens_in": 1, "tokens_out": 1}
    return fake_single


def test_call_llm_final_answers_text_tool_denied(monkeypatch):
    """DoD: агент отвечает текстом, инструмент отклонён."""
    _set_limit("dev", 1.0)
    _usage("dev", 1.05)
    captured = {}
    monkeypatch.setattr("proxy.providers._call_single_provider",
                        _fake_single_factory(captured))
    from proxy.providers import call_llm
    res = call_llm("dev", [{"role": "system", "content": "ты аналитик"},
                           {"role": "user", "content": "hi"}],
                   model_override="glm-4.6", command="", tools=["search_web"])
    assert res["reply"] == "Финальный ответ на основе сделанного."   # текст, не обрыв
    assert res.get("budget_final") is True
    joined = " ".join(str(m.get("content", "")) for m in captured["messages"])
    assert "инструменты отключены" in joined and "финальный вызов" in joined
    assert "Бюджетный режим" in joined                              # инструкция (задача 4)
    rows = _query("SELECT COUNT(*) AS c FROM audit_log WHERE action='budget_final_tools_denied'", fetch=True)
    assert rows[0]["c"] == 1


def test_call_llm_reserve_ceiling_third_call_cutoff(monkeypatch):
    """DoD: резерв +2 израсходован — третий вызов после исчерпания обрывается."""
    _set_limit("dev", 1.0)
    _usage("dev", 1.05)
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, '2')",
           (soft._reserve_key("dev"),))
    called = {"n": 0}

    def fake_single(*a, **kw):
        called["n"] += 1
        return {"reply": "x", "provider": "p", "model": "m", "tokens_in": 1, "tokens_out": 1}

    monkeypatch.setattr("proxy.providers._call_single_provider", fake_single)
    from proxy.providers import call_llm
    res = call_llm("dev", [{"role": "user", "content": "hi"}], command="")
    assert res["budget_state"] == "stop"
    assert res.get("budget_cutoff") == "reserve_exhausted"
    assert "резерв финализации" in res["reply"]
    assert called["n"] == 0                       # до провайдера дело не дошло


def test_counter_visible_in_call_journal(monkeypatch):
    """DoD: счётчики видны в журналах вызовов — event=budget_counter (FO-004)."""
    _set_limit("dev", 1.0)
    _usage("dev", 0.51)
    events = []
    monkeypatch.setattr(soft, "_trace", lambda rec: events.append(rec))
    out = soft.budget_gate("dev", bud.enforce("dev"), [])
    rec = out["trace"]
    assert rec and rec["event"] == "budget_counter" and rec["dept"] == "dev"
    assert rec["band"] == 0.5
    assert events and events[0]["band"] == 0.5


def test_instruction_survives_compaction(monkeypatch):
    """Задача 4: инструкция и счётчик переживают компакцию (system-роли)."""
    _set_limit("dev", 1.0)
    captured = {}
    monkeypatch.setattr("proxy.providers._call_single_provider",
                        _fake_single_factory(captured))
    import proxy.compaction as comp
    monkeypatch.setattr(comp, "get_context_budget",
                        lambda dept, chain=None, provider=None: 1500)
    from proxy.providers import call_llm
    big = "х" * 4000
    messages = [{"role": "system", "content": "ты аналитик"}]
    for i in range(6):
        messages.append({"role": "user", "content": f"шаг {i}: " + big})
    messages.append({"role": "user", "content": "итог?"})
    res = call_llm("dev", messages, model_override="glm-4.6", command="")
    assert res.get("reply")
    joined = " ".join(str(m.get("content", "")) for m in captured["messages"])
    assert "Бюджетный режим" in joined           # инструкция прошла компакцию
    assert "Бюджет: вызов LLM №" in joined       # и счётчик первого вызова тоже


def test_call_llm_normal_path_untouched(monkeypatch):
    """Без исчерпания: вызов едет как раньше, tools не теряются до финала."""
    _set_limit("dev", 1.0)
    captured = {}
    monkeypatch.setattr("proxy.providers._call_single_provider",
                        _fake_single_factory(captured))
    from proxy.providers import call_llm
    res = call_llm("dev", [{"role": "user", "content": "hi"}],
                   model_override="glm-4.6", command="")
    assert res.get("reply") and res.get("budget_final") is None
    joined = " ".join(str(m.get("content", "")) for m in captured["messages"])
    assert "Бюджетный режим" in joined            # инструкция есть и в норме
    assert "[Бюджет: вызов LLM №1" in joined     # счётчик первого вызова


# ── /ask: tools на границе прокси ────────────────────────────────────────
def test_ask_tools_field_final_and_validation(monkeypatch):
    _set_limit("dev", 1.0)
    _usage("dev", 1.05)
    monkeypatch.setattr(
        "proxy.providers._call_single_provider",
        lambda provider, model, messages, dept="yana", **kw: {
            "reply": "текст финала", "provider": provider, "model": model,
            "tokens_in": 1, "tokens_out": 1})
    from proxy.core import app as flask_app
    with flask_app.test_client() as c:
        r = c.post("/ask", json={"dept": "dev",
                                 "messages": [{"role": "user", "content": "hi"}],
                                 "tools": ["search_web"]})
        assert r.status_code == 200
        data = r.get_json()
        assert data["reply"] == "текст финала"
        assert data.get("budget_final") is True
        # не-список tools — честный 400 до вызова
        r2 = c.post("/ask", json={"dept": "dev",
                                  "messages": [{"role": "user", "content": "hi"}],
                                  "tools": "nope"})
        assert r2.status_code == 400


# ── Статические гварды ────────────────────────────────────────────────────
def test_static_gate_wired_in_impl():
    src = (REPO_ROOT / "proxy" / "providers.py").read_text(encoding="utf-8")
    assert "from proxy.budget_soft import budget_gate" in src
    assert "budget_cutoff" in src and "budget_final" in src
    assert "chat_id=None, tools=None" in src          # call_llm несёт tools наружу


def test_ask_route_passes_tools():
    src = (REPO_ROOT / "proxy" / "routes_core.py").read_text(encoding="utf-8")
    assert 'tools = d.get("tools")' in src
    # #829: /ask прокидывает и tools, и max_tokens (output-cap пинует impl)
    assert "tools=tools," in src and "max_tokens=d.get(\"max_tokens\")" in src


def test_readme_documents_soft_exhaustion():
    """DoD: документация бюджета обновлена (README, раздел про LLM с бюджетом)."""
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Мягкое исчерпание бюджета" in text
    assert "финальный вызов" in text and "+ 2 вызова" in text
    assert "переживает компакцию" in text

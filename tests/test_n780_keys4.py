#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #780 (KEYS-4, P2): 4 мёртвых ключа-инструмента — шум брифа снят.

Прод-факт (бриф 07:36 25.11): «Проблемы ключей: ⚠️ GROK_API_KEY invalid
(403), NVIDIA_API_KEY missing, YANDEX_MARKET_API_KEY missing, Qwen
(Alibaba) invalid (401); остальные 13 — ok» — повторялся каждый бриф.

Разбор наряда по четырём ключам:
- grok / nvidia / yandex-market — уже выведены из манифестов #715 KEYS-2
  (12.11, решение владельца по #708); прод-шум жив, пока прод на старом
  бинаре (#788). ГЛАВНАЯ НАХОДКА наряда: история key_health_status не
  чистится (#715), а build_morning_line читал ВСЕ строки таблицы без
  фильтра по манифесту → протухший «GROK invalid (403)» жил бы в
  утренней строке «Ключи» ВЕЧНО, даже после деплоя. Фикс — фильтр по
  живому манифесту (гварды A);
- qwen (401 с 25.11) — остаётся в манифестах (№586: ключ внесён
  владельцем в Render; провайдер в PROVIDERS/роутинге/контекст-лимитах)
  — осознанное решение в реестре (наряд п.2/п.3): «deferred»: ночная
  проверка не трогает, ручная из Mini App остаётся честной (401), ключ
  оживляется установкой env без правок кода (гварды B).

Мутационные самотесты: убрать фильтр манифеста в build_morning_line —
гвард A.1 краснеет (посеяны строки «GROK invalid (403)»); снять флаг
deferred у qwen — краснеют B.1/B.2; вернуть GROK в манифест — A.3
демонстрирует красное поведение гварда A.1.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('OWNER_TELEGRAM_ID', '12345')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n780-test')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')

import llm_proxy  # noqa: E402,F401 — конвенция: env до импорта
import proxy.core as core  # noqa: E402
from proxy.core import app as flask_app, INTEGRATIONS_REGISTRY  # noqa: E402
from proxy.core import _query, init_db  # noqa: E402
from proxy import key_health  # noqa: E402

API_AUTH = {"Authorization": "Bearer test-secret-123"}
FRESH = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
GONE = ("GROK_API_KEY", "NVIDIA_API_KEY", "YANDEX_MARKET_API_KEY")


def _rows(*items):
    return [{"env_key": k, "status": s, "http_code": c, "checked_at": FRESH}
            for k, s, c in items]


def _client():
    return flask_app.test_client()


# ── A: фильтр протухших строк выведенных ключей (главная находка) ────────

def test_a1_morning_line_ignores_removed_keys_rows(monkeypatch):
    """Строки выведенных #715 ключей (grok/nvidia/ym) не попадают в утреннюю
    строку «Ключи»: без фильтра протухший «invalid (403)» жил бы в брифе
    вечно — история key_health_status не чистится."""
    monkeypatch.setattr(core, "_query", lambda sql, params=(), fetch=False: _rows(
        ("GROK_API_KEY", "invalid", 403),
        ("NVIDIA_API_KEY", "missing", None),
        ("YANDEX_MARKET_API_KEY", "missing", None),
        ("ZAI_API_KEY", "ok", 200),
        ("TELEGRAM_BOT_TOKEN", "ok", 200),
    ))
    line = key_health.build_morning_line()
    for noise in ("GROK", "NVIDIA", "YANDEX", "invalid", "missing"):
        assert noise not in line, f"шум выведенного ключа в брифе: {line!r}"
    assert "все 2 — ok" in line, line


def test_a2_morning_line_ignores_deferred_rows(monkeypatch):
    """deferred-ключ (qwen): его строки (протухшая 401 или свежая от ручной
    проверки Mini App) не показываются в утренней строке — осознанное
    решение #780, шума брифа нет."""
    monkeypatch.setattr(core, "_query", lambda *a, **k: _rows(
        ("QWEN_API_KEY", "invalid", 401),
        ("ZAI_API_KEY", "ok", 200),
    ))
    line = key_health.build_morning_line()
    assert "Qwen" not in line and "invalid" not in line, line
    assert "все 1 — ok" in line, line


def test_a3_mutation_unfiltered_line_would_show_stale(monkeypatch):
    """Мутационный самотест: GROK временно возвращается в манифест (симуляция
    снятия фильтра/возврата ключа) → посеянная строка появляется в брифе —
    гварды A.1/A.2 обязаны ловить этот класс."""
    entry = {"env_key": "GROK_API_KEY", "label": "Grok (xAI)", "kind": "model"}
    monkeypatch.setattr(key_health, "KEY_MANIFEST",
                        list(key_health.KEY_MANIFEST) + [entry])
    monkeypatch.setattr(core, "_query", lambda *a, **k: _rows(
        ("GROK_API_KEY", "invalid", 403),
        ("ZAI_API_KEY", "ok", 200),
    ))
    line = key_health.build_morning_line()
    assert "Grok (xAI) invalid (403)" in line, (
        f"фильтр не демонстрирует красное поведение — гвард A.1 слепой: {line!r}")


# ── B: qwen — deferred (осознанное решение реестра, №586 не тронут) ──────

def test_b1_qwen_deferred_both_registries():
    """B.1: qwen — deferred в ОБОИХ реестрах (паритет флагов); манифест не
    сузился — 13 (паритет гварда n715 test_a1_manifest_13_keys)."""
    kh_qwen = [e for e in key_health.KEY_MANIFEST if e["env_key"] == "QWEN_API_KEY"]
    assert len(kh_qwen) == 1, kh_qwen
    assert kh_qwen[0].get("deferred") is True, "qwen без deferred в KEY_MANIFEST"
    ir_qwen = [e for e in INTEGRATIONS_REGISTRY if e["env_key"] == "QWEN_API_KEY"]
    assert len(ir_qwen) == 1, ir_qwen
    assert ir_qwen[0].get("deferred") is True, "qwen без deferred в INTEGRATIONS_REGISTRY"
    kh_def = {e["env_key"] for e in key_health.KEY_MANIFEST if e.get("deferred")}
    ir_def = {e["env_key"] for e in INTEGRATIONS_REGISTRY if e.get("deferred")}
    assert kh_def == ir_def == {"QWEN_API_KEY"}, (kh_def, ir_def)
    assert len(key_health.KEY_MANIFEST) == 13


def test_b2_check_all_skips_deferred(monkeypatch):
    """B.2: ночная проверка не трогает deferred — итог «ok N/N» по живым
    (наряд п.2: «ok N/N»): 12 живых, qwen не проверяется."""
    seen = []

    def _fake(entry):
        seen.append(entry["env_key"])
        return {"env_key": entry["env_key"], "label": entry["label"],
                "kind": entry["kind"], "required": entry["required"],
                "sanctions_ok": entry["sanctions_ok"],
                "status": "ok", "http_code": 200, "detail": ""}

    monkeypatch.setattr(key_health, "check_entry", _fake)
    summary = key_health.check_all()
    assert "QWEN_API_KEY" not in seen, "deferred-ключ проверялся ночью"
    assert summary["total"] == 12 and summary["ok_count"] == 12
    assert not summary["problems"]


def test_b3_api_list_deferred_not_stale_401():
    """B.3: Mini App: qwen показывает health='deferred' — протухшая строка
    «invalid (401)» из key_health_status не всплывает (шум снят и там);
    живые ключи показывают честный статус."""
    init_db()
    _query("DELETE FROM key_health_status", ())
    _query("INSERT INTO key_health_status (env_key, status, http_code, detail, checked_at) "
           "VALUES ('QWEN_API_KEY', 'invalid', 401, 'Unauthorized', ?)", (FRESH,))
    _query("INSERT INTO key_health_status (env_key, status, http_code, detail, checked_at) "
           "VALUES ('ZAI_API_KEY', 'ok', 200, '', ?)", (FRESH,))
    try:
        with _client() as c:
            resp = c.get("/api/integrations", headers=API_AUTH)
        body = resp.get_json()
        assert body["status"] == "ok", body
        by_id = {x["id"]: x for x in body["integrations"]}
        q = by_id["QWEN_API_KEY"]
        assert q["deferred"] is True and q["health"] == "deferred", q
        assert q["health_code"] is None, q
        z = by_id["ZAI_API_KEY"]
        assert z["health"] == "ok" and z["health_code"] == 200, z
    finally:
        _query("DELETE FROM key_health_status", ())


def test_b4_manual_check_still_honest(monkeypatch):
    """B.4: ручная проверка из Mini App (№586 B.1) deferred НЕ обходит —
    остаётся честной (401): автоматически не шумим, по запросу — правда."""
    entry = [e for e in key_health.KEY_MANIFEST if e["env_key"] == "QWEN_API_KEY"][0]
    monkeypatch.setattr(key_health, "_key_value", lambda k: "qwen-fake-key")
    monkeypatch.setattr(key_health, "_run_check",
                        lambda env_key, spec, value, models_out=None:
                        ("invalid", 401, "Unauthorized"))
    r = key_health.check_entry_detailed(entry)
    assert r["status"] == "invalid" and r["http_code"] == 401, r


# ── C: итоговое состояние четырёх ключей наряда ─────────────────────────

def test_c1_dispositions_of_the_four():
    """C.1: grok/nvidia/yandex-market — выведены из манифестов (#715 KEYS-2);
    qwen — в манифестах как deferred (#780): у всех четырёх шум снят."""
    kh = {e["env_key"] for e in key_health.KEY_MANIFEST}
    ir = {e["env_key"] for e in INTEGRATIONS_REGISTRY}
    for gone in GONE:
        assert gone not in kh, f"{gone} вернулся в KEY_MANIFEST"
        assert gone not in ir, f"{gone} вернулся в INTEGRATIONS_REGISTRY"
    assert "QWEN_API_KEY" in kh and "QWEN_API_KEY" in ir

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #778 LLM-NIGHT-1 — гварды живости ночного цикла (python-сторона).

П.5 (аудит 25.11, вторая ночь): статистика Reviewer/KG повторялась дословно
две ночи подряд — по содержимому отчёта нельзя отличить живой прогон от
кэша прошлого. Исполнение:

- _ua_night_cycle_impl_inner (proxy/routes_admin.py): каждый прогон несёт
  run_id (uuid hex 8) и метки UTC started/finished + длительность — в
  summary (строка «Run: …»), в payload (run_id/started_at/finished_at/
  duration_s) и в аудит ua_night_cycle;
- KG-итог (kg_temporal) дополнен числом АКТИВНЫХ узлов (valid_to IS NULL):
  рост «+N new» при +N активных = пересоздание/накопление; стабильные
  активные при «+new» = чурн версий (close+insert) — проверка инкремента
  KG из п.5 доступна владельцу прямо из отчёта.

Здесь — структурные гварды (поведенческие/live-сценарии ленты ночи —
tests/test_n687_night_slot.py, #778-сценарии причины UA-failed и метки
прогона слота). Мутационная проверка: удаление любого якоря делает гварди
красной (источники читаются как текст).
"""
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('OWNER_TELEGRAM_ID', '12345')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n778-liveness')
os.environ.setdefault('ZAI_API_KEY', 'fake-zai-key')
os.environ.setdefault('CRON_SECRET', 'test-cron-secret')

RA = (REPO_ROOT / "proxy" / "routes_admin.py").read_text(encoding="utf-8")
APP = (REPO_ROOT / "app.mlog").read_text(encoding="utf-8")


def _night_cycle_segment() -> str:
    """Тело _ua_night_cycle_impl_inner: от объявления до возврата payload."""
    start = RA.index("def _ua_night_cycle_impl_inner()")
    rest = RA[start:]
    nxt = rest.find("\ndef ")
    return rest[:nxt] if nxt != -1 else rest


def test_run_id_and_timestamps_in_summary_payload_audit():
    seg = _night_cycle_segment()
    # идентичность прогона — уникальный run_id и метки UTC
    assert "_run_id = uuid.uuid4().hex[:8]" in seg, "run_id не генерируется"
    assert 'isoformat(timespec="seconds")' in seg
    # summary: строка Run — видна владельцу в ленте ночи (через ua_summary)
    assert 'f"  Run: {_run_id} {_run_started} → {_run_finished} ({_run_dur}s)\\n"' in seg
    # payload: поля идентичности — наружу (статус задания/поллинг)
    assert "'run_id': _run_id, 'started_at': _run_started" in seg
    assert "'finished_at': _run_finished, 'duration_s': _run_dur" in seg
    # аудит: тот же прогон ищется в audit_log по run_id
    assert '"run_id": _run_id, "started_at": _run_started' in seg


def test_kg_temporal_carries_active_nodes_count():
    """П.5, проверка инкремента KG: строка KG-итога несёт активные узлы —
    рост активных при «+new» = пересоздание; стабильные = чурн версий."""
    seg = _night_cycle_segment()
    assert "COUNT(*) AS c FROM knowledge_graph WHERE valid_to IS NULL" in seg, \
        "число активных узлов KG не считается"
    assert 'f"активных {_kg_active}"' in seg, "активные узлы не в kg_temporal-строке"
    # телеметрия не роняет цикл: COUNT под try, сбой = -1 (честное «не знаем»)
    assert "_kg_active = -1" in seg
    assert '"kg_active": _kg_active' in seg, "активные узлы не в аудите"


def test_mlog_night_slot_run_marker_and_ua_error_source():
    """mlog-сторона: метка прогона ночи в ленте + причина UA-failed из поля
    error статуса реестра (мойка redact all у источника — идиома волны #804)."""
    # метка прогона: эпохи старта/финиша + длительность, перед всеми фазами
    assert 'let run_line = "Прогон ночи: " + to_string(to_int(slot_started))' in APP
    assert '" → " + to_string(to_int(slot_finished)) + " ("' in APP
    assert 'let result = run_line + "Phase 0: UA Analysis\\n"' in APP
    # причина UA-failed: поле error статуса — вымытым биндингом, в ua_note
    assert 'let ua_err = redact(to_string(json_get(ua_poll_json, "error", "")), "all")' in APP
    assert 'ua_note = "задание UA не завершилось: state=" + redact(ua_state, "all") + " — " + substring(ua_err, 0.0, 160.0)' in APP
    # граница: пустой/null error — прежняя строка без « — null»-хвоста
    assert 'if ua_err != "" and ua_err != "null" then {' in APP


def test_kg_scan_rebuild_semantics_documented_for_increment_check():
    """П.5 (проверка инкремента KG): семантика счётчиков kg_scan_rebuild —
    inserted = ключ без активной версии (не «пересоздание всего графа»);
    пересоздание (close+insert той же сущности) считается как updated, чурн
    стабильных сущностей = noop. Якоря — в docstring/коде kg.py."""
    kg = (REPO_ROOT / "proxy" / "kg.py").read_text(encoding="utf-8")
    assert "Отличие от прежнего DELETE+INSERT: исчезнувшие со скана узлы закрываются" in kg
    assert "неизменённые узлы не дублируются" in kg
    # сущность узла включает file_path (B.11) — одноимённые узлы разных
    # файлов самостоятельны, чурн «917 updated/ночь без изменений» закрыт
    assert "file_path — часть ключа сущности" in kg

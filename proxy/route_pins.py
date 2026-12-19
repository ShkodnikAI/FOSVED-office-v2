#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""proxy/route_pins.py — #829 PROXY-PIN-1: закалка egress к LLM API.

Эталон — perplexityai/hydra (scripts/sandbox.py, Relay/Handler, «Execution
boundary» в GUIDE.md): host-relay пинует модель и output-cap, держит
агрегатный --max-requests на сессию (включая ретраи), не следует редиректам.
У офиса релей уже централизован — python-слой proxy/ (guardian/budget, ключи
агентам не выдаются); наряд добавляет недостающее:

1. **Пин модели (п.1 наряда):** маршрут агента принимает модель ТОЛЬКО из
   конфига владельца. Источники пина — существующие файлы владельца:
   `config/override_<dept>.txt` (цепь отдела, её же читает mlog-цепь
   GetModelFallbackChain — CallLLMResilient шлёт модели отсюда),
   `config/tier_<tier>.txt` (tier = kv `query_tier`, общий kv с Metalogos),
   `config/priority_model.txt`, `model:` из `departments/<dept>.md` (FO-018),
   плюс явные добавки `pins.<dept>.models` из `config/route_pins.json`.
   Запрос с моделью вне пина — ОТКЛОНЯЕТСЯ (fail-closed), не подменяется.
   День-ноль без нового конфига: модели mlog-цепи и приоритетная проходят
   (они и есть пин), произвольная модель агента — нет.
2. **Пин output-cap (п.2):** max_tokens ЗАПРОСА агента не может превысить
   пин маршрута (`pins.<dept>.max_tokens` или default_output_cap 16384 —
   действующее решение владельца от 20.09.2026). Решение по наряду
   зафиксировано: превышение — ОТКЛОНЕНИЕ запроса, не обрезка.
3. **Агрегатный потолок запросов (п.3, аналог --max-requests):** счётчик
   фактических upstream-запросов (включая ретраи и race-дубли, каждый
   не-internal POST к LLM API) за цикл. Цикл = сутки по Минску UTC+3
   (окно ночных циклов; решение зафиксировано в реализации). Значение —
   из route_pins.json `max_requests_per_cycle` / env
   PROXY_MAX_REQUESTS_PER_CYCLE / дефолт 6000 (с запасом поверх ночной
   практики ~14 агентов). Исчерпание — отказ до конца цикла; счётчик в
   system_settings (переживает рестарт, идиома budget_soft). Аварийные
   команды и dept admin — не считаются и не стопятся (как budget.enforce).
4. Redirect (п.4) и джиттер 429 (п.5) — точечные врезки: allow_redirects=False
   на модельных POST (providers/voice), расслоение кулдауна 429 до одного
   backoff-интервала (resilience.note_rate_limited).

Границы наряда: Guardian/бюджет не обходится — пины стоят рядом с
budget.enforce и являются частью его политики; blocked-hosts НЕ заводится
(у Hydra он «не файрвол» — граница офиса это guardian, не список хостов);
тарификация не меняется; Telegram-egress/ingress не тронуты (#817/#820);
is_internal вызовы (health-пробы, внутренние) — вне пинов и счётчика: это
не трафик агентов.

Сбой проверки — fail-open (гвард класса #581/budget): пины не должны ронять
вызовы LLM при собственной ошибке — понижение в log/audit, вызов живёт.
"""
from __future__ import annotations

import json
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from proxy.core import CFG_DIR, _get_setting, _log_audit, _query, log

SCHEMA_VERSION = 1

# Дефолты (конфиг route_pins.json переопределяет)
DEFAULT_MAX_REQUESTS_PER_CYCLE = 6000
DEFAULT_OUTPUT_CAP = 16384  # владелец 20.09.2026: «отчёты ВСЕХ отделов не обрезаются»

# Аварийные команды — тот же класс исключений, что budget.enforce (FO-024):
# потолок цикла не должен отрезать владельцу здоровье офиса.
_EMERGENCY_COMMANDS = {
    "/start", "/help", "/status", "/budget", "/admin", "/lockdown", "/unlock",
}
_EXEMPT_DEPTS = {"admin"}

_pins_lock = threading.Lock()
_pins_cache: dict = {"mtime": None, "data": {}}


# ── Конфиг route_pins.json (mtime-кэш, безмолвных автоправок нет) ──────────


def _pins_path():
    return CFG_DIR / "route_pins.json"


def _load_pins() -> dict:
    path = _pins_path()
    try:
        mtime = path.stat().st_mtime_ns if path.exists() else None
    except OSError:
        mtime = None
    with _pins_lock:
        if mtime is not None and mtime == _pins_cache.get("mtime"):
            return _pins_cache.get("data") or {}
        if mtime is None:
            _pins_cache.update({"mtime": None, "data": {}})
            return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning("[route-pins] route_pins.json не читается (%s) — пины файла не применяются", e)
        with _pins_lock:
            _pins_cache.update({"mtime": None, "data": {}})
        return {}
    with _pins_lock:
        _pins_cache.update({"mtime": mtime, "data": data or {}})
    return data or {}


def pins_for(dept: str) -> dict:
    """Пин маршрута dept из route_pins.json: {"models": [...], "max_tokens": int}."""
    data = _load_pins()
    pins = data.get("pins") or {}
    p = pins.get(dept)
    return p if isinstance(p, dict) else {}


# ── Пин модели: допустимое множество = конфиг владельца ────────────────────


def _read_model_lines(path) -> list:
    try:
        if not path.exists():
            return []
        out = []
        for ln in path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                out.append(ln)
        return out
    except OSError as e:
        log.warning("[route-pins] %s не прочитан (%s) — источник пина пропущен", path, e)
        return []


def allowed_models_for(dept: str, now=None) -> set:
    """Модели, разрешённые на маршруте dept — ТОЛЬКО из конфига владельца."""
    from proxy.providers import _cfg_cache, _dept_override_models

    allowed: set = set()
    # 1. Цепь отдела override_<dept>.txt (её шлёт mlog CallLLMResilient)
    allowed.update(_dept_override_models(dept))
    # 2. Tier-цепь config/tier_<tier>.txt (tier = kv query_tier, общий с Metalogos)
    tier = (_get_setting("query_tier", "") or "").strip()
    if tier:
        allowed.update(_read_model_lines(CFG_DIR / f"tier_{tier}.txt"))
    # 3. Глобальная приоритетная модель priority_model.txt
    pm = (_cfg_cache.get("priority_model") or "").strip()
    if pm:
        allowed.add(pm)
    # 4. Модель декларации departments/<dept>.md (FO-018)
    try:
        from proxy.departments import model_for
        m = model_for(dept)
        if m:
            allowed.add(str(m).strip())
    except Exception as e:  # noqa: BLE001 — источник пина не роняет проверку
        log.warning("[route-pins] model_for(%s) failed: %s", dept, e)
    # 5. Явные добавки route_pins.json pins.<dept>.models
    for m in (pins_for(dept).get("models") or []):
        if str(m).strip():
            allowed.add(str(m).strip())
    return allowed


def _model_keys(model: str) -> set:
    """Ключи сравнения: сырая строка + хвост явной формы «провайдер:модель»."""
    m = (model or "").strip()
    keys = {m}
    if ":" in m:
        keys.add(m.split(":", 1)[1].strip())
    return {k for k in keys if k}


def check_model(dept: str, model) -> tuple:
    """(ok, reason). model=None — маршрут без явной модели: пин не нарушен
    (модель выберет конфиг маршрута: model_for → combo)."""
    if model is None or not str(model).strip():
        return True, ""
    # #715 KEYS-2: модели удалённых провайдеров пропускаются сквозь пин —
    # их громкий отказ (REMOVAL_TEXT, kind=provider_removed) даёт
    # специфичная ветка #715 ниже по коду; пин не подменяет её политику.
    try:
        from proxy.providers import (REMOVED_PROVIDERS, _provider_for_model,
                                     _split_explicit_model)
        m = str(model).strip()
        eprov, rest = _split_explicit_model(m)
        prov = eprov or _provider_for_model(rest)
        if prov in REMOVED_PROVIDERS:
            return True, ""
    except Exception as e:  # noqa: BLE001 — проверка не должна упасть
        log.warning("[route-pins] removed-provider check failed: %s", e)
    allowed = allowed_models_for(dept)
    if not allowed:
        # Пин не собран (конфиг владельца пуст) — fail-closed: маршрут
        # не принимает выбор модели от агента вовсе.
        return False, "маршрут без пина моделей в конфиге — явная модель агента отклонена (fail-closed)"
    keys = _model_keys(str(model))
    if keys & allowed:
        return True, ""
    return False, (f"модель «{model}» вне пина маршрута {dept} "
                   f"(разрешены: {', '.join(sorted(allowed))})")


# ── Пин output-cap: max_tokens запроса агента ──────────────────────────────


def output_cap_for(dept: str) -> int:
    """Потолок output-cap маршрута: pin > default (потолок провайдера
    PROVIDER_MAX_TOKENS применяется поверх — как и раньше, в точке вызова)."""
    p = pins_for(dept).get("max_tokens")
    try:
        cap = int(p) if p is not None else DEFAULT_OUTPUT_CAP
    except (TypeError, ValueError):
        cap = DEFAULT_OUTPUT_CAP
    return max(cap, 1)


def check_max_tokens(dept: str, max_tokens) -> tuple:
    """(ok, reason). max_tokens=None — агент не просил: маршрут идёт со своими
    дефолтами. Превышение пина — отклонение запроса (решение наряда), не обрезка."""
    if max_tokens is None:
        return True, ""
    try:
        n = int(max_tokens)
    except (TypeError, ValueError):
        return False, f"max_tokens не число: {max_tokens!r}"
    if n <= 0:
        return False, f"max_tokens должен быть положительным: {n}"
    cap = output_cap_for(dept)
    if n > cap:
        return False, (f"max_tokens {n} превышает пин output-cap маршрута {dept} "
                       f"({cap}) — запрос отклонён, не обрезан (fail-closed)")
    return True, ""


# ── Агрегатный потолок запросов на цикл (аналог --max-requests) ────────────


def _minsk_day(offset_days: int = 0) -> str:
    now = datetime.now(timezone.utc) + timedelta(hours=3)
    return (now + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def ceiling() -> int:
    env = None
    try:
        env = int(__import__("os").environ.get("PROXY_MAX_REQUESTS_PER_CYCLE", ""))
    except ValueError:
        env = None
    if env is not None and env > 0:
        return env
    n = (_load_pins().get("max_requests_per_cycle"))
    try:
        n = int(n) if n is not None else DEFAULT_MAX_REQUESTS_PER_CYCLE
    except (TypeError, ValueError):
        n = DEFAULT_MAX_REQUESTS_PER_CYCLE
    return max(n, 1)


def cycle_key(day: str | None = None) -> str:
    return f"proxy_pin_requests_{day or _minsk_day()}"


def requests_today(day: str | None = None) -> int:
    raw = _get_setting(cycle_key(day), "0")
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 0


def note_request(day: str | None = None, now=None):
    """Счётчик фактических upstream-запросов (включая ретраи/race-дубли).
    INSERT OR REPLACE — переживает рестарт (идиома system_settings/budget_soft)."""
    day = day or _minsk_day()
    n = requests_today(day) + 1
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)",
           (cycle_key(day), str(n)))
    return n


def cycle_gate(dept: str, command: str = "", day: str | None = None,
               now=None) -> dict | None:
    """None — маршрут открыт; dict — честный отказ до конца цикла.
    Аварийные команды и dept admin не считаются и не стопятся (класс budget)."""
    first = (command or "").strip().split()[0] if (command or "").strip() else ""
    if dept in _EXEMPT_DEPTS or first in _EMERGENCY_COMMANDS:
        return None
    day = day or _minsk_day()
    n = requests_today(day)
    cap = ceiling()
    if n < cap:
        return None
    _log_audit("route_pin_cycle_exhausted",
               {"dept": dept, "requests": n, "ceiling": cap, "day": day}, dept)
    return {"reply": (f"[Pin] Агрегатный потолок запросов к LLM API исчерпан: "
                      f"{n} из {cap} за цикл {day}. До конца цикла маршрут закрыт "
                      f"(аналог --max-requests; /status /budget /admin живы)."),
            "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
            "route_pin_state": "cycle_exhausted"}


# ── Единая точка политики (вызывается из _call_llm_impl рядом с budget) ────


def enforce_route_policy(dept: str, model, max_tokens, command: str = "",
                         day: str | None = None, now=None) -> dict | None:
    """Пин модели + пин output-cap + гейт цикла. None — маршрут открыт.
    Аварийные команды идут мимо модельных пинов (класс budget: /status жив)."""
    first = (command or "").strip().split()[0] if (command or "").strip() else ""
    if dept in _EXEMPT_DEPTS or first in _EMERGENCY_COMMANDS:
        return None
    ok, reason = check_model(dept, model)
    if not ok:
        _log_audit("route_pin_model_rejected",
                   {"dept": dept, "model": str(model), "reason": reason}, dept)
        log.warning(f"[route-pin] dept={dept}: модель отклонена: {reason}")
        return {"reply": f"[Pin] {reason}. Модель маршрута задаётся конфигом "
                         f"владельца (override_<dept>.txt / tier / priority_model / "
                         f"route_pins.json), запросом агента — нет.",
                "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
                "route_pin_state": "model_rejected"}
    ok, reason = check_max_tokens(dept, max_tokens)
    if not ok:
        _log_audit("route_pin_output_cap_rejected",
                   {"dept": dept, "max_tokens": str(max_tokens), "reason": reason}, dept)
        log.warning(f"[route-pin] dept={dept}: output-cap отклонён: {reason}")
        return {"reply": f"[Pin] {reason}.",
                "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
                "route_pin_state": "output_cap_rejected"}
    return cycle_gate(dept, command=command, day=day, now=now)

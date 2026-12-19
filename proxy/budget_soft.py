#!/usr/bin/env python3
"""proxy/budget_soft.py — #827 BUDGET-1: мягкое исчерпание бюджета LLM-вызовов.

Эталон — perplexityai/hydra, src/step_budget.rs + FORCE_ANSWER: бюджет не рвёт
работу агента в момент, когда она почти закончена, а доводит её до ответа.
Адаптация эталона на офисный контур: суточный USD-бюджет департамента
(proxy/budget, FO-024) + единый путь всех LLM-вызовов офиса (_call_llm_impl,
python-слой — mlog не тронут).

Слои (все — поверх существующих порогов FO-024, ни один не ослаблен):
  1. Майлстоун-счётчики (задача 1): первый вызов дня (0%) и вызовы, на которых
     расход впервые перевалил 50/75/90/95% — в контекст агента (system-роль)
     вставляется счётчик вида «[Бюджет: вызов LLM №N; $X из $L (PP%);
     осталось $Y; после исчерпания — один финальный ответ без инструментов]».
     Маркер «уведомлённая полоса» — system_settings, ключ с датой UTC-дня
     (окно бюджета), идиома budget_soft_alert_* (FO-024).
  2. Финальный вызов без инструментов (задача 2): при исчерпании (расход ≥
     лимита) вызов НЕ обрывается: агент получает системную пометку «инструменты
     отключены, дай финальный ответ на основе сделанного»; tools на этом
     вызове граница прокси не пропускает (fail-closed, аудит
     budget_final_tools_denied). Эконом-модель ≥100% (FO-024) остаётся:
     финальный вызов расходует бюджет как обычный.
  3. Резерв (задача 3): жёсткий потолок = исчерпание + 2 вызова (компакция/
     финализация), счётчик system_settings budget_final_<dept>_<day>; после
     потолка — обрыв как у Hydra (честный [Budget]-отказ, budget_state=stop).
     Существующий USD-стоп ≥120% (FO-024) остаётся второй независимой
     границей — срабатывает та, что раньше (потолок вызовов может наступить
     и раньше USD-стопа: потолок Hydra-класса первичен по числу вызовов).
  4. Инструкция (задача 4): system-роль «сохраняй промежуточные результаты…»
     на каждом вызове бюджетного департамента. Переживает любые сжатия
     контекста: prune/summarize (proxy/compaction.py) не трогают system-роли,
     и блок вставляется заново на каждый вызов.

Границы наряда: Guardian и тарификация не ослаблены; спенд-лимиты не введены
(«Counts are not invoices» — счётчики не счета); ретраи/429 — вне наряда
(#829 PROXY-PIN-1); механизм компакции не изменён.

Отказ слоя — fail-open: soft-слой не должен ронять вызовы LLM (гвард того
же класса, что у budget.enforce); все маркеры/счётчики — system_settings,
переживают рестарт процесса (ночь идёт долго).
"""
from proxy.core import _get_setting, _log_audit, _log_error, _query, log
from proxy.budget import day_start_iso, today_iso

# Hydra: счётчики на 0 / 50 / 75 / 90 / 95 % (полосы траты; 0% — первый вызов)
MILESTONES = (0.50, 0.75, 0.90, 0.95)

# Hydra: жёсткий потолок = бюджет + 2 вызова (резерв под компакцию и финал)
FINAL_RESERVE_CALLS = 2

# _INSTRUCTION_MARK — маркер блока инструкции в контексте (идемпотентность
# вставки: python-вызывающие могут звать call_llm в цикле на одном messages)
_INSTRUCTION_MARK = "[Бюджетный режим]"
_INSTRUCTION = (
    _INSTRUCTION_MARK + ": сохраняй промежуточные результаты (выводы, данные, "
    "черновики) в тексте каждого ответа по ходу работы — при исчерпании "
    "суточного бюджета работа завершается одним финальным ответом без "
    "инструментов."
)

# Обрыв после потолка (Hydra hard cut): честный отказ, ISO-экран остаётся живым
CUTOFF_REPLY = (
    "[Budget] Суточный бюджет исчерпан и резерв финализации "
    f"({FINAL_RESERVE_CALLS} вызова) израсходован. Вызовы остановлены "
    "до ролловера дня (UTC). Аварийные команды (/status /budget /admin) живы."
)



# ── Ключи маркеров (окно = UTC-день, как spent_today FO-024) ───────────────
def _ms_key(dept):
    """Маркер «уведомлённая полоса счётчика» — один на департамент/день."""
    return f"budget_ms_{dept}_{today_iso()}"


def _reserve_key(dept):
    """Счётчик финальных вызовов после исчерпания — один на департамент/день."""
    return f"budget_final_{dept}_{today_iso()}"


def calls_today(dept):
    """Учтённые LLM-вызовы департамента за UTC-день (token_usage FO-004,
    без shadow-строк FO-025). Порядковый номер текущего вызова = это + 1."""
    rows = _query(
        "SELECT COUNT(*) AS c FROM token_usage WHERE dept = ? AND created_at >= ? "
        "AND (request_type IS NULL OR request_type NOT LIKE 'shadow%')",
        (dept, day_start_iso()), fetch=True)
    return int((rows or [{"c": 0}])[0]["c"] or 0)


def _band(spent, limit):
    """Крупная пройденная полоса траты (0 — трата только началась)."""
    band = 0.0
    for m in MILESTONES:
        if spent >= limit * m:
            band = m
    return band


def _notified_band(dept):
    raw = _get_setting(_ms_key(dept), "")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _mark_band(dept, band):
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)",
            (_ms_key(dept), str(band)))


def reserve_used(dept):
    raw = _get_setting(_reserve_key(dept), "")
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 0


def _reserve_charge(dept, n):
    _query("INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)",
            (_reserve_key(dept), str(n)))


# ── Тексты блоков (Hydra-формы, адаптация под USD-единицы офиса) ───────────
def _counter_text(call_no, spent, limit, band):
    left = max(limit - spent, 0.0)
    pct = int(round(band * 100))
    return (f"[Бюджет: вызов LLM №{call_no} за сегодня; израсходовано "
            f"${spent:.2f} из ${limit:.2f} ({pct}% бюджета пройдено); "
            f"осталось ${left:.2f}. После исчерпания — один финальный "
            f"ответ без инструментов.]")


def _final_text(reserve_no):
    return (f"[Бюджет исчерпан: инструменты отключены — это финальный вызов "
            f"(резерв {reserve_no} из {FINAL_RESERVE_CALLS}). Дай финальный "
            f"ответ на основе сделанного, к инструментам не обращайся.]")


def _tool_names(tools):
    out = []
    for t in tools:
        out.append(t if isinstance(t, str) else str((t or {}).get("name", "tool")))
    return out


def inject_system_blocks(messages, blocks):
    """Вставка system-блоков сразу после ведущей system-серии (промпт
    департамента остаётся первым). Возвращает новый список."""
    if not blocks:
        return messages
    i = 0
    while i < len(messages) and (messages[i] or {}).get("role") == "system":
        i += 1
    return list(messages[:i]) + list(blocks) + list(messages[i:])


def _trace(record):
    """Счётчики видны в журнале вызовов: FO-004 JSONL-трейс (llm_<day>.jsonl)."""
    try:
        from proxy.core import _write_llm_trace
        _write_llm_trace(record)
    except Exception as e:  # noqa: BLE001 — журнал не роняет вызов
        log.debug(f"budget_soft trace write failed (non-fatal): {e}")


def _log_counter(dept, spent, limit, band=None, call_no=None, final=False,
                 reserve_no=None, tools_denied=False, cutoff=False):
    parts = [f"[budget-soft] dept={dept} spent=${spent:.2f}/${limit:.2f}"]
    if band is not None:
        parts.append(f"counter band={int(round(band * 100))}%")
    if call_no is not None:
        parts.append(f"call_no={call_no}")
    if final:
        parts.append(f"FINAL reserve={reserve_no}/{FINAL_RESERVE_CALLS}")
    if cutoff:
        parts.append(f"CUTOFF (резерв +{FINAL_RESERVE_CALLS} израсходован)")
    if tools_denied:
        parts.append("tools=denied(fail-closed)")
    log.info(" ".join(parts))


# ── Единая точка soft-слоя (вызывается из _call_llm_impl после FO-024) ─────
def budget_gate(dept, bstate, messages, tools=None):
    """Решение soft-слоя для текущего вызова LLM.

    Возвращает dict:
      inject  — system-сообщения для вставки в контекст агента;
      final   — этот вызов финальный (исчерпание, резерв);
      cutoff  — обрыв: резерв израсходован, вызывающий возвращает отказ;
      tools   — tools вызова (None на финальном — fail-closed);
      trace   — запись события для журнала вызовов (FO-004) или None.

    Не блокирует и не роняет вызов: любое исключение слоя — fail-open
    (вызов едет без блоков, tools как были).
    """
    out = {"inject": [], "final": False, "cutoff": False, "tools": tools,
           "trace": None}
    try:
        limit = float(bstate.get("limit") or 0.0)
        if (limit <= 0.0 or bstate.get("exempt")
                or bstate.get("state") in ("unlimited", "unknown", "stop")):
            return out
        spent = float(bstate.get("spent", 0.0) or 0.0)

        if spent >= limit:
            # ── Задача 3: резерв +2 и обрыв после потолка (Hydra hard cut) ──
            n = reserve_used(dept)
            if n >= FINAL_RESERVE_CALLS:
                out["cutoff"] = True
                out["trace"] = {"event": "budget_counter", "dept": dept,
                                "spent": round(spent, 4),
                                "limit": round(limit, 4), "cutoff": True,
                                "reserve_used": n}
                _log_counter(dept, spent, limit, cutoff=True)
                _trace(out["trace"])
                return out
            _reserve_charge(dept, n + 1)
            _log_audit("budget_final_call",
                        {"dept": dept, "reserve_no": n + 1,
                         "of": FINAL_RESERVE_CALLS,
                         "spent": round(spent, 4), "limit": round(limit, 4)},
                        dept=dept)
            # ── Задача 2: финальный вызов без инструментов ──
            out["final"] = True
            out["inject"].append({"role": "system",
                                   "content": _final_text(n + 1)})
            if tools:
                out["tools"] = None
                _log_audit("budget_final_tools_denied",
                            {"dept": dept, "tools": _tool_names(tools),
                             "reserve_no": n + 1}, dept=dept)
            out["trace"] = {"event": "budget_counter", "dept": dept,
                            "spent": round(spent, 4), "limit": round(limit, 4),
                            "final": True, "reserve_no": n + 1,
                            "tools_denied": bool(tools)}
            _log_counter(dept, spent, limit, final=True, reserve_no=n + 1,
                         tools_denied=bool(tools))
        else:
            # ── Задача 1: майлстоун-счётчики (0/50/75/90/95%, один раз) ──
            band = _band(spent, limit)
            notified = _notified_band(dept)
            if notified is None or band > notified:
                call_no = calls_today(dept) + 1
                _mark_band(dept, band)
                out["inject"].append(
                    {"role": "system",
                     "content": _counter_text(call_no, spent, limit, band)})
                out["trace"] = {"event": "budget_counter", "dept": dept,
                                "band": band, "call_no": call_no,
                                "spent": round(spent, 4),
                                "limit": round(limit, 4)}
                _log_counter(dept, spent, limit, band=band, call_no=call_no)

        # ── Задача 4: инструкция бюджетного режима (каждый вызов, idempotent)
        has_instr = any(
            (m or {}).get("role") == "system"
            and str((m or {}).get("content", "")).startswith(_INSTRUCTION_MARK)
            for m in messages)
        if not has_instr:
            out["inject"].append({"role": "system", "content": _INSTRUCTION})
        if out["trace"]:
            _trace(out["trace"])
        return out
    except Exception as e:  # noqa: BLE001 — fail-open: слой не роняет вызовы
        _log_error(f"budget soft gate failed: {e}", dept=dept, kind="budget_soft")
        return {"inject": [], "final": False, "cutoff": False, "tools": tools,
                "trace": None}

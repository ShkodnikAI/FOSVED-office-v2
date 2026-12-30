#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""proxy/collect_pipeline.py — INFO-PIPELINE-1 (наряд #860, волна 2):
A.3 строки исходов сбора в журнале прогонов + A.5 доставка дайджестов
через существующие слоты брифа/сводки.

A.3 (журнал): каждый (прогон × профиль × источник) пишет строку в
run_journal (event "collect", path «профиль/источник», status ∈
{ok, partial, empty, blocked, error}, detail {reason, http_status,
items_count, duration_s, warnings[], completeness}). Неполный обход —
completeness: null + warning completeness_unverified (по образцу
журнала #858 A.1). Секрет-гейт перед записью — тот же двухконтурный
гейт, что в #858 A.1 (FO-022 known_secret_values + credential-паттерны):
строка с секретом пишется status=error / reason=secret_in_report без
текста. Формат записей run_journal не меняется (schema_version = 1);
охват журнала расширяется с ночного цикла на сборы.

Resume: повторный прогон с тем же run_id пропускает источники, уже
давшие status=ok в этом прогоне — сеть повторно не дёргается (пропуск
виден в возврате: res.status="skipped", resumed=true); строка журнала
не дублируется. Сбой журнала — fail-open (#581): скан не роняется,
resume невозможен — собираем всё.

A.5 (доставка): один блок на профиль в утренний бrief и вечернюю
сводку; объём ≤ cap_per_digest; дубли гасятся реестром reported_items
(канал collect_digest, ключи через key_for_url — тот же механизм
«ровно одно сообщение», что у волн снабженца notified (#858 A.3) и
событий брифа №597: пометка — только после УСПЕШНОЙ отправки).
Пустой прогон источника (empty) в блок не попадает — строка журнала
A.3 остаётся. Профили approved:false не доставляются (действие
владельца #1 наряда: состав источников утверждает владелец).

Границы: lz_api_scan не переписывается (contract-гвард волны 1);
снабженец #858 не трогается (его журнал только читается — db_view);
LLM не используется (№1302); Guardian-запертые http_* департаментов
не открываются — сеть только в proxy-слое; сами items в журнал не
пишутся (только счётчик items_count — содержимое живёт у источников).
"""
from __future__ import annotations

import re

from proxy import collect_sources as cs
from proxy import run_journal
from proxy.core import log

# Канал реестра сообщённого (#597) для доставленных дайджестов сбора.
CHANNEL = "collect_digest"

WARN_COMPLETENESS = cs.WARN_COMPLETENESS
REASON_SECRET = "secret_in_report"

# ── секрет-гейт: тот же двухконтурный гейт, что #858 A.1 ────────────────────
# (FO-022 литеральные значения известных секретов + credential-паттерны
# в самом тексте; копия контуров shop_price_journal._contains_secret —
# collect-конвейер не импортирует shop_*: пересечение с #858 оговорено
# как «только чтение его журнала», зависимости на shop-модуль нет)

_CRED_PARAM_RE = re.compile(
    r"(?i)[?&#](?:token|access_token|api_key|apikey|key|secret|password|passwd)"
    r"=([^&\s\"']+)")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}")
# длинный (≥24) непрерывный hex/base64url-хвост — кандидат в токены
_LIKELY_SECRET_RE = re.compile(r"[A-Za-z0-9_\-]{24,}")


def _contains_secret(text) -> bool:
    """True — в тексте токеноподобная подстрока (контур 2 + контур 1)."""
    t = str(text or "")
    if not t:
        return False
    if _CRED_PARAM_RE.search(t) or _BEARER_RE.search(t):
        return True
    if _LIKELY_SECRET_RE.search(t):
        try:
            from proxy.redact import known_secret_values
            for v in known_secret_values():
                if v and v in t:
                    return True
        except Exception as e:  # noqa: BLE001 — гейт не роняет журнал
            log.warning("collect secret-gate: known_secret_values недоступен: %s", e)
    return False


# ── A.3: строка (прогон × профиль × источник) в events.jsonl ───────────────

def journal_collect_row(profile_id, res):
    """Одна строка исхода источника в журнал прогонов (fail-open).
    Возвращает run_id или None (нет живого прогона / сбой записи)."""
    status = str(res.get("status") or "error")
    warnings = [str(w) for w in (res.get("warnings") or []) if str(w).strip()]
    reason = warnings[0][:120] if (status in ("blocked", "error") and warnings) else ""
    completeness = 1.0
    if status in ("blocked", "error", "partial"):
        # неполный обход — честная неполнота (образец #858 A.1)
        completeness = None
        if WARN_COMPLETENESS not in warnings:
            warnings.append(WARN_COMPLETENESS)
    items_count = len(res.get("items") or [])
    # секрет-гейт ПЕРЕД записью: текстовые поля reason/warnings режутся,
    # счётчики остаются честными (как #858: содержимое режем, числа нет)
    if _contains_secret(reason) or _contains_secret(" ".join(warnings)):
        status, reason, warnings = "error", REASON_SECRET, []
    detail = {"reason": reason,
              "http_status": res.get("http_status"),
              "items_count": items_count,
              "duration_s": res.get("duration_s"),
              "warnings": warnings,
              "completeness": completeness}
    return run_journal.journal_event(
        "collect", agent=f"collect:{profile_id}",
        path=f"{profile_id}/{res.get('source_id', '?')}",
        status=status, detail=detail)


def collect_profile_run(profile, since=None):
    """Скан профиля с журналом A.3 и resume.

    1) чеканится прогон (событие collect_run_start — run_id прогона);
    2) источники со status=ok в ЭТОМ run_id пропускаются (resume):
       сеть не дёргается, строка журнала не дублируется;
    3) остальные сканируются lz_registry_scan-адаптерами, каждый исход
       пишется строкой collect (секрет-гейт перед записью).

    Возврат = контракт lz_registry_scan (items/text/per_source/counts/
    warnings/latency_ms/est_tokens_saved/trace_id) + run_id + пропущенные
    источники видны в per_source как status="skipped", resumed=true.
    Профиль не мутируется; approved-гейт — у вызывающей стороны (как в
    волне 1: неутверждённые профили в расписание не встают).
    """
    pid = str(profile.get("profile_id") or "?")
    run_id = None
    try:
        run_id = run_journal.journal_event(
            "collect_run_start", agent=f"collect:{pid}", path=pid,
            status=200, detail={"profile_id": pid,
                                "dept": str(profile.get("dept") or "?"),
                                "sources": len(profile.get("sources") or [])})
    except Exception as e:  # noqa: BLE001 — журнал не роняет скан (#581)
        log.warning("collect_pipeline: collect_run_start не записан: %s", e)
    done_ok: set[str] = set()
    if run_id:
        try:
            for ev in run_journal.read_events_for_run(run_id):
                if (ev.get("event") == "collect"
                        and ev.get("status") == "ok"):
                    done_ok.add(str(ev.get("path") or ""))
        except Exception as e:  # noqa: BLE001
            log.warning("collect_pipeline: resume-чтение не удалось: %s", e)
    results, skipped = [], []
    for src in (profile.get("sources") or []):
        path = f"{pid}/{src.get('source_id', '?')}"
        if path in done_ok:
            skipped.append({"source_id": src.get("source_id"),
                            "kind": src.get("kind"), "status": "skipped",
                            "items": [], "warnings": [],
                            "http_status": None, "duration_s": 0.0,
                            "resumed": True})
            continue
        res = cs._scan_one_source(src, since)
        results.append(res)
        try:
            journal_collect_row(pid, res)
        except Exception as e:  # noqa: BLE001 — строка журнала не роняет скан
            log.warning("collect_pipeline: строка collect не записана: %s", e)
    items = cs._dedup([it for r in results for it in r["items"]])
    cap = int(profile.get("cap_per_digest") or 10)
    items = items[:cap]
    counts: dict[str, int] = {}
    for it in items:
        counts[it["source"]] = counts.get(it["source"], 0) + 1
    return {"items": items, "per_source": results + skipped,
            "counts": counts, "run_id": run_id,
            "resumed": len(skipped)}


# ── A.5: дайджест профиля → существующие слоты брифа/сводки ────────────────

def collect_digest_blocks(profiles=None):
    """Блоки дайджестов для брифа/сводки: один блок на утверждённый
    профиль, элементы — только не сообщённые (reported_items, канал
    collect_digest: пометка — после успешной отправки вызывающей
    стороной), дубли между профилями гасятся, объём ≤ cap_per_digest.

    Возврат (blocks_text, keys, items_count): blocks_text готов к
    дословной вставке (пустая строка — доставлять нечего: пустые
    источники и неутверждённые профили блок не создают); keys — ключи
    реестра для mark_many ПОСЛЕ успешной отправки (№597: сбой отправки
    = «не сообщено» — элемент попадёт в следующий слот).
    """
    from proxy import reported as rpt
    blocks: list[str] = []
    keys: list[str] = []
    seen: set[str] = set()
    total = 0
    for p in (profiles if profiles is not None else cs.load_registry()):
        if not p.get("approved"):
            continue  # действие владельца #1: неутверждённые не доставляются
        pid = str(p.get("profile_id") or "?")
        scan = cs.lz_registry_scan(p)
        fresh = []
        for it in scan["items"]:
            try:
                k = rpt.key_for_url(it.get("url") or "")
            except Exception:  # noqa: BLE001 — реестр не роняет дайджест
                k = ""
            if not k or k in seen or rpt.is_reported(CHANNEL, k):
                continue  # дубль профиля/слота или уже сообщено
            seen.add(k)
            fresh.append((it, k))
            if len(fresh) >= int(p.get("cap_per_digest") or 10):
                break
        if not fresh:
            continue  # пустой прогон в дайджест не попадает
        lines = [f"🔎 Сбор {pid} ({p.get('dept', '?')}) — новых: {len(fresh)}"]
        for it, _k in fresh:
            lines.append(f"- [{it['source']}] {it['title']}")
            lines.append(f"  {it['url']}")
        blocks.append("\n".join(lines))
        keys.extend(k for _it, k in fresh)
        total += len(fresh)
    return "\n\n".join(blocks), keys, total

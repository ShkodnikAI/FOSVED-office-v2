"""SUPPLY-PRICE-1 (наряд #858, A.1/A.5) — журнал исходов ценового дозора.

Каждый захват цены (прогон × источник) оставляет append-only строку NDJSON
на постоянном диске: DATABASE_PATH/shop_price_journal.ndjson (Render —
/var/data, переживает рестарт). Наряд говорит «/app/data» — буквальный путь
в репо другой: постоянный диск офиса задаётся DATABASE_PATH (entrypoint.sh
экспортирует /var/data; Dockerfile:142 «Постоянные диски Render: /var/data
(DATABASE_PATH)»). Следуем конвенции репо (compaction.py TOOL_OUTPUT_DIR —
тот же паттерн), отклонение оговорено в отчёте наряда.

Строка — поля в фиксированном порядке (наряд A.1):
  ts_iso, run_id, position_id, source, url,
  outcome ∈ {ok, partial, empty, blocked, error},
  reason, http_status, fetched_bytes, duration_s, offers_count,
  warnings[], completeness (null при неполном обходе → warning
  completeness_unverified добавляется здесь, в журнале).

Секрет-гейт (наряд A.1): строка с токеноподобной подстрокой не пишется
как есть — заменяется на outcome=error, reason=secret_in_report; url
обрезается до scheme://host/path (query/fragment выбрасываются), reason
затирается. Два контура обнаружения, оба существующие:
  1. FO-022 (proxy/redact.known_secret_values) — литеральные значения
     известных секретов (env *_API_KEY/*_TOKEN/... ≥8 симв.);
  2. credential-паттерны в самом тексте: ?token=/api_key=/key=/secret=/
     password=/access_token= с непустым значением, «Bearer …»,
     длинные (≥24) hex/base64-подобные хвосты после key-подобного слова.
Порог «не пишется как есть» — замена, не пропуск: след исхода остаётся
в журнале (диагностика), секрет — нет.

Resume (наряд A.1): повторный прогон с тем же run_id пропускает источники
с outcome=ok — ok_sources_for_run() читает журнал, enqueue_price_watch
(#858 A.3) отфильтровывает их из пакета.

Экспорт моста АСС-3.3 (наряд A.5, схема — docs/price-watch-acc-bridge.md):
export_for_acc() берёт строки журнала outcome ∈ {ok, partial}, для каждой
подбирает офферы этого источника из result_json заданий price_watch того
же run_id (совпадение offer.url == source.url), среди офферов с разобранной
фасовкой берёт самый дешёвый → price_byn, pack, price_per_unit_byn;
без разобранной фасовки источник уходит в excluded с причиной
pack_unparsed (правила разбора — proxy/shop_price_parse.py, АСС-3.1).
"""
import json
import logging
import os
import re
from datetime import datetime, timezone

log = logging.getLogger("shop_price_journal")

JOURNAL_FILENAME = "shop_price_journal.ndjson"

OUTCOMES = ("ok", "partial", "empty", "blocked", "error")

# Порядок полей строки — ровно как в наряде A.1 (читаемость глазами важнее
# компактности: журнал открывают человеком при разборе исходов).
JOURNAL_FIELDS = (
    "ts_iso", "run_id", "position_id", "source", "url",
    "outcome", "reason", "http_status", "fetched_bytes", "duration_s",
    "offers_count", "warnings", "completeness",
)

WARN_COMPLETENESS = "completeness_unverified"
REASON_SECRET = "secret_in_report"

# ── секрет-гейт ──────────────────────────────────────────────────────────
_CRED_PARAM_RE = re.compile(
    r"(?i)[?&#](?:token|access_token|api_key|apikey|key|secret|password|passwd)"
    r"=([^&\s\"']+)")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}")
# длинный (≥24) непрерывный hex/base64url-хвост — кандидат в токены
_LIKELY_SECRET_RE = re.compile(r"[A-Za-z0-9_\-]{24,}")

_URL_SPLIT_RE = re.compile(r"^(https?://[^?#]+)")


def _contains_secret(text):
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
        except Exception as e:  # noqa: BLE001 — редакт-модуль может не импортироваться (тесты без БД); гейт не роняет журнал
            log.warning("secret-gate: known_secret_values недоступен: %s", e)
    return False


def _sanitize_url(url):
    m = _URL_SPLIT_RE.match(str(url or ""))
    return m.group(1) if m else "[REDACTED]"


def journal_path():
    """Путь журнала на постоянном диске (DATABASE_PATH; дефолт ./data —
    тот же фолбэк, что compaction.py TOOL_OUTPUT_DIR)."""
    return os.path.join(os.environ.get("DATABASE_PATH", "./data"),
                        JOURNAL_FILENAME)


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_row(row, ts_iso):
    """Привести строку к схеме A.1. Возвращает (row, secret: bool)."""
    r = {k: None for k in JOURNAL_FIELDS}
    r["ts_iso"] = str(row.get("ts_iso") or ts_iso)
    r["run_id"] = str(row.get("run_id") or "")
    r["position_id"] = str(row.get("position_id") or "")
    r["source"] = str(row.get("source") or "")
    r["url"] = str(row.get("url") or "")
    outcome = str(row.get("outcome") or "")
    r["outcome"] = outcome if outcome in OUTCOMES else "error"
    if outcome and outcome not in OUTCOMES:
        r["reason"] = f"unknown_outcome:{outcome}"
    else:
        r["reason"] = str(row.get("reason") or "")
    for k in ("http_status", "fetched_bytes"):
        try:
            r[k] = int(row.get(k)) if row.get(k) is not None else None
        except (TypeError, ValueError):
            r[k] = None
    try:
        r["duration_s"] = (float(row["duration_s"])
                           if row.get("duration_s") is not None else None)
    except (TypeError, ValueError):
        r["duration_s"] = None
    try:
        r["offers_count"] = (int(row["offers_count"])
                             if row.get("offers_count") is not None else 0)
    except (TypeError, ValueError):
        r["offers_count"] = 0
    warnings = row.get("warnings")
    r["warnings"] = [str(w) for w in warnings if str(w).strip()] \
        if isinstance(warnings, list) else []
    completeness = row.get("completeness")
    if isinstance(completeness, (int, float)) and not isinstance(completeness, bool):
        r["completeness"] = float(completeness)
    else:
        r["completeness"] = None
        if WARN_COMPLETENESS not in r["warnings"]:  # неполный обход — честный warning (наряд A.1)
            r["warnings"].append(WARN_COMPLETENESS)
    secret = _contains_secret(r["url"]) or _contains_secret(r["reason"])
    if secret:
        r["url"] = _sanitize_url(r["url"])
        r["reason"] = REASON_SECRET
        r["outcome"] = "error"
    return r, secret


def append_run_rows(rows):
    """Записать строки прогона (append-only). Возвращает сводку записи.

    Журнал не бросает исключений наружу вызывающего конвейера приёма:
    OSError → {"written": 0, "error": ...} (исход всё равно виден в
    result_json/audit_log — журнал не единственный след, но падение
    приёма результата из-за диска недопустимо, паттерн shop_supply._audit).
    """
    ts_iso = _now_iso()
    written, replaced, error = 0, 0, None
    try:
        os.makedirs(os.path.dirname(journal_path()), exist_ok=True)
        with open(journal_path(), "a", encoding="utf-8") as f:
            for raw in rows or []:
                r, was_secret = _normalize_row(raw, ts_iso)
                if was_secret:
                    replaced += 1
                f.write(json.dumps({k: r[k] for k in JOURNAL_FIELDS},
                                   ensure_ascii=False) + "\n")
                written += 1
    except OSError as e:
        log.warning("price-journal: запись не удалась: %s", e)
        error = str(e)
    return {"written": written, "replaced_secret": replaced,
            "error": error, "path": journal_path()}


def read_rows(run_id=None, outcome=None, tail=500):
    """Прочитать строки журнала (новые последними). Фильтры опциональны."""
    path = journal_path()
    if not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        log.warning("price-journal: чтение не удалось: %s", e)
        return []
    for line in lines[-int(tail):]:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # битая строка не роняет чтение журнала
        if run_id is not None and row.get("run_id") != run_id:
            continue
        if outcome is not None and row.get("outcome") != outcome:
            continue
        out.append(row)
    return out


def ok_sources_for_run(run_id):
    """Источники с outcome=ok в этом run_id — для resume (наряд A.1)."""
    return {(r.get("source"), r.get("url"))
            for r in read_rows(run_id=run_id, outcome="ok", tail=10000)}


def export_for_acc(run_id=None):
    """Экспорт моста АСС-3.3 (наряд A.5): журнал ⋈ офферы result_json.

    Возвращает {"rows": [...], "excluded": [...]}. rows — источник-страница
    для калькулятора цен АСС: url, fetched_at, price_byn, pack,
    price_per_unit_byn, outcome. Офферы подбираются из result_json заданий
    price_watch того же run_id по offer.url == source.url; среди офферов
    с разобранной фасовкой берётся самый дешёвый (цена и фасовка — из ОДНОГО
    оффера, цена за единицу честная). Фасовка не разобрана → excluded
    (pack_unparsed); офферов нет → excluded (empty_offers); цены нет →
    excluded (price_unparsed). Исходы blocked/error в rows не попадают.
    """
    from proxy.shop_price_parse import parse_pack, price_per_unit
    rows = read_rows(run_id=run_id, outcome=None, tail=10000)
    offers_by_url = {}
    if rows:
        offers_by_url = _offers_for_runs({r.get("run_id") for r in rows if r.get("run_id")})
    out, excluded = [], []
    for r in rows:
        if r.get("outcome") not in ("ok", "partial"):
            continue
        src_offers = offers_by_url.get((r.get("run_id"), r.get("url"))) or []
        if not src_offers:
            excluded.append({"url": r.get("url"), "outcome": r.get("outcome"),
                             "reason": "empty_offers"})
            continue
        cands, any_price = [], False
        for o in src_offers:
            price = o.get("price_byn")
            if not isinstance(price, (int, float)) or isinstance(price, bool):
                continue
            any_price = True
            pk = parse_pack(o.get("title") or o.get("name") or "")
            if pk["ok"]:
                cands.append((float(price), pk))
        if not cands:
            excluded.append({"url": r.get("url"), "outcome": r.get("outcome"),
                             "reason": "pack_unparsed" if any_price
                             else "price_unparsed"})
            continue
        cands.sort(key=lambda t: t[0])
        price, pk = cands[0]
        out.append({
            "url": r.get("url"),
            "fetched_at": r.get("ts_iso"),
            "price_byn": round(price, 2),
            "pack": f"{pk['pack_qty']:g} {pk['pack_unit']}",
            "price_per_unit_byn": round(price_per_unit(price, pk["pack_qty"]), 4),
            "outcome": r.get("outcome"),
            "run_id": r.get("run_id"),
            "position_id": r.get("position_id"),
            "source": r.get("source"),
        })
    return {"rows": out, "excluded": excluded}


def _offers_for_runs(run_ids):
    """Офферы result_json заданий price_watch по (run_id, offer.url).

    Оффер ссылается на страницу источника своим url (снабженец возвращается
    с той же страницы, что и исход источника) — совпадение точное; оффер
    без url не участвует в экспорте (см. docs/price-watch-acc-bridge.md).
    """
    from proxy.core import _query
    out = {}
    try:
        rows = _query(
            "SELECT result_json FROM shop_supply_queue WHERE type='price_watch' "
            "AND result_json IS NOT NULL ORDER BY rowid DESC LIMIT 200", fetch=True)
    except Exception as e:  # noqa: BLE001 — БД может отсутствовать; экспорт вернёт пустоту, не упадёт
        log.warning("price-journal: очередь недоступна для экспорта: %s", e)
        return out
    for row in rows or []:
        try:
            payload = json.loads(row["result_json"] or "{}")
        except (ValueError, TypeError):
            continue
        run_id = payload.get("run_id")
        if run_id not in run_ids:
            continue
        for o in payload.get("offers") or []:
            if isinstance(o, dict) and o.get("url"):
                out.setdefault((run_id, o["url"]), []).append(o)
    return out

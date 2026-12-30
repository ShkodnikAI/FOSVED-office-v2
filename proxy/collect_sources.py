#!/usr/bin/env python3
"""proxy/collect_sources.py — INFO-PIPELINE-1 (наряд #860, A.2):
детерминированные адаптеры источников сбора поверх ЛЗ.

Один конвейер, много профилей: rss / json_api / db_view — все приводятся
к стандартному контракту `lz_sources` {source, title, url, published,
meta, summary} (контракт сохранён, lz_api_scan не переписывается —
«Не переписываем lz_api_scan ломающим образом», наряд). LLM не
используется (№1302): только RSS/Atom-XML, JSON-API по mapping и
read-only чтение уже собранного.

Правило устава ЛЗ «НЕ придумывай ссылки» (library/lz.md): элемент без
URL в выдачу не попадает и помечается warning `source_missing`
(по образцу #860 A.4 / #858 A.4).

Инкремент: элементы с датой старше `since` (YYYY-MM-DD) отсекаются.
Дедуп по URL в окне вызова скана. Трассировка экономии токенов —
FO-004-трейс `lz_registry_scan` по образцу lz_api_scan.

Статусы источника для журнала A.3 (строки collect):
  ok — элементы получены; empty — источник отвечен, но пуст;
  partial — получены, но часть элементов без URL (warnings не пуст);
  blocked — источник запретил доступ (HTTP 401/403/429);
  error — сеть/XML/JSON не разобрались.

Границы: сеть только здесь (proxy-слой, Guardian-заперты http_* для
департаментов не нарушаются); shop_* и контракт снабженца не трогаются
(db_view=price_journal только читает NDJSON-журнал #858).
"""
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from proxy.core import log, http_requests, _write_llm_trace

_UA = {"User-Agent": "FOSVED-Office-Collect/1.0 (deterministic collect scan)"}

ITEM_KEYS = ("source", "title", "url", "published", "meta", "summary")
WARN_SOURCE_MISSING = "source_missing"
WARN_COMPLETENESS = "completeness_unverified"

_BLOCKED_CODES = {401, 403, 429}

_DB_VIEWS = ("news_cache", "lz_channels", "price_journal")
_JOURNAL_FILENAME = "shop_price_journal.ndjson"  # журнал #858 (A.5 моста)

_URL_SPLIT_RE = re.compile(r"^(https?://[^?#]+)")


def _mk_item(source, title, url, published="", meta="", summary=""):
    return {"source": str(source), "title": str(title or "")[:200],
            "url": str(url or "").strip(),
            "published": str(published or "")[:10],
            "meta": str(meta or "")[:120],
            "summary": str(summary or "")[:300]}


def _dedup(items):
    """Дедуп по URL в окне вызова; элементы без URL не проходят
    (устав ЛЗ), но учитываются как warnings вызывающей стороной."""
    seen, out = set(), []
    for it in items:
        url = it.get("url")
        if not url:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(it)
    return out


# ── RSS/Atom-адаптер ────────────────────────────────────────────────────────

def parse_feed(text, source_id, since=None, max_items=12):
    """Разбор Atom/RSS2.0 из строки. Возврат (items, warnings) или None
    на невалидном XML (адаптер переводит это в status=error)."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        log.warning("collect_sources: %s XML не разобран: %s", source_id, e)
        return None
    is_atom = root.tag.rsplit("}", 1)[-1] == "feed"
    ns = {"a": "http://www.w3.org/2005/Atom"} if is_atom else {}
    entries = (root.findall("a:entry", ns) if is_atom
               else root.findall("channel/item"))
    items, warnings = [], []
    for e in entries:
        if is_atom:
            title = (e.findtext("a:title", "", ns) or "").strip()
            link = ""
            for l in e.findall("a:link", ns):
                if l.get("rel") in (None, "", "alternate"):
                    link = (l.get("href") or "").strip()
                    if link:
                        break
            pub = (e.findtext("a:published", "", ns)
                   or e.findtext("a:updated", "", ns) or "")[:10]
            summary = re.sub(r"\s+", " ", e.findtext("a:summary", "", ns)
                             or e.findtext("a:content", "", ns) or "").strip()
        else:
            title = (e.findtext("title") or "").strip()
            link = (e.findtext("link") or "").strip()
            pub = (e.findtext("pubDate") or e.findtext("dc:date") or "")[:10]
            summary = re.sub(r"\s+", " ", e.findtext("description")
                             or "").strip()
        if since and pub and pub < since:
            continue
        if not link:
            # «НЕ придумывай ссылки»: элемент без URL не попадает
            warnings.append(WARN_SOURCE_MISSING)
            continue
        items.append(_mk_item(source_id, title, link, pub, "", summary[:300]))
        if len(items) >= max_items:
            break
    return _dedup(items), warnings


def fetch_rss(url, source_id, since=None, max_items=12):
    """HTTP+parse одним шагом. Возврат (items, warnings, http_status) или
    (None, [причина], http_status) на сбое."""
    resp = http_requests.get(url, headers=_UA, timeout=15)
    if resp.status_code in _BLOCKED_CODES:
        return None, ["источник запретил доступ"], resp.status_code
    resp.raise_for_status()
    parsed = parse_feed(resp.text, source_id, since=since,
                        max_items=max_items)
    if parsed is None:
        return None, ["XML не разобран"], resp.status_code
    items, warnings = parsed
    return items, warnings, resp.status_code


# ── JSON-API-адаптер (тонкий, поля по mapping профиля) ─────────────────────

def fetch_json_api(url, source_id, mapping, since=None, max_items=12):
    resp = http_requests.get(url, headers=_UA, timeout=15)
    if resp.status_code in _BLOCKED_CODES:
        return None, ["источник запретил доступ"], resp.status_code
    resp.raise_for_status()
    data = resp.json()
    path = str(mapping.get("items_path") or "")
    for part in filter(None, path.split(".")):
        data = data.get(part) if isinstance(data, dict) else None
    if isinstance(data, dict):
        data = data.get(str(mapping.get("items_key") or "items"), [])
    if not isinstance(data, list):
        return None, ["items_path не привёл к списку"], resp.status_code
    f_title = str(mapping.get("title") or "title")
    f_url = str(mapping.get("url") or "url")
    f_pub = str(mapping.get("published") or mapping.get("date_field")
                or "published")
    f_summary = str(mapping.get("summary") or "summary")
    f_meta = str(mapping.get("meta") or "meta")
    items, warnings = [], []
    for row in data:
        if not isinstance(row, dict):
            continue
        pub = str(row.get(f_pub) or "")[:10]
        if since and pub and pub < since:
            continue
        url_v = str(row.get(f_url) or "").strip()
        if not url_v:
            warnings.append(WARN_SOURCE_MISSING)
            continue
        items.append(_mk_item(source_id, row.get(f_title), url_v, pub,
                              str(row.get(f_meta) or "")[:120],
                              str(row.get(f_summary) or "")[:300]))
        if len(items) >= max_items:
            break
    return _dedup(items), warnings, resp.status_code


# ── db_view: читаем уже собранное, сеть не дёргается ───────────────────────

def _db_file():
    return os.path.join(os.environ.get("DATABASE_PATH", "./data"),
                        "fosved.db")


def fetch_db_view(view, max_items=12):
    """news_cache / lz_channels (read-only sqlite) или price_journal
    (NDJSON-журнал #858). Возврат (items, warnings)."""
    if view not in _DB_VIEWS:
        return None, ["неизвестный view"]
    if view == "price_journal":
        path = os.path.join(os.environ.get("DATABASE_PATH", "./data"),
                            _JOURNAL_FILENAME)
        if not os.path.exists(path):
            return [], []
        rows = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        items = []
        for r in reversed(rows):
            url = str(r.get("url") or "").strip()
            if not url:
                continue
            items.append(_mk_item(
                "price_journal",
                f"{r.get('position_id', '?')} @ {r.get('source', '?')}",
                url, str(r.get("ts_iso") or r.get("fetched_at") or "")[:10],
                f"outcome={r.get('outcome', '?')}", ""))
            if len(items) >= max_items:
                break
        return items, []
    db = _db_file()
    if not os.path.exists(db):
        return [], []
    import sqlite3
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        if view == "news_cache":
            rows = con.execute(
                "SELECT source, title, summary, url, published "
                "FROM news_cache ORDER BY rowid DESC LIMIT ?",
                (max_items,)).fetchall()
        else:  # lz_channels: (id, category, channel_id, status)
            rows = con.execute(
                "SELECT category, channel_id, status FROM lz_channels "
                "LIMIT ?", (max_items,)).fetchall()
    finally:
        con.close()
    items, warnings = [], []
    for r in rows:
        if view == "news_cache":
            source, title, summary, url, pub = r
            summary = str(summary or "")[:300]
        else:
            # канал TG: url собирается детерминированно из @username
            source, title, summary = "lz_channel", str(r[0] or ""), ""
            cid = str(r[1] or "").strip()
            url = (f"https://t.me/{cid.lstrip('@')}"
                   if cid.startswith("@") else "")
            pub = ""
        url = str(url or "").strip()
        if not url:
            warnings.append(WARN_SOURCE_MISSING)
            continue
        items.append(_mk_item(source, title, url, pub, "", summary))
    return items, warnings


# ── Скан профиля реестра A.1 ────────────────────────────────────────────────

def _scan_one_source(src, since):
    """Один источник профиля → {source_id, kind, status, items,
    warnings, http_status, duration_s}. Статусы — см. докстринг модуля."""
    sid = str(src.get("source_id"))
    kind = src.get("kind")
    max_items = int(src.get("max_items", 8))
    t0 = time.monotonic()
    http_status = None
    try:
        if kind == "rss":
            res = fetch_rss(src.get("url"), sid, since=since,
                            max_items=max_items)
            items, warnings, http_status = res
            if items is None:
                status = ("blocked" if "запретил" in (warnings[0] if warnings
                                                      else "") else "error")
                items = []
            else:
                status = "ok"
        elif kind == "json_api":
            items, warnings, http_status = fetch_json_api(
                src.get("url"), sid, src.get("mapping") or {}, since=since,
                max_items=max_items)
            if items is None:
                status = ("blocked" if "запретил" in (warnings[0] if warnings
                                                      else "") else "error")
                items = []
            else:
                status = "ok"
        else:  # db_view
            items, warnings = fetch_db_view(src.get("view"),
                                            max_items=max_items)
            if items is None:
                items, status = [], "error"
            else:
                status = "ok"
    except Exception as e:  # noqa: BLE001 — источник не роняет скан
        log.warning("collect_sources: %s не собран: %s", sid, e)
        items, warnings, status = [], [str(e)[:120]], "error"
    duration_s = round(time.monotonic() - t0, 3)
    if status == "ok":
        if not items:
            status = "empty"
        elif warnings:
            status = "partial"
    return {"source_id": sid, "kind": kind, "status": status,
            "items": items, "warnings": warnings,
            "http_status": http_status, "duration_s": duration_s}


def lz_registry_scan(profile, since=None):
    """Скан одного профиля реестра A.1. approved-гейт — у вызывающей
    стороны (до утверждения владельцем профили в расписание не встают).
    Возврат: {items, text, per_source, counts, warnings, latency_ms,
    est_tokens_saved, trace_id} — контракт вывода как у lz_api_scan,
    плюс per_source для журнала A.3."""
    t0 = time.monotonic()
    per_source = []
    all_warnings = []
    for src in (profile.get("sources") or []):
        res = _scan_one_source(src, since)
        per_source.append(res)
    items = _dedup([it for r in per_source for it in r["items"]])
    cap = int(profile.get("cap_per_digest") or 10)
    items = items[:cap]
    counts = {}
    for it in items:
        counts[it["source"]] = counts.get(it["source"], 0) + 1
    lines = []
    for it in items:
        head = f"- [{it['source']}] {it['title']}"
        if it.get("published"):
            head += f" [{it['published']}]"
        lines.append(head)
        lines.append(f"  {it['url']}")
    text = "\n".join(lines)
    latency_ms = int((time.monotonic() - t0) * 1000)
    compact_tokens = len(text) // 2
    raw_estimate = sum((len(it.get("summary", "")) + len(it.get("title", ""))
                        * 3 + 150) for it in items) // 2
    est_tokens_saved = max(0, raw_estimate - compact_tokens)
    trace_id = f"lzreg{int(time.monotonic() * 1e6) % 10**10:010d}"
    try:
        _write_llm_trace({
            "trace_id": trace_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "trace_type": "lz_registry_scan",
            "gen_ai.system": "registry-sources",
            "gen_ai.request.model": "rss+json-api+db-view",
            "gen_ai.usage.input_tokens": 0,
            "gen_ai.usage.output_tokens": 0,
            "latency_ms": latency_ms,
            "dept": profile.get("dept", "?"),
            "ok": True,
            "items_fetched": len(items),
            "counts": counts,
            "compact_tokens_to_llm": compact_tokens,
            "est_tokens_saved": est_tokens_saved,
        })
    except Exception as e:  # noqa: BLE001 — трейс не роняет скан
        log.warning("lz_registry_scan trace failed: %s", e)
    return {"items": items, "text": text, "per_source": per_source,
            "counts": counts, "warnings": all_warnings,
            "latency_ms": latency_ms,
            "est_tokens_saved": est_tokens_saved, "trace_id": trace_id}


def load_registry(path=None):
    """Загрузка реестра A.1 (список профилей). Сами профили не мутируем."""
    p = path or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "collect_profiles.json")
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    profiles = data.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError(f"реестр {p}: profiles не список")
    return profiles

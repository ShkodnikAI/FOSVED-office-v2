"""FO-008: транспорт ч.1 — оригинальные эндпоинты прокси (health..extract-document).

Вырезано из llm_proxy.py вербатим (стренглер, шаг 4a; наряд #68, стоп-гейт SG-F2).
"""
import os
import re
import json
import time
import uuid
import base64
import hashlib
import html as html_lib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import doc_extract

from flask import request, jsonify, Response

# #712 MEM-1 (P0) A.1: RSS до/после git-subprocess (учёт памяти, proxy/mem_sampler.py)
from proxy.mem_sampler import run_tracked
from proxy import ingress_queue as _ingress_q  # #820 INGRESS-1: UNKNOWN-гвард отправки

from proxy.core import (
    app, log, http_requests,
    _query, _log_audit, _log_error, _write_llm_trace, _get_setting,
    get_secret, set_secret, delete_secret, _has_db_override, INTEGRATIONS_REGISTRY,
    DB_PATH, DB_FILE, BASE_DIR, LIB_DIR, CFG_DIR, API_SECRET, RENDER_URL,
    _internal_auth_headers,
    _chain_step_json,
    TELEGRAM_BOT_TOKEN, TELEGRAM_ARCHIVE_CHANNEL_ID,
    memory, require_telegram, _TG_BOOTSTRAP_PAGE, _verify_init_data, _verify_webhook_secret,
    auto_enrich, _has_enricher, _auto_enrich_fn,
    detect_dept, detect_dept_ranking, get_dept_prompt, CONDENSED_PROMPTS, FORMAT_INSTRUCTION, COMMAND_DEPT,
    DEPT_COLORS, DEPT_NAMES, DEPT_HASHTAGS,
)
from proxy.providers import (
    PROVIDERS, TOKEN_COSTS, PROVIDER_MAX_TOKENS, COMBO_CHAINS,
    _breaker, _cfg_cache, call_llm, _call_single_provider, _generate_image,
    _IMG_DIR, _ALLOWED_SIZES,
)
from proxy.telegram import (
    tg_status, tg_send_long, tg_split_long,
    _MARKER_EMOJI, _ALL_EMOJI, _escape_mdv2, _tg_send_formatted,
    _tg_send_message, _tg_send_voice, _tg_send_report_with_button,
    _tg_get_file, _tg_download_file, _tg_get_file_info, _tg_send_photo, _tg_send_document,
    _safe_filename_part, _send_chat_action_loop, _tg_send_chat_action,
    _send_rich_draft_loop, _rich_draft_finalize,
)
from proxy.reports import (
    html_lib_escape, strip_html_for_archive, _html_base, _dept_header,
    _status_icon, _dept_kpis, _build_action_bar, ARCHIVE_MONTHS_RU,
    _browse_page, _evidence_badges_css, doc_action_token, doc_token_verify,
    miniapp_back_bar,
)

# ══════════════════════════════════════════════════════════════════════
#  ROUTES — ORIGINAL ENDPOINTS
# ══════════════════════════════════════════════════════════════════════

@app.get("/health")
def health():
    # FO-022: failure buckets за 24 ч (из трейсов FO-004, переживают рестарт)
    # + активные квотные кулдауны 429 + long-cooldown (notFound/forbidden).
    from proxy.resilience import buckets_last_24h, quota_status, provider_long_cooldown
    from proxy.providers import PROVIDERS as _PROV_ALL
    cooldowns = {}
    for p in _PROV_ALL:
        reason = provider_long_cooldown(p)
        if reason:
            cooldowns[p] = reason
    return jsonify({
        "status": "ok",
        "circuit_breaker": _breaker.status(),
        "combos": list(COMBO_CHAINS.keys()),
        "failure_buckets_24h": buckets_last_24h(),
        "quota_cooldowns": quota_status(),
        "provider_cooldowns": cooldowns,
    })

# ── FO-037 C.1: статическое превью (файлы из репозитория напрямую, без процессов) ──
# Query-роут (§9 ТЗ: path-стиль /preview/<project>/<repo>/<path> не работает
# на exact-match диспетчере mlog — v1 query-эквивалент, перевод после №283).
_PREVIEW_MIME = {
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
    "css": "text/css; charset=utf-8", "js": "application/javascript; charset=utf-8",
    "mjs": "application/javascript; charset=utf-8", "json": "application/json; charset=utf-8",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "svg": "image/svg+xml", "ico": "image/x-icon", "txt": "text/plain; charset=utf-8",
    "md": "text/plain; charset=utf-8", "pdf": "application/pdf", "webp": "image/webp",
}
_PREVIEW_PATH_RE = re.compile(r"^[a-zA-Z0-9._/-]+$")

@app.get("/preview")
def preview_file():
    """Статическое превью файла из FORGE-репозитория: git show из bare,
    без процессов, без сети. Protected (C.2). Контент-Type по расширению."""
    import subprocess
    project = request.args.get("project", "")
    repo = request.args.get("repo", "")
    path = request.args.get("path", "")
    ref = request.args.get("ref", "main")
    if not re.match(r"^[a-z0-9-]{2,40}$", project) or not re.match(r"^[a-z0-9-]{2,40}$", repo):
        return jsonify({"error": "invalid project/repo"}), 400
    if not path or len(path) > 400 or path.startswith("/") or ".." in path or not _PREVIEW_PATH_RE.match(path):
        return jsonify({"error": "invalid path"}), 400
    if not re.match(r"^[a-zA-Z0-9._/~^-]{1,120}$", ref) or ref.startswith("-"):
        return jsonify({"error": "invalid ref"}), 400
    repos_dir = os.environ.get("FORGE_REPOS_DIR", "/var/forge/repos")
    bare = os.path.join(repos_dir, "forge", "repos", f"{repo}.git")
    if not os.path.isdir(bare):
        return jsonify({"error": "repo not found"}), 404
    try:
        res = run_tracked(
            ["git", "-C", bare, "show", f"{ref}:{path}"],
            capture_output=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "git timeout"}), 504
    if res.returncode != 0:
        return jsonify({"error": "file not found"}), 404
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    mime = _PREVIEW_MIME.get(ext, "application/octet-stream")
    return Response(res.stdout, mimetype=mime.split(";")[0], headers={"Content-Type": mime})

@app.get("/now-time")
def now_time_endpoint():
    """Return current date/time in human-readable form for Yana prompt injection.
    Timezone: Europe/Minsk (UTC+3 year-round) — configured via TZ env var."""
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo("Europe/Minsk")
    except Exception:
        tz = ZoneInfo("UTC")
    now = datetime.now(tz)
    weekdays_ru = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    months_ru = ["января", "февраля", "марта", "апреля", "мая", "июня",
                  "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    human = (f"{now.day} {months_ru[now.month-1]} {now.year}, "
             f"{weekdays_ru[now.weekday()]}, "
             f"{now.strftime('%H:%M')}")
    return jsonify({"time": human, "iso": now.isoformat(), "unix": now.timestamp()})

# ── Weather cache (30 min) ──
_weather_cache = {"text": "", "ts": 0.0}

@app.get("/now-weather")
def now_weather_endpoint():
    """Return current weather for Minsk. Cached 30 min."""
    import time as _time
    now = _time.time()
    if _weather_cache["text"] and (now - _weather_cache["ts"]) < 1800:
        return jsonify({"weather": _weather_cache["text"]})
    try:
        r1 = http_requests.get("https://wttr.in/Minsk?format=%C+%t+%w+%h&lang=ru", timeout=10)
        r2 = http_requests.get("https://wttr.in/Minsk?format=3&lang=ru", timeout=10)
        parts = []
        if r1.ok:
            parts.append(r1.text.strip())
        if r2.ok:
            parts.append(r2.text.strip())
        weather = " | ".join(parts) if parts else "Погода недоступна"
    except Exception:
        weather = "Погода недоступна"
    _weather_cache["text"] = weather
    _weather_cache["ts"] = now
    return jsonify({"weather": weather})

@app.post("/detect-dept")
def detect_dept_endpoint():
    d = request.get_json(force=True)
    text = d.get("text", "")
    dept = detect_dept(text)
    return jsonify({"dept": dept})

@app.post("/detect-dept/scores")
def detect_dept_scores_endpoint():
    """#638 A.2: тот же боевой скоринг маршрутизации, но с полным рейтингом
    отделов — источник программной спорности кандидатов разметки
    (два и более отделов с близким счётом; пустой рейтинг = дефолт)."""
    d = request.get_json(force=True)
    text = d.get("text", "")
    dept, ranking = detect_dept_ranking(text)
    return jsonify({"dept": dept, "ranking": ranking})

@app.post("/ask")
def ask():
    d = request.get_json(force=True)
    dept = d.get("dept", "yana")
    messages = d.get("messages", [])
    model_ov = d.get("model")
    # DEBUG: log system prompt to find FORMAT_INSTRUCTION source
    for m in messages:
        if m.get("role") == "system":
            sys_text = m.get("content", "")
            has_format = "ФОРМАТ ОТВЕТА" in sys_text or "Слой 1" in sys_text
            log.info(f"ASK dept={dept} sys_len={len(sys_text)} has_format={has_format} first200={sys_text[:200]}")
            if has_format:
                # Find exactly where FORMAT_INSTRUCTION appears
                idx = sys_text.find("ФОРМАТ ОТВЕТА")
                if idx < 0: idx = sys_text.find("Слой 1")
                log.info(f"FORMAT found at char {idx}, context: ...{sys_text[max(0,idx-50):idx+100]}...")
    if not messages:
        return jsonify({"reply": "[Oshibka] Net soobshenii", "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0}), 400

    # FO-013 фаза 1: жизнь в чате в первые 2 секунды — typing сразу после
    # приёма задачи + статус маршрутизации (анти-спам внутри tg_status).
    # #817 TG-RICH-1 (пилот Yana, D2): вместо typing-обхода — стриминг-черновик
    # sendRichMessageDraft (Bot API 10.1). Старый клиент (метод недоступен) —
    # фолбэк на sendChatAction без потерь (DoD). Остальные департаменты —
    # прежний FO-013-путь (раскатка rich — по итогам пилота Yana).
    chat_id = d.get("chat_id") or d.get("user_id") or ""
    stop_typing = None
    stop_rich = None
    if chat_id:
        route_text = f"Маршрутизирую в {DEPT_NAMES.get(dept, dept)}…"
        if dept == "yana":
            try:
                stop_rich = _send_rich_draft_loop(str(chat_id), route_text)
            except Exception as e:  # noqa: BLE001 — rich-слой не рвёт /ask
                _log_error(f"rich draft loop start failed: {type(e).__name__}",
                           source="ask", kind="external")
                stop_rich = None
            if stop_rich is None:
                try:
                    stop_typing = _send_chat_action_loop(str(chat_id))
                except Exception as e:
                    _log_error(f"typing loop start failed: {e}", source="ask", kind="external")
        else:
            try:
                stop_typing = _send_chat_action_loop(str(chat_id))
            except Exception as e:
                _log_error(f"typing loop start failed: {e}", source="ask", kind="external")
        tg_status(chat_id, route_text, dept=dept)

    try:
        # FO-016: chat_id пробрасывается — компакция пишет запись-заготовку
        # Part #83 ({"part_type":"compaction"}) в dialog_history
        # #827 BUDGET-1: tools — инструменты вызова на границе прокси
        # (валидация списка; финальный вызов при исчерпании бюджета их
        # не пропускает — fail-closed в budget_soft).
        tools = d.get("tools")
        if tools is not None and not isinstance(tools, list):
            return jsonify({"reply": "[Oshibka] tools must be a list",
                            "provider": None, "model": None, "tokens_in": 0,
                            "tokens_out": 0}), 400
        result = call_llm(dept, messages, model_ov, chat_id=chat_id, tools=tools,
                          max_tokens=d.get("max_tokens"))  # #829: output-cap пинует impl
    finally:
        if stop_typing is not None:
            stop_typing.set()
        if stop_rich is not None:
            # #817: гасим индикатор генерации ДО доставки финала (финальное
            # сообщение уходит вызывающим — mlog /tg-send / SendReport)
            _rich_draft_finalize(str(chat_id), stop_rich)
    if dept == "osp" and "reply" in result:
        import re as _re
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI
        try:
            _tz = _ZI("Europe/Minsk")
        except Exception:
            _tz = _ZI("UTC")
        _today = _dt.now(_tz).strftime("%Y-%m-%d")
        _reply = result["reply"]
        _reply = _re.sub(
            r'(Дата препарирования:\s*)\d{4}-\d{2}-\d{2}',
            r'\g<1>' + _today, _reply
        )
        _reply = _re.sub(
            r'(Сейчас:\s*)\d{4}-\d{2}-\d{2}',
            r'\g<1>' + _today, _reply
        )
        _reply = _re.sub(
            r'(Темпоральная якорная точка:\s*Сейчас:\s*)\d{4}-\d{2}-\d{2}',
            r'\g<1>' + _today, _reply
        )
        result["reply"] = _reply
    return jsonify(result)

@app.post("/rate_cmd")
def rate_cmd():
    d = request.get_json(force=True)
    dept, rating = d.get("dept", "yana"), d.get("rating", 0)
    _query("INSERT INTO dept_metrics (dept,metric_name,metric_value,period,created_at) VALUES (?,'satisfaction',?,?,?)", (dept, str(rating), 'daily', datetime.utcnow().isoformat()))
    return jsonify({"status": "ok"})

@app.post("/archive/digest")
def archive_digest():
    # Deprecated: ранее возвращал фейковый digest_id (md5 тела) — дайджест не генерировался.
    # Живой путь — POST /archive/daily-digest (routes_sched.py).
    _log_audit("digest", request.get_json(force=True, silent=True))
    return jsonify({"error": "deprecated: use POST /archive/daily-digest"}), 410



@app.get("/miniapp/<doc_id>")
@app.get("/miniapp/<doc_id>/")
@require_telegram
def miniapp_get(doc_id):
    try:
        return _miniapp_get_inner(doc_id)
    except Exception as e:
        log.error(f"miniapp_get crash for {doc_id}: {e}", exc_info=True)
        return f"<h1>Ошибка рендеринга</h1><p>{html_lib_escape(str(e))}</p><p>ID: {html_lib_escape(doc_id)}</p>", 500

def _miniapp_get_inner(doc_id):
    rows = _query("SELECT html,title,created_at,dept,raw_text FROM miniapp_responses WHERE id=?", (doc_id,), fetch=True)
    if not rows:
        return "<h1>Not found</h1>", 404
    r = rows[0]
    dept = r["dept"] or "admin"
    # Load notes for this doc
    notes_rows = _query("SELECT note_text, created_at FROM miniapp_notes WHERE doc_id=? ORDER BY id", (doc_id,), fetch=True) or []
    notes_html = "".join(f'<div class="note-item"><span>{html_lib_escape(n["note_text"])}</span><span class="note-time">{(n["created_at"] or "")[-8:-3]}</span></div>' for n in notes_rows)
    action_bar = _build_action_bar(dept, doc_id, notes_html)
    # Rich post-processor: enrich any non-trivial raw_text
    raw = r["raw_text"] or ""
    # GRAPH-1: вынимаем блок графика ДО auto_enrich — html_lib.escape внутри
    # него экранирует сырой SVG (< > становятся видимым текстом). Ставим
    # маркер-заглушку, который переживёт экранирование и обогащение
    # (буквы/цифры не трогаются), потом вернём настоящий SVG на его место.
    _chart_placeholder = None
    if "[[CHART]]" in raw and "[[/CHART]]" in raw:
        _cs = raw.index("[[CHART]]")
        _ce = raw.index("[[/CHART]]") + len("[[/CHART]]")
        _chart_placeholder = raw[_cs:_ce]
        raw = raw[:_cs] + "GRAPHONECHARTPLACEHOLDER" + raw[_ce:]
    if raw and len(raw) > 100 and _has_enricher:
        accent = DEPT_COLORS.get(dept, {}).get("accent", "#A8321E")
        try:
            enriched_body = auto_enrich(raw, dept=dept, accent_color=accent)
            if _chart_placeholder:
                enriched_body = enriched_body.replace("GRAPHONECHARTPLACEHOLDER", _chart_placeholder)
        except Exception as e:
            log.warning(f"miniapp enrich failed for {doc_id}: {e}")
            enriched_body = None
        if enriched_body and len(enriched_body) > len(raw) * 0.5:
            # Rebuild full HTML with enriched body
            css_path = BASE_DIR / "report_css.txt"
            css = css_path.read_text() if css_path.exists() else ""
            c = DEPT_COLORS.get(dept, DEPT_COLORS["admin"])
            name = DEPT_NAMES.get(dept, dept)
            title = r["title"] or doc_id
            created = r["created_at"] or ""
            disclaimer = ""
            if dept == "finance":
                disclaimer = '<div class="disclaimer-rich">Не является финансовой консультацией. Обратитесь к лицензированному специалисту.</div>'
            elif dept == "legal":
                disclaimer = '<div class="disclaimer-rich">Не является юридической консультацией. Обратитесь к лицензированному юристу.</div>'
            elif dept == "engineering":
                disclaimer = '<div class="disclaimer-rich">Требует review лицензированного инженера. Не использовать для строительства без проверки.</div>'
            # GRAPH-1: replace [[CHART]]/[[/CHART]] markers with styled div
            enriched_body = enriched_body.replace('[[CHART]]', '<div class="report-chart">').replace('[[/CHART]]', '</div>')
            html = f'''<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>{css}
body {{ font-family:var(--b,'IBM Plex Sans',system-ui,sans-serif); color:var(--ink,#1C1B18); background:var(--paper,#EFEAE0); margin:0; }}
</style></head><body>
{miniapp_back_bar()}
<div class="report-container">
<div class="report-header" style="background:linear-gradient(135deg,{c['start']},{c['end']})">
  <h1>{html_lib_escape(name)}</h1>
  <div class="subtitle">{html_lib_escape(title)}</div>
</div>
<div class="report-meta"><span>ID: {html_lib_escape(doc_id)}</span><span>{html_lib_escape(created)}</span></div>
<div class="report-body">{enriched_body}</div>
{disclaimer}
{action_bar}
</div></body></html>'''
            # #497 A.2: старая подстановка '{{API_SECRET}}' здесь никогда не
            # срабатывала (в f-строке шаблона оставались одинарные скобки) —
            # а после #497 в страницу идёт токен документа, НЕ мастер-ключ.
            return Response(html, mimetype="text/html")
    # Fallback: return stored HTML with action bar injected
    stored_html = r["html"] or ""
    if not stored_html:
        # No stored HTML at all — render raw_text as plain HTML
        raw_fallback = r["raw_text"] or "Отчёт пуст"
        stored_html = f'''<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script></head><body>
<div style="padding:16px;font-family:sans-serif;color:#1C1B18;white-space:pre-wrap">{html_lib_escape(raw_fallback)}</div>
{action_bar}</body></html>'''
    # GRAPH-1: replace [[CHART]]/[[/CHART]] markers in stored HTML too
    stored_html = stored_html.replace('[[CHART]]', '<div class="report-chart">').replace('[[/CHART]]', '</div>')
    # #552 A.1: бар возврата в Mini App — и в fallback-ренере тоже
    if "<body" in stored_html:
        stored_html = stored_html.replace("<body>", "<body>" + miniapp_back_bar(), 1)
    else:
        stored_html = miniapp_back_bar() + stored_html
    if "</body>" in stored_html:
        stored_html = stored_html.replace("</body>", f"{action_bar}</body>")
    # #497 A.2: мастер-ключ в страницу не подставлять (см. комментарий выше) —
    # токен документа уже в action_bar.
    return Response(stored_html, mimetype="text/html")




@app.get("/archive/browse")
@require_telegram
def archive_browse():
    """Browse archived reports: year -> month -> dept -> documents."""
    year = (request.args.get("year") or "").strip()
    month = (request.args.get("month") or "").strip()
    dept = (request.args.get("dept") or "").strip()
    # Preserve tgWebAppData across navigation inside Mini App
    tg = request.args.get("tgWebAppData", "")
    tg_suffix = ("tgWebAppData=" + html_lib.escape(tg, quote=True)) if tg else ""
    try:
        if not year:
            rows = _query(
                "SELECT substr(created_at,1,4) AS y, COUNT(*) AS n FROM miniapp_responses "
                "WHERE created_at IS NOT NULL AND created_at != '' GROUP BY y ORDER BY y DESC",
                (), fetch=True) or []
            items = [{"name": r["y"], "sub": f'{r["n"]} шт.',
                      "href": f'/archive/browse?year={r["y"]}'} for r in rows]
            return _browse_page("Архив", "Годы", items, "", tg_suffix)

        if not month:
            rows = _query(
                "SELECT substr(created_at,6,2) AS m, COUNT(*) AS n FROM miniapp_responses "
                "WHERE substr(created_at,1,4) = ? GROUP BY m ORDER BY m DESC",
                (year,), fetch=True) or []
            items = [{"name": ARCHIVE_MONTHS_RU.get(r["m"], r["m"]), "sub": f'{r["n"]} шт.',
                      "href": f'/archive/browse?year={year}&month={r["m"]}'} for r in rows]
            return _browse_page(year, "Месяцы", items, "/archive/browse", tg_suffix)

        if not dept:
            rows = _query(
                "SELECT dept, COUNT(*) AS n FROM miniapp_responses "
                "WHERE substr(created_at,1,4) = ? AND substr(created_at,6,2) = ? "
                "GROUP BY dept ORDER BY n DESC",
                (year, month), fetch=True) or []
            items = [{"name": r["dept"] or "—", "sub": f'{r["n"]} шт.',
                      "href": f'/archive/browse?year={year}&month={month}&dept={r["dept"]}'}
                     for r in rows]
            return _browse_page(f'{ARCHIVE_MONTHS_RU.get(month, month)} {year}', "Отделы",
                                items, f"/archive/browse?year={year}", tg_suffix)

        rows = _query(
            "SELECT id, title, created_at FROM miniapp_responses "
            "WHERE substr(created_at,1,4) = ? AND substr(created_at,6,2) = ? AND dept = ? "
            "ORDER BY created_at DESC",
            (year, month, dept), fetch=True) or []
        items = [{"name": (r["title"] or r["id"])[:80], "sub": (r["created_at"] or "")[:10],
                  "href": f'/miniapp/{r["id"]}'} for r in rows]
        return _browse_page(f'{dept} · {ARCHIVE_MONTHS_RU.get(month, month)} {year}',
                            "Отчёты", items,
                            f"/archive/browse?year={year}&month={month}", tg_suffix)
    except Exception as e:
        log.error(f"archive_browse error: {e}")
        return _browse_page("Архив", "Ошибка", [], "/archive/browse", tg_suffix), 500


@app.post("/miniapp/note")
def miniapp_note():
    d = request.get_json(force=True)
    # #497 A.3: путь был без проверки доступа — теперь токен документа
    # (та же схема, что у кнопок action-bar) либо мастер-ключ (внутренние).
    denied = _miniapp_doc_authorized(d.get("doc_id", ""))
    if denied is not None:
        return jsonify({"error": "unauthorized"}), denied
    # #498 A.3/A.1: у строки уточнений два действия — «Сохранить заметку»
    # (refine отсутствует/ложь: поведение без изменений) и «Уточнить и
    # пересчитать» (refine: true — отдел перезапускается через существующий
    # диспетчер ChainDispatchDept, новая версия отчёта доставляется владельцу).
    if d.get("refine"):
        return _miniapp_refine(d.get("doc_id", ""), d.get("note_text", ""))
    _query("INSERT INTO miniapp_notes (doc_id,note_text,created_at) VALUES (?,?,?)",
           (d.get("doc_id", ""), d.get("note_text", ""), datetime.utcnow().isoformat()))
    return jsonify({"status": "ok"})


# #498 A.1: перезапуск отдела по уточнению. Путь диспетчеризации —
# существующий mlog-роут /chain/step (127.0.0.1:10001 → ChainDispatchDept
# из dept/chain.mlog), НЕ новый обработчик отдела; тот же путь использует
# fan-out/debate (proxy/chain_parallel.py). Ответ отдела доставляется
# владельцу обычной доставкой (аналог SendReport: документ в
# miniapp_responses + Telegram-сообщение с кнопкой Mini App).
MLOGSERVE_URL = os.environ.get("MLOGSERVE_URL", "http://127.0.0.1:10001")
REFINE_TIMEOUT_SECS = float(os.environ.get("REFINE_TIMEOUT_SECS", "240"))
REFINE_SNIPPET_CHARS = 1500  # «текст исходного отчёта (сжато)»


def _refine_condense(raw_text):
    """Сжатие исходного отчёта для контекста: до REFINE_SNIPPET_CHARS,
    по границе абзаца, без обрыва слова."""
    text = (raw_text or "").strip()
    if len(text) <= REFINE_SNIPPET_CHARS:
        return text
    cut = text.rfind("\n", 0, REFINE_SNIPPET_CHARS)
    if cut < REFINE_SNIPPET_CHARS // 2:
        cut = text.rfind(" ", 0, REFINE_SNIPPET_CHARS)
        if cut < REFINE_SNIPPET_CHARS // 2:
            cut = REFINE_SNIPPET_CHARS
    return text[:cut] + "\n…"


def _miniapp_refine(doc_id, note_text):
    owner = os.environ.get("OWNER_TELEGRAM_ID", "")
    note_text = (note_text or "").strip()
    if not note_text:
        return jsonify({"status": "error", "msg": "empty refine text"}), 400
    rows = _query("SELECT dept, title, query, raw_text FROM miniapp_responses WHERE id=?",
                  (doc_id,), fetch=True)
    if not rows:
        return jsonify({"status": "error", "msg": "doc not found"}), 404
    orig = rows[0]
    dept = orig["dept"] or "osp"
    orig_title = orig["title"] or doc_id
    orig_query = (orig["query"] or "")[:500]
    refined_query = (
        f"Уточнение к отчёту {doc_id}.\n\n"
        f"Исходный вопрос: {orig_query}\n\n"
        f"Ключевое из исходного отчёта:\n{_refine_condense(orig['raw_text'])}\n\n"
        f"Уточнение владельца: {note_text}\n\n"
        "Пересчитай отчёт с учётом уточнения — новая версия целиком."
    )
    try:
        # #536 A.2 (эволюция #517): токен — в заголовке X-Internal-Token, не в URL
        # (утечка #536: 401-лог Render содержал значение токена из URL)
        resp = http_requests.post(
            f"{MLOGSERVE_URL}/chain/step",
            json={"dept": dept, "query": refined_query, "chat_id": owner or "0"},
            headers=_internal_auth_headers(),
            timeout=REFINE_TIMEOUT_SECS)
        resp.raise_for_status()
        # #542 A.1: контракт JSON {"result": ...}; не-JSON — громкая ошибка
        # с первыми 200 символами тела (причина из лога видна, секретов нет)
        reply = str(_chain_step_json(resp).get("result", ""))
    except Exception as e:  # noqa: BLE001 — mlog недоступен/таймаут: честный сбой
        _log_error(f"miniapp refine dispatch failed for {doc_id}: {e}",
                   source="miniapp_refine", dept=dept, kind="refine_dispatch")
        # заметка владельца не теряется — сохраняем как обычную
        _query("INSERT INTO miniapp_notes (doc_id,note_text,created_at) VALUES (?,?,?)",
               (doc_id, note_text, datetime.utcnow().isoformat()))
        return jsonify({"status": "error", "msg": "dispatch failed, note saved"}), 503
    if not reply.strip():
        return jsonify({"status": "error", "msg": "empty reply"}), 502
    new_id = _save_generated_report(
        dept, f"Уточнение к {doc_id}: {orig_title}", f"Уточнение: {note_text}", reply)
    _query("UPDATE miniapp_responses SET parent_doc_id=? WHERE id=?", (doc_id, new_id))
    # A.2: владельцу — обычная доставка (Telegram-сообщение с кнопкой Mini App)
    short = reply[:400] + ("…" if len(reply) > 400 else "")
    owner_chat = owner or "0"
    if owner_chat != "0":
        _tg_send_report_with_button(
            owner_chat, f"Уточнение учтено — новая версия отчёта:\n\n{short}",
            button_text="Открыть уточнённую версию",
            button_url=f"{RENDER_URL}/miniapp/{new_id}")
    _log_audit("miniapp_refine", {"doc_id": doc_id, "new_doc_id": new_id,
                                  "dept": dept}, dept=dept)
    return jsonify({"status": "ok", "doc_id": new_id})


def _miniapp_doc_authorized(doc_id):
    """#497 A.1: Bearer мастер-ключ (внутренние вызовы) ИЛИ токен документа,
    действующий только на этот doc_id. Возврат: None — доступ разрешён,
    иначе код ошибки (401/403) для jsonify."""
    auth = request.headers.get("Authorization", "")
    if API_SECRET and auth == f"Bearer {API_SECRET}":
        return None
    token = auth[7:] if auth.startswith("Bearer ") else ""
    verdict = doc_token_verify(token, doc_id)
    if verdict == "mismatch":
        return 403
    if verdict != "ok":
        return 401
    return None

def _save_generated_report(dept, title, query, raw_text):
    """Создаёт новую запись miniapp_responses для результата кнопки action-bar
    (Журналист/Погружение/Контр-прогноз/Кризис-протокол). html оставляем
    пустым — _miniapp_get_inner сам обогатит raw_text через auto_enrich
    при первом открытии, тем же путём, что и обычные отчёты."""
    new_doc_id = f"doc-{time.time()}"
    _query(
        "INSERT INTO miniapp_responses (id, dept, title, query, raw_text, html, confidence, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (new_doc_id, dept, title, query, raw_text, "", "medium", datetime.utcnow().isoformat())
    )
    return new_doc_id


def _tg_notify_action_ready(new_id, action_label, title):
    """#542 A.3: результат действия кнопки отчёта доходит до владельца
    в Telegram (страница может быть закрыта/запрос оборван — результат
    не теряется). Формат по наряду: «<Действие> готов — <заголовок>»
    + кнопка «Открыть», как в доставке уточнения. Вызывается РОВНО ОДИН
    раз из каждой создающей документ ветки miniapp_action — двойная
    отправка исключена точкой вызова (гвард тестом на 1 вызов).
    OWNER_TELEGRAM_ID не задан (dev-стенд) — доставка пропускается."""
    chat_id = os.environ.get("OWNER_TELEGRAM_ID", "")
    if not chat_id or not new_id:
        return
    _tg_send_report_with_button(
        chat_id, f"{action_label} готов — {title}",
        button_text="Открыть",
        button_url=f"{RENDER_URL}/miniapp/{new_id}")


@app.post("/webhook/miniapp-action")
def miniapp_action():
    """Handle Mini App action bar button clicks (Journalist, Depth, Control, Counter)."""
    d = request.get_json(force=True)
    action = d.get("action", "")
    doc_id = d.get("doc_id", "")
    # #497 A.1: собственная проверка (путь выведен из-под blanket-защиты
    # auth_middleware): либо Bearer мастер-ключ (внутренние вызовы), либо
    # токен документа, действующий ТОЛЬКО на этот doc_id (чужой doc_id — 403).
    # Проверка ДО doc_id-валидации: тело без токена и без doc_id — 401.
    denied = _miniapp_doc_authorized(doc_id)
    if denied is not None:
        return jsonify({"status": "error", "msg": "unauthorized"}), denied
    if not doc_id:
        return jsonify({"status": "error", "msg": "no doc_id"}), 400
    
    rows = _query("SELECT raw_text, title, dept FROM miniapp_responses WHERE id=?", (doc_id,), fetch=True)
    if not rows:
        return jsonify({"status": "error", "msg": "doc not found"}), 404
    r = rows[0]
    raw = r["raw_text"] or ""
    title = r["title"] or ""
    dept = r["dept"] or "osp"
    
    if action == "journalist":
        prompt = f"""Ты — журналист-аналитик. Перепиши следующий аналитический отчёт в формат журналистской статьи.
Без служебных реквизитов, без бейджей [ФАКТ]/[ИНТЕРПРЕТАЦИЯ]/[СПЕКУЛЯЦИЯ].
Живой язык, понятный обычному читателю. Лид-абзац + контекст + основная часть + вывод.
1000-1500 слов. Заголовок — яркий, журналистский."""
        messages = [{"role": "system", "content": get_dept_prompt("osp")}, {"role": "user", "content": prompt + "\n\nИсходный отчёт:\n" + raw}]
        result = call_llm("osp", messages)
        reply = result.get("reply", "")
        new_id = _save_generated_report(dept, f"Журналистская версия: {title}", "journalist", reply)
        # #542 A.3: результат — владельцу в Telegram (ровно один вызов)
        _tg_notify_action_ready(new_id, "Журналист", f"Журналистская версия: {title}")
        return jsonify({"status": "ok", "reply": reply, "action": "journalist", "doc_id": new_id})
    
    elif action.startswith("deepen_to_"):
        level = action.split("_")[-1]
        depth_map = {"1": "Быстрая оценка. 2-3 слоя.", "2": "Стандартный анализ. 5-7 слоёв. ACH 3 гипотезы.",
                     "3": "Глубокое. 8-10 слоёв. ACH 5 гипотез. Premortem. Кантильоновский анализ.",
                     "4": "Полное + Red Team. 12+ слоёв. ACH, premortem, кантильон, source triangulation. Контраргументы."}
        instruction = depth_map.get(level, "Стандартный анализ.")
        messages = [{"role": "system", "content": get_dept_prompt("osp")}, {"role": "user", "content": instruction + "\n\nПредыдущий анализ:\n" + raw + "\n\nУглуби до уровня " + level}]
        result = call_llm("osp", messages)
        reply = result.get("reply", "")
        new_id = _save_generated_report(dept, f"Углублено (ур. {level}): {title}", "deepen", reply)
        # #542 A.3: результат — владельцу в Telegram (ровно один вызов)
        _tg_notify_action_ready(new_id, f"Погружение (ур. {level})", f"Углублено (ур. {level}): {title}")
        return jsonify({"status": "ok", "reply": reply, "action": "deepen", "level": level, "doc_id": new_id})
    
    elif action.startswith("control_"):
        freq = action.split("_", 1)[1]
        _query("INSERT INTO dept_metrics (dept,metric_name,metric_value,period,created_at) VALUES ('osp','control_watch',?,?,?)",
               (doc_id, freq, datetime.utcnow().isoformat()))
        return jsonify({"status": "ok", "action": "control", "frequency": freq, "doc_id": doc_id})
    
    elif action == "counter_forecast":
        prompt = """Ты — контр-аналитик. Построй максимально противоположный прогноз:
- Найди слабые места исходного прогноза
- Построй альтернативный сценарий
- Используй те же факты, но с противоположной интерпретацией
- Оцени вероятность контр-сценария
- Укажи индикаторы реализации контр-сценария
- Формат: ACH с минимум 3 контр-гипотезами"""
        messages = [{"role": "system", "content": get_dept_prompt("osp")}, {"role": "user", "content": prompt + "\n\nИсходный анализ:\n" + raw}]
        result = call_llm("osp", messages)
        reply = result.get("reply", "")
        new_id = _save_generated_report(dept, f"Контр-прогноз: {title}", "counter_forecast", reply)
        # #542 A.3: результат — владельцу в Telegram (ровно один вызов)
        _tg_notify_action_ready(new_id, "Контр-прогноз", f"Контр-прогноз: {title}")
        return jsonify({"status": "ok", "reply": reply, "action": "counter_forecast", "doc_id": new_id})
    
    elif action == "archive":
        _query("UPDATE miniapp_responses SET archived=1 WHERE id=?", (doc_id,))
        return jsonify({"status": "ok", "action": "archive", "doc_id": doc_id})
    
    elif action == "crisis_protocol":
        prompt = """Ты — кризис-аналитик. Проанализируй данный отчёт с точки зрения кризисных рисков:
- Выдели все потенциальные кризисы и точки перелома
- Оцени вероятность и сроки наступления каждого (30/60/90/180 дней)
- Для каждого кризиса укажи индикаторы-предвестники
- Построй дерево решений: что делать при реализации каждого сценария
- Выдели критический путь: какой кризис наиболее вероятен и наиболее опасен
- Формат: структурированный отчёт с заголовками"""
        messages = [{"role": "system", "content": get_dept_prompt("osp")}, {"role": "user", "content": prompt + "\n\nОтчёт:\n" + raw}]
        result = call_llm("osp", messages)
        reply = result.get("reply", "")
        new_id = _save_generated_report(dept, f"Кризис-протокол: {title}", "crisis_protocol", reply)
        # #542 A.3: результат — владельцу в Telegram (ровно один вызов)
        _tg_notify_action_ready(new_id, "Кризис-протокол", f"Кризис-протокол: {title}")
        return jsonify({"status": "ok", "reply": reply, "action": "crisis_protocol", "doc_id": new_id})
    
    return jsonify({"status": "error", "msg": f"unknown action: {action}"}), 400

@app.post("/enrich")
def enrich_endpoint():
    """Rich post-processor endpoint for Metalogos. Accepts raw markdown, returns enriched HTML."""
    d = request.get_json(force=True)
    raw_text = d.get("text", "")
    dept = d.get("dept", "admin")
    accent = DEPT_COLORS.get(dept, {}).get("accent", "#A8321E")
    enriched = auto_enrich(raw_text, dept=dept, accent_color=accent)
    return jsonify({"enriched": enriched, "has_metrics": "metric-card" in enriched})

@app.post("/tg-send")
def tg_send():
    """Send Telegram message with auto-split for texts >4096 chars."""
    d = request.get_json(force=True)
    chat_id = d.get("chat_id", "")
    text = d.get("text", "")
    if not chat_id or not text:
        return jsonify({"status": "error", "msg": "missing chat_id or text"})
    TG_MAX = 4096
    if len(text) <= TG_MAX:
        msg_id = _tg_send_message(chat_id, text)
        return jsonify({"status": "ok", "msg_id": msg_id, "parts": 1})
    # Split at last newline before 4096
    parts = []
    while len(text) > TG_MAX:
        cut = text.rfind("\n", 0, TG_MAX)
        if cut < TG_MAX // 2:
            cut = TG_MAX
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    msg_ids = []
    for i, part in enumerate(parts):
        mid = _tg_send_message(chat_id, part)
        if mid:
            msg_ids.append(mid)
    return jsonify({"status": "ok", "msg_ids": msg_ids, "parts": len(parts)})


# ── Наряд #784 SEC-A ст.4: телеграм-токен НЕ пересекает mlog-слой ────────
# Было: каждый mlog-паттерн звал https://api.telegram.org/bot<TgToken()>/
# <method> — env-тэйнт на arg0 http_post = SECRET_EGRESS_NETWORK (ценз
# 0.40.x, мост №391); мойки метку сетевого URL не чистят (probe_ua2).
# Стало: внутренний шлюз /tg-api/<method> — токен живёт только в python
# (proxy.core TELEGRAM_BOT_TOKEN), mlog зовёт loopback :4000. Методы —
# белый список; тело прозрачно форвардится, ответ Telegram — как есть
# (разбор result.message_id/ok в mlog не меняется). Защита та же, что у
# /download-telegram-file: без Bearer (mlog http_post не умеет заголовков),
# в прод loopback-only (reverse_proxy не форвардит; firewall).
_TG_API_METHODS = {"sendMessage", "sendChatAction", "answerCallbackQuery",
                   "editMessageReplyMarkup", "getFile"}


@app.post("/tg-api/<method>")
def tg_api(method):
    if method not in _TG_API_METHODS:
        _log_error(f"[tg-api] method not allowed: {method}")
        return jsonify({"ok": False, "description": f"method not allowed: {method}"}), 200
    if not TELEGRAM_BOT_TOKEN:
        log.warning("[tg-api] TELEGRAM_BOT_TOKEN not set, cannot call %s", method)
        return jsonify({"ok": False, "description": "TELEGRAM_BOT_TOKEN not set"}), 200
    payload = request.get_json(force=True)
    # ── #820 INGRESS-1: UNKNOWN-гвард отправки ──
    # Таймаут записи ответа — исход НЕИЗВЕСТЕН (сообщение могло дойти):
    # фиксируется как UNKNOWN, НЕ FAILED; повтор той же отправки
    # (method|chat_id|payload_hash) в окне 24 ч блокируется — вслепую
    # дублировать запрещено. sendChatAction/getFile — вне гварда
    # (без видимого содержимого, повтор безопасен).
    phash = _ingress_q.payload_hash(payload)
    chat_id = str((payload or {}).get("chat_id", ""))
    if _ingress_q.send_guard_blocked(method, chat_id, phash):
        _log_error(f"[tg-api] {method} send-guard: предыдущий исход UNKNOWN "
                   f"(окно 24 ч) — дубликат не отправляется (chat={chat_id})")
        return jsonify({"ok": False,
                        "description": "send guard: previous outcome UNKNOWN, "
                                       "not re-sending blindly (naryad #820)"}), 200
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        resp = http_requests.post(url, json=payload, timeout=30)
    except Exception as e:
        _ingress_q.ledger_record(method, chat_id, phash, "UNKNOWN")
        _log_error(f"[tg-api] {method} network error: {e}")
        return jsonify({"ok": False, "description": f"tg-api network error: {e}"}), 200
    try:
        data = resp.json()
    except ValueError:
        # не-JSON ответ: исход отправки тоже неизвестен — честный UNKNOWN
        _ingress_q.ledger_record(method, chat_id, phash, "UNKNOWN")
        _log_error(f"[tg-api] {method} non-json response: {resp.status_code}")
        return jsonify({"ok": False, "description": f"tg-api non-json response: {resp.status_code}"}), 200
    _ingress_q.ledger_record(method, chat_id, phash,
                             "SENT" if data.get("ok") else "FAILED")
    return jsonify(data), 200


# ── FO-013 фаза 1: промежуточный статус с анти-спамом ──
# ── Наряд #784 SEC-A ст.4b-2: Tavily-ключ НЕ пересекает mlog-слой ────────
# Было: dept/utils.mlog TavilySearch звал https://api.tavily.com/search с
# api_key: TavilyKey() в теле — env-тэйнт = PII_EGRESS (ценз 0.40.x);
# мойки метку сетевых тел не чистят (проба ст.4b-1). Стало: внутренний
# шлюз /tavily/search — ключ живёт только в python (TAVILY_API_KEY), mlog
# зовёт loopback :4000. Форма фиксирована (query/depth/max_results<=5);
# бюджет/кэш/счётчик остаются в mlog. Сетевой сбой шлюза — тело "()"
# (контракт TryVal-фолбэка TavilySearch сохранён). В прод loopback-only:
# reverse_proxy путь не форвардит (как /tg-api).
_TAVILY_QUERY_MAX = 512
_TAVILY_RESULTS_CAP = 5


@app.post("/tavily/search")
def tavily_search():
    d = request.get_json(force=True)
    query = str(d.get("query", ""))[:_TAVILY_QUERY_MAX]
    depth = "advanced" if d.get("search_depth") == "advanced" else "basic"
    try:
        max_results = min(int(d.get("max_results", 5)), _TAVILY_RESULTS_CAP)
    except (TypeError, ValueError):
        max_results = 5
    key = os.environ.get("TAVILY_API_KEY", "")
    if not query or not key:
        _log_error(f"[tavily-api] not ready (query_len={len(query)}, key_set={bool(key)})")
        return Response("()", mimetype="text/plain")
    try:
        resp = http_requests.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": query, "search_depth": depth,
                  "max_results": max_results},
            timeout=15,
        )
    except Exception as e:
        _log_error(f"[tavily-api] network error: {e}")
        return Response("()", mimetype="text/plain")
    try:
        return jsonify(resp.json()), 200
    except ValueError:
        _log_error(f"[tavily-api] non-json response: {resp.status_code}")
        return Response("()", mimetype="text/plain")


@app.post("/tg-status")
def tg_status_endpoint():
    """Промежуточный статус в чат («маршрутизирую», «OSP анализирует»).

    Rate-limit: не чаще 1 сообщения в 10с на чат (force=true — вопреки лимиту).
    """
    d = request.get_json(force=True)
    chat_id = d.get("chat_id", "")
    text = d.get("text", "")
    if not chat_id or not text:
        return jsonify({"status": "error", "message": "chat_id and text are required"}), 400
    sent = tg_status(chat_id, text[:500], dept=d.get("dept"), force=bool(d.get("force")))
    return jsonify({"status": "ok", "sent": sent})


# ── FO-013 фаза 2: длинный ответ кусками по мере готовности ──
@app.post("/tg-send-long")
def tg_send_long_endpoint():
    """Резать длинный текст на смысловые куски и отправлять последовательно."""
    d = request.get_json(force=True)
    chat_id = d.get("chat_id", "")
    text = d.get("text", "")
    if not chat_id or not text:
        return jsonify({"status": "error", "message": "chat_id and text are required"}), 400
    limit = int(d.get("limit", 3800))
    ids = tg_send_long(chat_id, text, dept=d.get("dept"), limit=limit)
    return jsonify({"status": "ok", "messages_sent": len(ids), "message_ids": ids})


@app.post("/tg-send-report-file")
def tg_send_report_file():
    """Send a stored report as an .html document to the owner chat."""
    d = request.get_json(force=True)
    doc_id = d.get("doc_id", "")
    chat_id = d.get("chat_id", "")
    caption = d.get("caption", "")
    if not doc_id or not chat_id:
        return jsonify({"status": "error", "message": "doc_id and chat_id are required"}), 400
    try:
        rows = _query("SELECT dept, title, html, created_at FROM miniapp_responses WHERE id = ?",
                      (doc_id,), fetch=True)
        if not rows:
            return jsonify({"status": "error", "message": "doc not found"}), 404
        r = rows[0]
        html = r["html"] or ""
        dept = r["dept"] or "report"
        title = r["title"] or ""
        created = (r["created_at"] or "")[:10] or datetime.utcnow().strftime("%Y-%m-%d")
        fname = f"{created}_{_safe_filename_part(dept, 20)}_{_safe_filename_part(title)}.html"
        fpath = os.path.join("/tmp", fname)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(html)
        msg_id = _tg_send_document(chat_id, fpath, caption)
        try:
            os.remove(fpath)
        except Exception as e:
            log.warning(f"[cleanup] temp document remove failed: {e}")
        if not msg_id:
            # Attachment failed: fall back to plain text so the owner is not left with silence
            fallback_text = caption or f"Отчёт готов: {title or doc_id}"
            text_msg_id = _tg_send_message(chat_id, fallback_text)
            _log_audit("report_file_fallback", {"doc_id": doc_id, "dept": dept,
                                                "msg_id": text_msg_id})
            if text_msg_id:
                return jsonify({"status": "ok", "msg_id": text_msg_id, "mode": "text"})
            return jsonify({"status": "error", "message": "sendDocument and sendMessage failed"}), 502
        _log_audit("report_file_sent", {"doc_id": doc_id, "dept": dept, "msg_id": msg_id})
        return jsonify({"status": "ok", "msg_id": msg_id})
    except Exception as e:
        log.error(f"tg_send_report_file error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.get("/dept-dashboard/<slug>")
@require_telegram
def dept_dashboard(slug):
    dept = slug.lower()
    if dept not in DEPT_NAMES:
        return "<h1>Unknown department</h1>", 404
    rows_corr = _query("SELECT original_query,correction,created_at FROM adapt_corrections WHERE dept=? ORDER BY id DESC LIMIT 5", (dept,), fetch=True)
    override = _cfg_cache["overrides"].get(dept, "default")
    html = _html_base(f"Dashboard — {DEPT_NAMES[dept]}")
    html += _dept_header(dept)
    html += _dept_kpis(dept)
    html += '<div class="section"><h2>Poslednie korrektirovki</h2>'
    if rows_corr:
        html += '<table><tr><th>Original</th><th>Korrektirovka</th><th>Data</th></tr>'
        for r in rows_corr:
            html += f'<tr><td>{r["original_query"][:80]}</td><td>{r["correction"][:80]}</td><td class="mono">{r["created_at"][:16]}</td></tr>'
        html += '</table>'
    else:
        html += '<p style="color:#666">Net korrektirovok</p>'
    html += '</div>'
    html += '<div class="section"><h2>Konfiguratsiya</h2>'
    html += f'<div class="card"><p>Model: <span class="mono gold">{override}</span></p>'
    html += f'<p>Provider: <span class="mono gold">{_cfg_cache["priority_provider"]}</span></p></div></div>'
    html += '</body></html>'
    return Response(html, mimetype="text/html")

@app.get("/office-dashboard")
@require_telegram
def office_dashboard():
    now = datetime.utcnow()
    today = now.isoformat()[:10]
    week_ago = (now - timedelta(days=7)).isoformat()
    month_ago = (now - timedelta(days=30)).isoformat()
    r_today = _query("SELECT COUNT(*) as c FROM token_usage WHERE created_at>=?", (today,), fetch=True)
    r_week = _query("SELECT COUNT(*) as c FROM token_usage WHERE created_at>=?", (week_ago,), fetch=True)
    r_month = _query("SELECT COUNT(*) as c FROM token_usage WHERE created_at>=?", (month_ago,), fetch=True)
    r_cost = _query("SELECT COALESCE(SUM(cost_usd),0) as t FROM token_usage WHERE created_at>=?", (month_ago,), fetch=True)
    n_today = r_today[0]["c"] if r_today else 0
    n_week = r_week[0]["c"] if r_week else 0
    n_month = r_month[0]["c"] if r_month else 0
    cost_month = r_cost[0]["t"] if r_cost else 0

    html = _html_base("Fosved Office — Panel upravleniya")
    html += '<div class="header-grad" style="background:linear-gradient(135deg,#1a1a2e,#16213e)"><h1>Fosved Office v2</h1>'
    html += f'<p style="color:var(--stamp,#A8321E);margin-top:8px">Obzor za {today} &nbsp;|&nbsp; Provider: <span class="mono">{_cfg_cache["priority_provider"]}</span> &nbsp;|&nbsp; Model: <span class="mono">{_cfg_cache["priority_model"] or "auto"}</span></p></div>'
    html += f"""<div class="grid grid-4" style="margin:20px 24px">
<div class="card kpi"><div class="num gold">{n_today}</div><div class="lbl">Vyzovov segodnya</div></div>
<div class="card kpi"><div class="num status-blue">{n_week}</div><div class="lbl">Za nedelyu</div></div>
<div class="card kpi"><div class="num">{n_month}</div><div class="lbl">Za mesyats</div></div>
<div class="card kpi"><div class="num status-green">${cost_month:.2f}</div><div class="lbl">Stoimost / mes</div></div></div>"""

    html += '<div class="section"><h2>Departamenty</h2><div class="grid grid-3">'
    depts = [d for d in DEPT_NAMES if d != "admin"]
    for dept in depts:
        c = DEPT_COLORS[dept]
        r_d = _query("SELECT COUNT(*) as c FROM token_usage WHERE dept=? AND created_at>=?", (dept, week_ago), fetch=True)
        r_m = _query("SELECT COALESCE(AVG(CAST(metric_value AS REAL)),0) as a FROM dept_metrics WHERE dept=? AND created_at>=?", (dept, week_ago), fetch=True)
        calls = r_d[0]["c"] if r_d else 0
        rating = r_m[0]["a"] if r_m else 0
        level = "high" if calls > 10 else "medium" if calls > 0 else "low"
        ov = _cfg_cache["overrides"].get(dept)
        html += f"""<div class="card" style="border-left:4px solid {c['accent']}">
<h3 style="font-size:1rem">{_status_icon(level)} {DEPT_NAMES[dept]}</h3>
<p class="mono" style="margin-top:8px;font-size:0.8rem;color:#999">Vyzovy: {calls} &nbsp; Otsenka: {rating:.1f}/5</p>
<p class="mono" style="font-size:0.7rem;color:#666;margin-top:4px">Model: {ov or 'default'}</p>
<a href="/dept-dashboard/{dept}" style="font-size:0.75rem;display:inline-block;margin-top:8px">Otkryt -&gt;</a></div>"""
    html += '</div></div>'

    audit_rows = _query("SELECT action,details,timestamp FROM audit_log ORDER BY id DESC LIMIT 10", fetch=True)
    html += '<div class="section"><h2>Zhurnal</h2><table><tr><th>Deistvie</th><th>Detali</th><th>Vremya</th></tr>'
    for r in audit_rows:
        det = r["details"][:100] if r["details"] else ""
        html += f'<tr><td class="mono">{r["action"]}</td><td style="color:#999;font-size:0.8rem">{det}</td><td class="mono" style="font-size:0.8rem">{r["timestamp"][:19]}</td></tr>'
    html += '</table></div>'

    prov_rows = _query("SELECT provider,COUNT(*) as c,COALESCE(SUM(cost_usd),0) as cost FROM token_usage WHERE created_at>=? GROUP BY provider", (month_ago,), fetch=True)
    html += '<div class="section"><h2>Providery (mesyats)</h2><table><tr><th>Provider</th><th>Vyzovy</th><th>Stoimost</th></tr>'
    for r in prov_rows:
        html += f'<tr><td class="mono gold">{r["provider"]}</td><td>{r["c"]}</td><td class="mono">${r["cost"]:.2f}</td></tr>'
    html += '</table></div></body></html>'
    return Response(html, mimetype="text/html")



@app.post("/download-telegram-file")
def download_telegram_file():
    """Download a Telegram file by file_path, return base64 (naryad #365).

    Native PDF path in app.mlog calls this with {file_path} after
    /getFile and expects {data: <base64>}. Same protection model as the
    neighbouring /extract-document: no Bearer (mlog http_post() cannot
    set headers), loopback-only in production (reverse_proxy does not
    forward it; firewall).
    """
    d = request.get_json(force=True)
    file_path = d.get("file_path", "")
    if not file_path:
        return jsonify({"status": "error", "message": "file_path is required"}), 400
    blob = _tg_download_file(file_path)
    if not blob:
        _log_audit("telegram_file_download_error", {"file_path": file_path[:120]})
        return jsonify({"status": "error",
                        "message": "не удалось скачать файл из Telegram"}), 200
    _log_audit("telegram_file_downloaded", {"file_path": file_path[:120],
                                            "bytes": len(blob)})
    return jsonify({"status": "ok",
                    "data": base64.b64encode(blob).decode("ascii")})


@app.post("/extract-document")
def extract_document():
    """Download a Telegram document and return its plain text.

    Наряд #823 п.1: гварды ДО скачивания — капа размера (file_size из
    getFile) + extension allowlist (media_guard.check_meta); tmp-имя —
    через media_guard.safe_suffix (санитизация пользовательского file_name).
    Отказ — audit media_rejected + честный JSON 200 (mlog-контур не
    рассчитан на 4xx-ветки, прежний контракт ошибок сохранён).
    """
    d = request.get_json(force=True)
    file_id = d.get("file_id", "")
    file_name = d.get("file_name", "")
    if not file_id:
        return jsonify({"status": "error", "message": "file_id is required"}), 400
    tmp = None
    try:
        from proxy.media_guard import check_meta, safe_suffix
        info = _tg_get_file_info(file_id)
        if not info:
            return jsonify({"status": "error",
                            "message": "не удалось получить файл из Telegram"}), 200
        ok, reason = check_meta(info.get("file_size"), file_name)
        if not ok:
            _log_audit("media_rejected", {"file_name": str(file_name)[:120],
                                          "file_size": info.get("file_size"),
                                          "reason": str(reason)[:200]})
            return jsonify({"status": "error", "message": reason}), 200
        file_path = info["file_path"]
        blob = _tg_download_file(file_path)
        if not blob:
            return jsonify({"status": "error",
                            "message": "не удалось скачать файл (возможно, превышена капа размера или нет сети)"}), 200
        suffix = safe_suffix(file_name or file_path)
        tmp = os.path.join("/tmp", f"doc_{int(time.time() * 1000)}{suffix}")
        with open(tmp, "wb") as f:
            f.write(blob)
        text, truncated = doc_extract.extract_text(tmp, file_name)
        _log_audit("document_extracted", {"file_name": file_name,
                                          "chars": len(text), "truncated": truncated})
        return jsonify({"status": "ok", "text": text,
                        "chars": len(text), "truncated": truncated})
    except ValueError as e:
        _log_audit("document_extract_error", {"file_name": file_name, "error": str(e)[:200]})
        return jsonify({"status": "error", "message": str(e)}), 200
    except Exception as e:
        log.error(f"extract_document failed: {e}")
        return jsonify({"status": "error", "message": "внутренняя ошибка извлечения"}), 500
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except Exception as e:
                log.warning(f"[cleanup] temp file remove failed: {e}")

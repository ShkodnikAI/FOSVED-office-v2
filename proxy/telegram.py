"""FO-008: адаптер Telegram Bot API + текстовые хелперы форматирования.

Вырезано из llm_proxy.py вербатим (стренглер, шаг 2; наряд #68, стоп-гейт SG-F2).
"""
import os
import re
import threading
import json
import time
import uuid

import requests as http_requests

from proxy.core import log, _log_error, TELEGRAM_BOT_TOKEN, http_requests, RENDER_URL

# ── Text formatting helpers for Telegram ────────────────────────────

# Emoji used as section markers — kept in visual text, stripped for TTS
_MARKER_EMOJI = re.compile(
    r'[\U0001F4C5\U0001F324\U0001F3E2\U0001F30D\U0001F50D\U000026A1'  # 📅🌤🏢🌍🔍⚡
    r'\U0001F4CC\U0001F4AC\U0001F527\U00002705\U0000274C'                # 📌💬🔧✅❌
    r'\U0001F5E3\U0001F4CB\U0001F4CA\U0001F4C8\U0001F4C9'                # 🗣📋📊📈📉
    r'\U00002B50\U0001F680\U0001F389\U0001F514\U000023F0'                # ⭐🚀🎉🔔⏰
    r'\U0001F4E6\U0001F4DD\U0001F3AF\U0001F4A1\U0001F517'                # 📦📝🎯💡🔗
    r'\U0001F4C1\U0001F4C4\U0001F4C2\U0001F504\U00002699'                # 📁📄📂🔄⚙
    r'\U0001F4D6\U0001F3DB\U0001F3E0\U0001F310\U0001F30F'                # 📖🏛🏠🌐🌍
    r'\U0001F6E1\U00002696\U00002764\U00002753\U00002139'                # 🛡⚛❓❗
    r'\U0001F534\U0001F7E0\U0001F7E1\U0001F7E2\U0001F535\U0001F7E3'  # 🔴🟠🟡🟢🔵🟣
    r'\U000025B6\U000025AA\U000025CF\U000025CB\U00002500\U00002501'  # ▸▪●○──━
    r'\U000025C6\U00002666\U00002737\U0000203C\U000000A9\U00002122]'  # ◆♠✳‼©®
    r'[\U0001F300-\U0001F9FF]'                                            # catch-all: common emoji
)

# All emoji (broadest match) — for TTS
_ALL_EMOJI = re.compile(
    r'[\U00002600-\U000027BF]'   # Misc symbols, dingbats
    r'|[\U0001F000-\U0001FAFF]'  # All emoji blocks
    r'|[\U0000FE00-\U0000FE0F]'  # Variation selectors
    r'|[\U0000200D]'             # Zero-width joiner
    r'|[\U0001F900-\U0001F9FF]'  # Supplemental symbols
    r'|[\U0001FA00-\U0001FA6F]'  # Chess, symbols
    r'|[\U0001FA70-\U0001FAFF]'  # Symbols extended
)

def _escape_mdv2(text):
    """Escape text for Telegram MarkdownV2 parse_mode.
    
    Characters that MUST be escaped: _ * [ ] ( ) ~ ` > # + - = | { } . !
    Inside inline code or code blocks, no escaping needed.
    Strategy: find code blocks/spans first, escape around them.
    
    For safety, this uses a simple approach: escape everything except
    emoji (which Telegram renders natively) and content inside backticks.
    """
    if not text:
        return ""
    
    # Split by backtick-delimited code spans
    parts = re.split(r'(`[^`]+`)', text)
    escaped_parts = []
    for part in parts:
        if part.startswith('`') and part.endswith('`'):
            # Code span — keep as-is
            escaped_parts.append(part)
        else:
            # Escape MarkdownV2 special chars, but preserve emoji and newlines
            # MDV2 special: _ * [ ] ( ) ~ ` > # + - = | { } . !
            escaped = re.sub(r'(?<!\\)([_*\[\]\(\)~`>#\+\-=|{}\.!])', r'\\\1', part)
            # Un-escape emoji (they were incorrectly escaped)
            escaped = _ALL_EMOJI.sub(lambda m: m.group(), escaped)
            # Un-escape escaped newlines
            escaped = escaped.replace('\\\n', '\n')
            # Fix double-escaped backslashes before emoji
            escaped = re.sub(r'\\(\\[\U0001F000-\U0001FAFF\U00002600-\U000027BF])', r'\1', escaped)
            escaped_parts.append(escaped)
    
    return ''.join(escaped_parts)


def _tg_send_formatted(chat_id, text, dept=None):
    """Send message with MarkdownV2 formatting for Yana/Admin, plain for others.
    
    Tries MarkdownV2 first; if Telegram rejects it (400), falls back to plain text.
    This ensures messages always get delivered even if formatting is imperfect.
    """
    if not text:
        return None
    
    # Use MarkdownV2 for formatted departments
    if dept in ("yana", "admin"):
        mdv2_text = _escape_mdv2(text)
        msg_id = _tg_send_message(chat_id, mdv2_text, parse_mode="MarkdownV2")
        if msg_id is not None:
            return msg_id
        # Fallback: Telegram rejected formatting, send plain
        log.warning(f"MarkdownV2 rejected for dept={dept}, falling back to plain text")
    
    return _tg_send_message(chat_id, text)

# ──────────────────────────── TELEGRAM HELPERS ────────────────────────────
def _tg_err_parts(resp, e):
    """Наряд #567: (status_code, description) сбоя Telegram API — БЕЗ URL.

    str(e) у requests.HTTPError содержит полный URL с токеном бота — в лог
    идут только код статуса и description из JSON-ответа Telegram (если ответ
    есть); для не-HTTP сбоев (таймаут/соединение) — только тип исключения.
    """
    code, desc = None, None
    if resp is not None:
        code = getattr(resp, "status_code", None)
        try:
            desc = resp.json().get("description")
        except Exception:
            desc = None
    if desc is None:
        desc = type(e).__name__
    return code, desc

def _tg_send_message(chat_id, text, parse_mode=None, reply_markup=None):
    """Send a text message via Telegram Bot API. FO-015: reply_markup для inline-кнопок Guardian.
    Наряд #567: в лог — status/desc/len, без {e} (URL содержит токен)."""
    if not TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN not set, cannot send message")
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = None
    try:
        resp = http_requests.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return data["result"].get("message_id")
    except Exception as e:  # noqa: BLE001 — в лог без URL/токена (A.2 #567)
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram sendMessage failed: status=%s desc=%s len=%s",
                  code, desc, len(text or ""))
    return None

def _tg_send_voice(chat_id, voice_path):
    """Send a voice file via Telegram Bot API using multipart upload.
    Наряд #567: в лог — status/desc, без {e}."""
    if not TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN not set, cannot send voice")
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendVoice"
    resp = None
    try:
        with open(voice_path, "rb") as f:
            resp = http_requests.post(url, data={"chat_id": chat_id}, files={"voice": f}, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return data["result"].get("message_id")
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram sendVoice failed: status=%s desc=%s", code, desc)
    return None

def _tg_split_report(text, limit=4000):
    """Наряд #567: части ≤ limit — по абзацу (\\n\\n), иначе по строке (\\n), иначе жёстко.

    Лимит Telegram sendMessage — 4096 символов; запас до него — чтобы кнопка
    и служебные поля не вытолкнули часть за лимит.
    """
    text = text or ""
    if len(text) <= limit:
        return [text]
    parts = []
    while len(text) > limit:
        window = text[:limit + 1]
        cut, sep = window.rfind("\n\n"), 2          # граница абзаца
        if cut <= 0:
            cut, sep = window.rfind("\n"), 1        # граница строки
        if cut <= 0:
            cut, sep = limit, 0                     # жёстко
        parts.append(text[:cut].rstrip())
        text = text[cut + sep:].lstrip() if sep else text[cut:]
    if text:
        parts.append(text)
    return parts


# ── №587 A.1/A.2: ряд оценки владельца «+»/«−» ──────────────────────────
def _rate_buttons_enabled():
    """kv rate_buttons (kv_store mlog-бинаря, пишет /rate_buttons и Mini App);
    on по умолчанию. Выключатель не ломает отправку."""
    try:
        from proxy.core import _query
        row = _query("SELECT value FROM kv_store WHERE key='rate_buttons'", fetch=True)
        return not (row and str(row[0]["value"]).strip() == "off")
    except Exception:  # noqa: BLE001
        return True


def _owner_rate_row(dept, kind="report", ref="", chat_id=None):
    """Создать строку оценки (vote NULL) в reply_ratings; вернуть (rid, markup)
    или (None, None) при rate_buttons=off/сбое. callback_data ≤ 64 байт:
    rt:+:<id> / rt:-:<id> — текст ответа в callback_data не кладётся."""
    if not _rate_buttons_enabled():
        return None, None
    try:
        from proxy.core import _query
        _query("INSERT INTO reply_ratings (dept, kind, ref, chat_id) VALUES (?,?,?,?)",
               (dept, kind, str(ref or ""), str(chat_id or "")))
        row = _query("SELECT id FROM reply_ratings ORDER BY id DESC LIMIT 1", fetch=True)
        rid = row[0]["id"] if row else None
        if rid is None:
            return None, None
        markup = {"inline_keyboard": [[
            {"text": "+", "callback_data": f"rt:+:{rid}"},
            {"text": "−", "callback_data": f"rt:-:{rid}"},
        ]]}
        return rid, markup
    except Exception as e:  # noqa: BLE001 — оценка не ломает доставку
        log.warning("rate row create failed: %s", e.__class__.__name__)
        return None, None


def owner_rate_markup(dept, kind="report", ref="", chat_id=None):
    """reply_markup-ряд [+,−] для плановой отправки с известным отделом."""
    return _owner_rate_row(dept, kind, ref, chat_id)[1]


def _rate_note_message(rid, message_id):
    """Привязать message_id отправленного сообщения к строке оценки."""
    try:
        from proxy.core import _query
        _query("UPDATE reply_ratings SET message_id=? WHERE id=?", (message_id, rid))
    except Exception:  # noqa: BLE001
        pass


def owner_rate_attach(chat_id, message_id, dept, kind="report", ref=""):
    """№587 A.2: прикрепить ряд оценки к УЖЕ отправленному сообщению без своей
    клавиатуры (editMessageReplyMarkup). Возврат rid или None."""
    if not message_id or not _rate_buttons_enabled():
        return None
    rid, markup = _owner_rate_row(dept, kind, ref, chat_id)
    if rid is None:
        return None
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageReplyMarkup"
        resp = http_requests.post(url, json={"chat_id": chat_id, "message_id": message_id,
                                             "reply_markup": markup}, timeout=30)
        resp.raise_for_status()
        _rate_note_message(rid, message_id)
        return rid
    except Exception as e:  # noqa: BLE001 — в лог без URL/токена (#567)
        log.warning("rate attach failed: %s", e.__class__.__name__)
        return None


def _tg_send_one_with_button(chat_id, text, btn, extra_rows=None):
    """Один вызов sendMessage: текст + кнопка (reply_markup). Возврат message_id/None.
    Наряд #567: в лог — status/desc/len, без {e} (URL содержит токен).
    №587 A.2: extra_rows — дополнительные ряды клавиатуры (ряд оценки)."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    keyboard = [[btn]] + [r for r in (extra_rows or []) if r]
    payload = {"chat_id": chat_id, "text": text, "reply_markup": {"inline_keyboard": keyboard}}
    resp = None
    try:
        resp = http_requests.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return data["result"].get("message_id")
    except Exception as e:  # noqa: BLE001 — в лог без URL/токена (A.2 #567)
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram sendReport failed: status=%s desc=%s len=%s",
                  code, desc, len(text or ""))
    return None


def _tg_send_report_with_button(chat_id, text, button_text="Otkryt otchet", button_url=None, rate_dept=None):
    """Send text with an inline button via Telegram Bot API.

    Наряд #561: кнопка на /miniapp/<id> — web_app-кнопка (Telegram открывает
    Mini App с initData, иначе require_telegram отдаёт bootstrap-страницу);
    прочие URL и дефолт t.me/FosvedMiniApp — прежняя обычная url-кнопка.
    Наряд #567: текст > 4000 идёт частями ≤ 4000 — части 1..n-1 через
    _tg_send_message без кнопки, последняя — с кнопкой; возврат — message_id
    последней части. Не ушедшая часть — log.error с её номером.
    """
    if not TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN not set, cannot send report")
        return None
    parts = _tg_split_report(text, limit=4000)
    if len(parts) > 1:
        log.info("Telegram sendReport: long text split into %d parts (len=%d)",
                 len(parts), len(text or ""))
    if button_url and (button_url.startswith(RENDER_URL) or "/miniapp/" in button_url):
        btn = {"text": button_text, "web_app": {"url": button_url}}
    else:
        btn = {"text": button_text, "url": button_url or "https://t.me/FosvedMiniApp"}
    # №587 A.2: ряд оценки — вторым рядом на последней части (если dept известен)
    rate_rid, rate_markup = (None, None)
    if rate_dept:
        rate_rid, rate_markup = _owner_rate_row(rate_dept, "report")
    rate_rows = [rate_markup["inline_keyboard"][0]] if rate_markup else []
    mid = None
    for i, part in enumerate(parts):
        if i < len(parts) - 1:
            mid = _tg_send_message(chat_id, part)  # части 1..n-1 — без кнопки
        else:
            mid = _tg_send_one_with_button(chat_id, part, btn, extra_rows=rate_rows)  # последняя — с кнопкой
        if mid is None:
            log.error("Telegram sendReport: part %d/%d not delivered (len=%d)",
                      i + 1, len(parts), len(part))
    if rate_rid is not None and mid is not None:
        _rate_note_message(rate_rid, mid)
    return mid

def _tg_get_file(file_id):
    """Get file path from Telegram Bot API given a file_id.
    Наряд #567: в лог — status/desc, без {e}."""
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile"
    resp = None
    try:
        resp = http_requests.get(url, params={"file_id": file_id}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok") and data.get("result", {}).get("file_path"):
            return data["result"]["file_path"]
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram getFile failed: status=%s desc=%s", code, desc)
    return None


def _tg_get_file_info(file_id):
    """Наряд #823 п.1: file_path + file_size одним вызовом getFile.

    Капа размера применяется ДО скачивания: file_size приходит прямо в
    ответе getFile (для многих типов заполнен; может отсутствовать —
    тогда решает streaming-гвард _tg_download_file). Возврат dict
    {file_path, file_size} или None (тот же класс неудачи, что _tg_get_file).
    """
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile"
    resp = None
    try:
        resp = http_requests.get(url, params={"file_id": file_id}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        result = data.get("result") or {}
        if data.get("ok") and result.get("file_path"):
            return {"file_path": result["file_path"],
                    "file_size": result.get("file_size")}
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram getFile failed: status=%s desc=%s", code, desc)
    return None


def _tg_download_file(file_path):
    """Download a file from Telegram Bot API given its file_path.

    Наряд #823 п.1 (media hardening): streaming-скачивание чанками с
    накопительным потолком media_guard.max_file_bytes(). Content-Length
    проверяется, если есть, но не считается гарантией (может отсутствовать
    или врать) — реальный обрыв по сумме прочитанных байт. Превышение →
    None + audit media_rejected (исход «скачано частично и выброшено»
    невозможен: чанки не накапливаются в памяти сверх капы).
    """
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
    resp = None
    try:
        from proxy.media_guard import max_file_bytes
        cap = max_file_bytes()
        resp = http_requests.get(url, timeout=60, stream=True)
        resp.raise_for_status()
        clen = resp.headers.get("Content-Length")
        if clen is not None:
            try:
                if int(clen) > cap:
                    _audit_media_rejected(file_path, int(clen),
                                          f"Content-Length {clen} > капы {cap}")
                    return None
            except ValueError:
                pass  # кривой заголовок — решит накопительный счётчик
        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            total += len(chunk)
            if total > cap:
                _audit_media_rejected(file_path, total,
                                      f"превышена капа {cap} байт при скачивании")
                resp.close()
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram file download failed: status=%s desc=%s", code, desc)
    return None


def _audit_media_rejected(file_path, size, reason):
    """Наряд #823: audit media_rejected на транспортном уровне (streaming-гвард).

    Локальный импорт _log_audit (как _query в соседних функциях): избегаем
    цикла импортов core↔telegram на уровне заголовка. Любая ошибка аудита —
    только в журнал, решение гварда не меняет.
    """
    log.warning("media_rejected: %s bytes=%s reason=%s", file_path[:120], size, reason)
    try:
        from proxy.core import _log_audit
        _log_audit("media_rejected", {"file_path": str(file_path)[:120],
                                      "bytes": int(size) if size else 0,
                                      "reason": str(reason)[:200]})
    except Exception as e:  # noqa: BLE001
        log.error("media_rejected audit failed: %s", e)


def _tg_send_photo(chat_id, photo_path, caption=None, parse_mode=None, reply_markup=None):
    """Send a photo via Telegram Bot API using multipart upload.

    SHOP-5 (#172): parse_mode (HTML-caption с кликабельными ссылками) и
    reply_markup (inline URL-кнопки «Купить») — опциональны, старые
    вызовы без них работают как раньше.
    """
    if not TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN not set, cannot send photo")
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    resp = None
    try:
        with open(photo_path, 'rb') as f:
            payload = {'chat_id': chat_id}
            if caption:
                payload['caption'] = caption[:1000]
            if parse_mode:
                payload['parse_mode'] = parse_mode
            if reply_markup:
                payload['reply_markup'] = reply_markup
            resp = http_requests.post(url, data=payload, files={'photo': f}, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        if data.get('ok'):
            return data['result'].get('message_id')
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram sendPhoto failed: status=%s desc=%s", code, desc)
    return None


def _tg_send_document(chat_id, file_path, caption=None):
    """Send a document via Telegram Bot API using multipart upload."""
    if not TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN not set, cannot send document")
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    resp = None
    try:
        with open(file_path, "rb") as f:
            data = {"chat_id": chat_id}
            if caption:
                data["caption"] = caption[:1024]
            resp = http_requests.post(url, data=data, files={"document": f}, timeout=60)
            resp.raise_for_status()
            j = resp.json()
            if j.get("ok"):
                return j["result"].get("message_id")
            log.error("sendDocument not ok: ok=%s error_code=%s description=%s",
                      j.get("ok"), j.get("error_code"), j.get("description"))
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        log.error("Telegram sendDocument failed: status=%s desc=%s", code, desc)
    return None

def _safe_filename_part(s, maxlen=40):
    """Make a filesystem/Telegram-safe filename fragment from arbitrary text."""
    s = (s or "").strip()
    out = []
    for ch in s:
        if ch.isalnum() or ch in "-_ ":
            out.append(ch)
        else:
            out.append(" ")
    cleaned = " ".join("".join(out).split())
    cleaned = cleaned.replace(" ", "_")
    return cleaned[:maxlen] or "report"


def _send_chat_action_loop(chat_id, action="typing", interval=5):
    """Send typing/action indicator to Telegram in a loop. Returns a stop event."""
    stop = threading.Event()

    def _loop():
        while not stop.is_set():
            try:
                _tg_send_chat_action(chat_id, action)
            except Exception as e:  # noqa: BLE001 — без {e}: URL содержит токен (#567)
                _log_error(f"chat_action send failed for {chat_id}: {type(e).__name__}",
                           source="typing", dept="system", kind="external")
            stop.wait(interval)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return stop

def _tg_send_chat_action(chat_id, action):
    """Send a chat action to Telegram (typing, upload_photo, etc.).
    Наряд #567: в лог — status/desc, без {e}."""
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendChatAction"
    resp = None
    try:
        resp = http_requests.post(url, json={"chat_id": chat_id, "action": action}, timeout=10)
    except Exception as e:  # noqa: BLE001
        code, desc = _tg_err_parts(resp, e)
        _log_error(f"sendChatAction failed for {chat_id}: status={code} desc={desc}",
                   source="typing", dept="system", kind="external")


# ═══ Наряд #817 TG-RICH-1: Rich Messages + sendRichMessageDraft (Bot API 10.1–10.3) ══
# Rich-слой живёт ТОЛЬКО в python: mlog-шлюз /tg-api (#784 ст.4) НЕ расширяется
# (sendRichMessageDraft не входит в белый список — mlog-отправки остаются на
# старом контракте; draft-механика — атрибут LLM-стриминга proxy, а не
# департаментский шаблон). Фолбэк обязателен (DoD #817): старый клиент без
# rich-поддержки получает прежний путь — sendChatAction + HTML-сообщение,
# деградация без потерь.
_RICH_DRAFT_INTERVAL = float(os.environ.get("TG_RICH_DRAFT_INTERVAL", "5"))
_RICH_UNSUPPORTED_MARKERS = ("method not found", "method not supported",
                             "not supported", "unknown method")

# [chat_id] = {"stop": threading.Event} — активные draft-лупы; гасятся по
# MessageGenerationStopped (Bot API 10.3, кнопка Стоп у владельца).
_active_rich_drafts = {}
_rich_drafts_lock = threading.Lock()


def _tg_send_rich_draft(chat_id, text, done=False):
    """sendRichMessageDraft (10.1): частичный ответ-черновик в чат.

    Возврат (sent, supported):
      sent      — Telegram принял draft (ok=true);
      supported — метод доступен клиенту. False = старый клиент → вызывающий
                  ОБЯЗАН фолбэкнуться на sendChatAction + HTML (DoD #817).
    Сеть/таймаут/не-JSON — supported=True (исход неизвестен, луп повторит):
    слепой отказ метода не доказан. #567: в лог — без URL с токеном."""
    if not TELEGRAM_BOT_TOKEN:
        return False, True
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendRichMessageDraft"
    payload = {"chat_id": chat_id, "text": text or ""}
    if done:
        payload["done"] = True
    resp = None
    try:
        resp = http_requests.post(url, json=payload, timeout=10)
    except Exception:  # noqa: BLE001 — без {e}: URL содержит токен (#567)
        return False, True
    if resp.status_code == 404:
        return False, False
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return False, True
    if not data.get("ok"):
        desc = str(data.get("description", "")).lower()
        if resp.status_code == 400 and any(m in desc for m in _RICH_UNSUPPORTED_MARKERS):
            return False, False
        return False, True
    return True, True


def _send_rich_draft_loop(chat_id, initial_text, interval=None):
    """Стриминг-луп черновика (пилот — Yana, #817 D2): первый draft сразу,
    далее каждые RICH_DRAFT_INTERVAL сек — нарастающий прогресс, до стопа.

    Возврат: stop-event (луп жив) или None — sendRichMessageDraft не
    поддержан (старый клиент) → вызывающий фолбэкается на
    _send_chat_action_loop (FO-013, без потерь)."""
    interval = interval or _RICH_DRAFT_INTERVAL
    _sent, supported = _tg_send_rich_draft(chat_id, initial_text)
    if not supported:
        return None
    stop = threading.Event()

    def _loop():
        n = 0
        while not stop.is_set():
            stop.wait(interval)
            if stop.is_set():
                break
            n += 1
            _tg_send_rich_draft(chat_id, f"{initial_text} …{n * int(interval)} c")
        with _rich_drafts_lock:
            if _active_rich_drafts.get(str(chat_id), {}).get("stop") is stop:
                _active_rich_drafts.pop(str(chat_id), None)

    with _rich_drafts_lock:
        _active_rich_drafts[str(chat_id)] = {"stop": stop}
    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return stop


def _rich_draft_finalize(chat_id, stop):
    """Финализация черновика после готовности LLM-ответа: done-draft (10.1,
    Telegram гасит индикатор генерации) + стоп лупа. Вызывающий — /ask;
    не критично: сбой финализации не рвёт доставку финального сообщения."""
    if stop is None:
        return
    try:
        _tg_send_rich_draft(chat_id, "Готово.", done=True)
    except Exception:  # noqa: BLE001
        pass
    stop.set()


def stop_rich_drafts(chat_id):
    """MessageGenerationStopped (10.3): погасить активные draft-лупы чата.
    Возврат: число остановленных лупов (гасятся и при done-финализации)."""
    entry = None
    with _rich_drafts_lock:
        entry = _active_rich_drafts.pop(str(chat_id), None)
    if entry is not None:
        entry["stop"].set()
        return 1
    return 0


def _rich_blocks_payload(blocks):
    """Контракт rich-блоков (задача 3 наряда, честный объём пилота):
    text / details (collapsible) / quote. Таблицы/математика/слайдшоу —
    вне пилота (раскатка по решению владельца после Yana). Неизвестный тип
    блока — громкий ValueError: безмолвные отсечения запрещены (дух FO-007)."""
    out = []
    for b in blocks or []:
        btype = str(b.get("type", ""))
        text = str(b.get("text", ""))
        if btype == "text":
            out.append({"type": "text", "text": text})
        elif btype == "details":
            out.append({"type": "details", "title": str(b.get("title", "")),
                        "text": text})
        elif btype == "quote":
            out.append({"type": "quote", "text": text,
                        "collapsible": bool(b.get("collapsible", True))})
        else:
            raise ValueError(f"unknown rich block type: {btype}")
    if not out:
        raise ValueError("rich blocks payload is empty")
    return out


def send_rich_message(chat_id, blocks, fallback_text=None, dept=None):
    """sendRichMessage (10.1): сообщение из rich-блоков. Фолбэк без потерь:
    rich недоступен клиенту → HTML-сообщение _tg_send_formatted (текст из
    fallback_text или склейка text-блоков). Возврат: message_id или None."""
    payload_blocks = _rich_blocks_payload(blocks)
    plain = fallback_text
    if plain is None:
        plain = "\n\n".join(b["text"] for b in payload_blocks
                            if b.get("type") in ("text", "details"))
    if not TELEGRAM_BOT_TOKEN:
        return _tg_send_formatted(chat_id, plain, dept=dept)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendRichMessage"
    try:
        resp = http_requests.post(url, json={"chat_id": chat_id,
                                             "blocks": payload_blocks}, timeout=15)
        data = resp.json()
        if data.get("ok"):
            return (data.get("result") or {}).get("message_id")
        desc = str(data.get("description", "")).lower()
        if resp.status_code == 404 or (resp.status_code == 400
                                       and any(m in desc for m in _RICH_UNSUPPORTED_MARKERS)):
            log.warning("sendRichMessage unsupported for chat=%s, falling back to HTML", chat_id)
        else:
            log.warning("sendRichMessage not ok for chat=%s, falling back to HTML", chat_id)
    except Exception:  # noqa: BLE001 — без {e}: URL содержит токен (#567)
        log.warning("sendRichMessage network fail, falling back to HTML")
    return _tg_send_formatted(chat_id, plain, dept=dept)


# ═══ FO-013: промежуточные статусы и кусочная отправка (issue #73) ══════════
_TG_STATUS_MIN_INTERVAL = 10.0   # анти-спам: статус-сообщение не чаще, сек
_status_last = {}
_status_lock = threading.Lock()


def tg_status(chat_id, text, dept=None, force=False):
    """Промежуточный статус («маршрутизирую», «OSP анализирует») с анти-спамом.

    Возврат: True — отправлено, False — срезано лимитом частоты.
    typing-индикатор отдельным лимитом не гнобится — он не пишёт сообщений.
    """
    if not chat_id:
        return False
    now = time.monotonic()
    with _status_lock:
        last = _status_last.get(str(chat_id), 0.0)
        if not force and (now - last) < _TG_STATUS_MIN_INTERVAL:
            return False
        _status_last[str(chat_id)] = now
    mid = _tg_send_formatted(chat_id, text, dept=dept)
    return mid is not None


def tg_split_long(text, limit=3800):
    """Резать длинный текст на смысловые куски ≤ limit (по границам абзацев).

    Фаза 2 FO-013: llm_proxy сам владеет Telegram API — длинный ответ уходит
    кусками по мере готовности. Задел склейки с №275: куски — цельные абзацы.
    """
    text = text or ""
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for block in text.split("\n\n"):
        candidate = (cur + "\n\n" + block) if cur else block
        if len(candidate) <= limit:
            cur = candidate
            continue
        if cur:
            parts.append(cur)
            cur = ""
        while len(block) > limit:
            cut = block.rfind("\n", 0, limit + 1)
            if cut < limit * 0.5:
                cut = block.rfind(". ", 0, limit)
            if cut < limit * 0.5:
                cut = limit
                parts.append(block[:cut].rstrip())
                block = block[cut:].lstrip()
            else:
                parts.append(block[:cut + 1].rstrip())
                block = block[cut + 1:].lstrip()
        cur = block
    if cur:
        parts.append(cur)
    return parts


def tg_send_long(chat_id, text, dept=None, limit=3800):
    """Отправка длинного ответа кусками. Возврат: список message_id."""
    parts = tg_split_long(text, limit)
    ids = []
    for i, part in enumerate(parts):
        mid = _tg_send_formatted(chat_id, part, dept=dept)
        if mid is not None:
            ids.append(mid)
        if i < len(parts) - 1:
            time.sleep(0.6)  # анти-флуд Telegram
    return ids

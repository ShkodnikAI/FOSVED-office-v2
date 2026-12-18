#!/usr/bin/env python3
"""proxy/approval.py — #819 APPROVAL-1: tamper-proof approval-слой поверх Guardian.

Третий слой поверх FO-015 Guardian (слои не обходят друг друга, п.5 наряда):
  1-й (Guardian visible_tools) — deny скрывает тулзу от LLM;
  2-й (Guardian check/enforce)  — «кому можно» (dept, permission);
  3-й (этот модуль)             — «что требует явного ДА владельца В МОМЕНТ
                                   ИСПОЛНЕНИЯ» — с фиксацией payload.

Закрывает щель ask-flow Guardian: там одобряется ПРАВО (dept, permission),
а параметры вызова не фиксируются — «подмена параметров после одобрения»
не детектируется. Здесь каждый запрос approvals несёт payload_hash
(SHA-256 по canonical JSON), verify сверяет его с фактическим payload.

Механика (референс approval-store.py моста telegram-muse-bridge):
  - TTL 30 мин: expires_at, expired → auto-deny (verify гасит APPROVED);
  - single-use consume: APPROVED → CONSUMED на первом verify;
  - tamper-proof: verify требует status==APPROVED И точное совпадение
    payload_hash — подмена параметров отклоняется (DoD наряда);
  - риск-классификация: low (read/search/draft/analyze…) ходит без
    одобрений — иначе офис встанет; high (delete, pay, revoke, shell, exec,
    modify_config…) — требует inline-approval владельца.
  - доставка — ephemeral messages (Telegram 10.2, видно только владельцу+
    боту) с fallback на обычное сообщение владельцу (прод без 10.2 работает,
    аудит фиксирует канал); после решения — replace_callback_query_message
    + DisabledButton (10.3) — кнопка гаснет без перерисовки (мягкий вызов).

Границы наряда: Guardian-матрица не тронута; Stars/TON-платёжные фичи (10.4)
вне наряда. Список high-ключей — стартовый, из тела #819 (решение владельца
D3 17.12: расширение — только словом владельца).
"""
import hashlib
import json
import os
import uuid
from contextlib import closing
from datetime import datetime, timezone

from proxy.core import _db, _get_setting, _log_audit, log
from proxy.telegram import _tg_send_message

APPROVAL_TTL_MINUTES = 30
APPROVAL_TABLE = "approvals"

# Стартовый список высокорисковых ключей — из тела #819 (D3: расширение —
# только словом владельца; список не расширять нарядом автоматически).
HIGH_RISK_KEYWORDS = (
    "delete", "drop", "truncate", "pay", "payment", "charge", "transfer",
    "revoke", "rotate_secret", "reset_password", "shell", "exec", "system",
    "eval", "write_file", "modify_config", "set_config", "rm_", "chmod",
    "chown", "unlock", "lockdown", "grant",
)
# Низкорисковые — явный белый список для читаемости аудита (не ограничитель:
# всё, что не high, — low).
LOW_RISK_KEYWORDS = (
    "read", "search", "draft", "analyze", "list", "status", "summary",
    "fetch", "preview", "query", "get", "health", "report",
)

_SCHEMA_READY_FOR = set()  # схема ensured для этих файлов БД (тесты подменяют core.DB_FILE)


def ensure_approval_schema():
    """Идемпотентный DDL: CREATE TABLE/INDEX IF NOT EXISTS.

    Кэш — по фактическому core.DB_FILE на вызов (не модульный флаг: тесты
    подменяют базу через monkeypatch — флаг «один раз на процесс» ломал
    все последующие тесты с «no such table: approvals»).
    """
    from proxy import core
    key = str(core.DB_FILE)
    if key in _SCHEMA_READY_FOR:
        return
    # #569-идиома: соединение закрывается на любом пути (closing), транзакция
    # — commit через with-conn; утечка conn держит WRITE-лок и фреймы.
    with closing(_db()) as conn, conn:
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {APPROVAL_TABLE} (
            approval_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT '',
            chat_id TEXT NOT NULL DEFAULT '',
            dept TEXT NOT NULL,
            action_summary TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            expires_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING'
                       CHECK(status IN ('PENDING','APPROVED','DENIED','CONSUMED')),
            decided_at TEXT
        )""")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_approvals_status ON {APPROVAL_TABLE}(status)")
    _SCHEMA_READY_FOR.add(key)


def payload_hash(payload) -> str:
    """SHA-256 canonical JSON: отсортированные ключи, без пробелов —
    порядок ключей и форматирование не влияют (verify детерминирован)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classify(permission: str, payload=None) -> str:
    """low / high по строке права и ключам payload (стартовый список #819)."""
    text = str(permission or "").lower()
    if payload is not None:
        try:
            text += " " + " ".join(str(k) for k in (payload if isinstance(payload, dict) else [])).lower()
        except Exception as e:  # noqa: BLE001 — FO-007: не молчим, классификация видна в логе
            log.warning("[approval] classify: payload keys unreadable: %s", type(e).__name__)
    for kw in HIGH_RISK_KEYWORDS:
        if kw in text:
            return "high"
    return "low"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ── Доставка (hooks — тесты подменяют; сетевые вызовы мягкие) ─────────────
def _tg_api_call(method: str, payload: dict) -> dict:
    """Мягкий вызов Telegram Bot API (10.2/10.3-методы в проде могут быть
    недоступны — caller обязан иметь fallback). Без URL/токена в логах (#567)."""
    from proxy.telegram import TELEGRAM_BOT_TOKEN
    if not TELEGRAM_BOT_TOKEN:
        return {"ok": False}
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        import requests
        resp = requests.post(url, json=payload, timeout=30)
        return resp.json()
    except Exception as e:  # noqa: BLE001 — тип сбоя в лог, без URL/токена
        log.info(f"[approval] tg {method} unavailable: {type(e).__name__}")
        return {"ok": False}


def _send_approval_request(chat_id: str, text: str, kb: dict) -> dict:
    """Ephemeral message (Telegram 10.2) — видно только владельцу+боту.
    Прод без 10.2 → fallback обычное sendMessage владельцу (аудит канала)."""
    res = _tg_api_call("sendMessageEphemeral", {
        "chat_id": chat_id, "text": text, "reply_markup": kb})
    if res.get("ok"):
        return {"channel": "ephemeral"}
    _tg_send_message(chat_id, text, reply_markup=kb)
    return {"channel": "fallback_private"}


def _replace_callback_with_disabled(chat_id: str, message_id, text: str) -> bool:
    """replace_callback_query_message + DisabledButton (10.3): кнопка гаснет
    без перерисовки. Мягкий вызов: прод без 10.3 — просто пропускает."""
    kb = {"inline_keyboard": [[{"text": "✅ Решено владельцем", "disabled": True}]]}
    res = _tg_api_call("replaceCallbackQueryMessage", {
        "chat_id": chat_id, "message_id": message_id,
        "text": text, "reply_markup": kb})
    return bool(res.get("ok"))


# ── Запрос одобрения ──────────────────────────────────────────────────────
def request_approval(dept: str, permission: str, payload, chat_id=None, user_id="") -> dict:
    """High-risk вызов без живого approval: фиксирует payload, шлёт владельцу
    inline-запрос, действие НЕ исполняется (verdict deny). Возвращает approval_id."""
    ensure_approval_schema()
    approval_id = uuid.uuid4().hex[:16]
    chat_id = str(chat_id or _owner_chat_id())
    phash = payload_hash(payload)
    with closing(_db()) as conn, conn:
        conn.execute(
            f"INSERT INTO {APPROVAL_TABLE} "
            "(approval_id, user_id, chat_id, dept, action_summary, payload_hash, expires_at, status) "
            "VALUES (?,?,?,?,?,?, datetime('now', '+30 minutes'), 'PENDING')",
            [approval_id, str(user_id), chat_id, dept,
             f"{dept}: {permission}", phash])
    kb = {"inline_keyboard": [[
        {"text": "✅ Да", "callback_data": f"approval:{approval_id}:approve"},
        {"text": "❌ Нет", "callback_data": f"approval:{approval_id}:deny"},
    ]]}
    summary = json.dumps(payload, ensure_ascii=False)[:300] if not isinstance(payload, str) else payload[:300]
    channel = _send_approval_request(
        chat_id,
        f"🔐 Approval: «{dept}» запрашивает высокорисковое действие\n"
        f"<code>{permission}</code>\n"
        f"payload: <code>{summary}</code>\n"
        f"hash: <code>{phash[:16]}</code> (TTL 30 мин)",
        kb)
    _log_audit("approval_request", {
        "approval_id": approval_id, "dept": dept, "permission": permission,
        "payload_hash": phash, "channel": channel.get("channel")}, "approval")
    return {"ok": True, "approval_id": approval_id, "payload_hash": phash,
            "channel": channel.get("channel"), "verdict": "deny",
            "reason": "approval requested, action not executed"}


def answer_approval(approval_id: str, decision: str, chat_id=None, message_id=None) -> dict:
    """Inline-решение владельца: approve → APPROVED, deny → DENIED.
    Expired → auto-deny. После решения — гасим кнопки (мягко)."""
    ensure_approval_schema()
    if decision not in ("approve", "deny"):
        return {"ok": False, "error": "decision must be approve|deny"}
    with closing(_db()) as conn, conn:
        rows = conn.execute(
            f"SELECT status, expires_at, chat_id, dept, action_summary "
            f"FROM {APPROVAL_TABLE} WHERE approval_id = ?", [approval_id]).fetchall()
        if not rows:
            return {"ok": False, "error": "unknown approval_id"}
        row = rows[0]
        status, expires_at = str(row["status"]), str(row["expires_at"])
        chat = str(row["chat_id"])
        if decision == "deny":
            conn.execute(
                f"UPDATE {APPROVAL_TABLE} SET status='DENIED', decided_at=datetime('now') "
                f"WHERE approval_id = ?", [approval_id])
            verdict = {"ok": True, "verdict": "deny", "note": "owner denied"}
        elif status != "PENDING":
            verdict = {"ok": False, "error": f"already {status}"}
        elif str(row["expires_at"]) <= _now_iso():
            conn.execute(
                f"UPDATE {APPROVAL_TABLE} SET status='DENIED', decided_at=datetime('now') "
                f"WHERE approval_id = ?", [approval_id])
            verdict = {"ok": True, "verdict": "deny", "note": "expired → auto-deny"}
        else:
            conn.execute(
                f"UPDATE {APPROVAL_TABLE} SET status='APPROVED', decided_at=datetime('now') "
                f"WHERE approval_id = ?", [approval_id])
            verdict = {"ok": True, "verdict": "allow", "note": "owner approved"}
    _log_audit("approval_answer", {"approval_id": approval_id, "decision": decision,
                                   "verdict": verdict.get("verdict")}, "approval")
    if message_id is not None:
        _replace_callback_with_disabled(
            chat, message_id,
            f"🔐 {row['dept']}: {row['action_summary']} — решение: {decision}")
    return verdict


def verify(approval_id: str, payload) -> dict:
    """Tamper-proof проверка ДО исполнения: status==APPROVED И payload_hash
    совпадает; single-use: APPROVED → CONSUMED; expired → auto-deny."""
    ensure_approval_schema()
    with closing(_db()) as conn, conn:
        rows = conn.execute(
            f"SELECT status, expires_at, payload_hash FROM {APPROVAL_TABLE} "
            f"WHERE approval_id = ?", [approval_id]).fetchall()
        if not rows:
            return {"verdict": "deny", "reason": "unknown approval_id"}
        row = rows[0]
        status = str(row["status"])
        if status == "APPROVED" and str(row["expires_at"]) <= _now_iso():
            conn.execute(f"UPDATE {APPROVAL_TABLE} SET status='DENIED', decided_at=datetime('now') "
                         f"WHERE approval_id = ?", [approval_id])
            status = "DENIED"
        if status == "PENDING":
            return {"verdict": "deny", "reason": "approval not decided yet"}
        if status == "DENIED":
            return {"verdict": "deny", "reason": "approval denied or expired"}
        if status == "CONSUMED":
            return {"verdict": "deny", "reason": "single-use: already consumed"}
        # hash фиксировался от РАБОЧИХ параметров (request_approval — payload
        # без служебных ключей); при повторном вызове мост добавляет
        # __approval_id — служебные ключи из сверки исключаются, любая подмена
        # рабочих параметров меняет hash (tamper-proof остаётся)
        if isinstance(payload, dict):
            payload_for_hash = {k: v for k, v in payload.items()
                                if k not in ("__approval_id", "approval_id")}
        else:
            payload_for_hash = payload
        if str(row["payload_hash"]) != payload_hash(payload_for_hash):
            _log_audit("approval_tamper_reject", {"approval_id": approval_id}, "approval")
            return {"verdict": "deny", "reason": "payload_hash mismatch — parameters tampered after approval"}
        conn.execute(f"UPDATE {APPROVAL_TABLE} SET status='CONSUMED', decided_at=datetime('now') "
                     f"WHERE approval_id = ?", [approval_id])
    _log_audit("approval_consumed", {"approval_id": approval_id}, "approval")
    return {"verdict": "allow", "reason": "owner-approved payload verified"}


class ApprovalDenied(PermissionError):
    """Третий контур: high-risk без живого approval не исполняется."""


def enforce_payload(dept: str, permission: str, payload, chat_id=None, user_id="") -> dict:
    """Единая точка принуждения для high-risk: Guardian проверяется РАНЬШЕ
    вызывающим (слои не обходят друг друга, п.5 наряда).
    low → allow без одобрений; high → только с живым approval_id в payload.
    Внутренний сбой слоя — fail-CLOSED для high (DoD: высокорисковое без
    approval не исполняется), low живёт всегда."""
    verdict = classify(permission, payload)
    if verdict == "low":
        return {"verdict": "allow", "reason": "low-risk (no approval required)"}
    # high: payload может нести approval_id из ранее одобренного запроса
    approval_id = ""
    inner = payload if isinstance(payload, dict) else {}
    for key in ("__approval_id", "approval_id"):
        if key in inner:
            approval_id = str(inner[key])
            break
    if not approval_id:
        req = request_approval(dept, permission, payload, chat_id=chat_id, user_id=user_id)
        return {"verdict": "deny", "reason": req["reason"], "approval_id": req["approval_id"]}
    res = verify(approval_id, payload)
    if res["verdict"] != "allow":
        raise ApprovalDenied(f"Approval: {dept} denied '{permission}' ({res['reason']})")
    return res


def _owner_chat_id():
    val = _get_setting("owner_chat_id")
    if val:
        return val
    return os.environ.get("OWNER_CHAT_ID") or os.environ.get("TELEGRAM_ARCHIVE_CHANNEL_ID", "")

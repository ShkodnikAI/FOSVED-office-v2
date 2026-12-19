"""Наряд #822 GROUP-ROUTER-1: zero-token роутер групповых чатов (python-слой).

Решения роутера (WAKE/AMBIENT/DROP) принимает mlog (app.mlog GroupRouter) —
zero-token, по полям update без LLM. Python-слой — только инфраструктура:

- `POST /group-router/unknown` — audited-журнал неавторизованных источников
  `data/unknown_senders.json` (JSONL-строки, append с лок-ом; эталон моста
  router.py): DROP-решения mlog попадают сюда с метаданными без текста
  (privacy — длина, не содержимое);
- `GET /group-router/botname` — @username бота (getMe-кэш общий с #818
  proxy/topics.py) для WAKE-детекции @mention в mlog: {"username": str|""}.

Границы наряда: личные чаты владельца не трогаем (роутер в mlog отсекает
chat.type != private); AMBIENT-подмешивание — только явно разрешённым
департаментам (kv group_router_ambient_depts, fail-closed default off);
ephemeral-одобрения — APPROVAL-1 #819.
"""
import json
import os
import threading
import time

from flask import request, jsonify

from proxy.core import app, log, _log_error

_JOURNAL_MAX_BYTES = 2 * 1024 * 1024  # ротация: 2 МБ → .1-суффикс
_journal_lock = threading.Lock()


def _journal_path():
    data_dir = os.environ.get("GROUP_ROUTER_DATA_DIR", "data")
    if not os.path.isdir(data_dir):
        try:
            os.makedirs(data_dir, exist_ok=True)
        except Exception:  # noqa: BLE001 — прод создаёт data/ заранее
            pass
    return os.path.join(data_dir, "unknown_senders.json")


def _journal_append(entry):
    """JSONL-append с лок-ом и простой ротацией (эталон моста: unknown_senders.json)."""
    with _journal_lock:
        path = _journal_path()
        try:
            if os.path.exists(path) and os.path.getsize(path) > _JOURNAL_MAX_BYTES:
                os.replace(path, path + ".1")  # один поколенческий суффикс
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return True
        except Exception as e:  # noqa: BLE001
            _log_error(f"unknown_senders journal write failed: {type(e).__name__}",
                       source="group_router", dept="system", kind="internal")
            return False


@app.post("/group-router/unknown")
def group_router_unknown():
    """DROP-решение mlog-роутера: неавторизованный источник → журнал.

    Тело: {chat_id, user_id, username?, first_name?, text_len, ts} — без
    текста сообщения (privacy: только метаданные). Отвечает {ok, journal},
    полный отказ — 200 + ok=false (mlog TryVal не рвётся)."""
    d = request.get_json(force=True, silent=True) or {}
    chat_id = str(d.get("chat_id", ""))
    user_id = str(d.get("user_id", ""))
    if not chat_id or not user_id:
        return jsonify({"ok": False, "error": "chat_id/user_id пуст"}), 400
    entry = {
        "ts": float(d.get("ts") or time.time()),
        "chat_id": chat_id,
        "user_id": user_id,
        "username": str(d.get("username", ""))[:64],
        "first_name": str(d.get("first_name", ""))[:64],
        "text_len": int(d.get("text_len", 0) or 0),
    }
    ok = _journal_append(entry)
    return jsonify({"ok": ok, "journal": "unknown_senders.json"})


@app.get("/group-router/botname")
def group_router_botname():
    """@username бота (getMe-кэш общий с proxy/topics.py, #818) — для
    WAKE-детекции @mention в mlog. Пусто — упоминание недетектируемо
    (mlog честно уходит в AMBIENT/DROP-логику)."""
    from proxy.topics import _tg_bot_username
    username = _tg_bot_username()
    return jsonify({"username": username or ""})

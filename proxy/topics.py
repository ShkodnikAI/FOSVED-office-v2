"""Наряд #818 TG-TOPICS-1: нативные топики департаментов в личном чате владельца.

Bot API 9.4 (09.02.2026) — createForumTopic в private chats; 10.4 (09.11.2026) —
глубокие ссылки t.me/<bot_username>/<message_thread_id> на топик в личке;
10.5 (22.11.2026) — has_topic_sidebar (сайдбар топиков как точка входа).

Архитектура (границы наряда):
- Токен не пересекает mlog-слой: createForumTopic/getMe — python-only, шлюз
  /tg-api (белый список #784 ст.4) НЕ расширяется — как rich-слой #817;
- маппинг топик↔департамент хранит mlog kv (office state: dept_topic_<dept>,
  topic_dept_<thread>, dept_link_<dept>); python — обёртка без состояния;
- маршрутизация сообщений из топика — app.mlog WebhookBody (диспетчер
  профильного Handle<Dept> без команды; команды — приоритет, legacy);
- групповые чаты — GROUP-ROUTER-1 #822 (не смешиваем, там fail-closed роутер);
- managed bots не заводим (решение владельца 17.12 — топики, не боты).
"""
import threading

from flask import request, jsonify

from proxy.core import (
    app, log, _log_error, TELEGRAM_BOT_TOKEN, http_requests, DEPT_NAMES,
)

# Топики заводим для рабочих департаментов (osp_list идиомы DispatchYanaDelegation);
# yana/admin — сам диспетчер и системный слой, их контур — основной чат.
TOPIC_DEPTS = ("osp", "lz", "expert", "marketing", "finance", "legal", "dev",
               "design", "qa", "visual", "engineering", "kavalnya")

_bot_username_lock = threading.Lock()
_bot_username = None


def _tg_create_forum_topic(chat_id, name):
    """createForumTopic (Bot API 9.4) в личном чате владельца.

    Возврат: message_thread_id или None (сбой/нет токена). #567: в лог —
    status/description, без URL с токеном."""
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/createForumTopic"
    resp = None
    try:
        resp = http_requests.post(url, json={"chat_id": chat_id,
                                             "name": name[:120]}, timeout=10)
        data = resp.json()
        if data.get("ok"):
            return (data.get("result") or {}).get("message_thread_id")
        log.warning("createForumTopic not ok: code=%s desc=%s",
                    resp.status_code, data.get("description"))
    except Exception:  # noqa: BLE001 — без {e}: URL содержит токен (#567)
        code = getattr(resp, "status_code", None) if resp is not None else None
        _log_error(f"createForumTopic network fail: status={code}",
                   source="topics", dept="system", kind="external")
    return None


def _tg_bot_username():
    """@username бота (getMe, кэш на процесс) — для глубоких ссылок
    t.me/<bot>/<thread> (10.4). Возврат: str или None."""
    global _bot_username
    with _bot_username_lock:
        if _bot_username:
            return _bot_username
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getMe"
    try:
        resp = http_requests.get(url, timeout=10)
        data = resp.json()
        if data.get("ok"):
            username = (data.get("result") or {}).get("username")
            if username:
                with _bot_username_lock:
                    _bot_username = str(username)
                return _bot_username
    except Exception:  # noqa: BLE001 — без {e}: URL содержит токен (#567)
        pass
    return None


def _reset_bot_username_cache():
    """Тест-харнесс: сброс кэша getMe."""
    global _bot_username
    with _bot_username_lock:
        _bot_username = None


@app.post("/topics/ensure")
def topics_ensure():
    """mlog /topics (TopicsBootstrap) → топик департамента в личке владельца.

    Создаёт топик и возвращает {ok, thread_id, deep_link}. Повторный вызов
    для того же департамента СОЗДАСТ дубликат — идемпотентность держит mlog
    kv (dept_topic_<dept>), python без состояния (честный объём наряда)."""
    d = request.get_json(force=True, silent=True) or {}
    chat_id = str(d.get("chat_id", ""))
    dept = str(d.get("dept", ""))
    if not chat_id or not dept:
        return jsonify({"ok": False, "error": "chat_id/dept пуст"}), 400
    if dept not in TOPIC_DEPTS:
        return jsonify({"ok": False, "error": f"dept вне списка топиков: {dept}"}), 400
    name = DEPT_NAMES.get(dept, dept)
    thread_id = _tg_create_forum_topic(chat_id, name)
    if thread_id is None:
        _log_error(f"topics/ensure failed: dept={dept}",
                   source="topics", dept=dept, kind="external")
        return jsonify({"ok": False, "error": "createForumTopic недоступен "
                                              "(токен/сеть/Bot API 9.4)"}), 200
    username = _tg_bot_username()
    deep_link = f"https://t.me/{username}/{thread_id}" if username else ""
    return jsonify({"ok": True, "thread_id": thread_id, "deep_link": deep_link,
                    "dept": dept})

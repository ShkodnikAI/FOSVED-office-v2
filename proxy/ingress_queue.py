#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #820 INGRESS-1: долговечная очередь Telegram-ingress + UNKNOWN-гвард.

Проблема: Telegram → reverse_proxy → app.mlog (WebhookBody) обрабатывает
обновление в памяти. Если mlog/proxy/LLM умирают посреди обработки,
сообщение теряется без следа: у Telegram вебхук уже принят (или ретрай
гасится 90-секундным webhook_dedup), персистентного состояния нет.

Родственник — #786 (ночной outbox: сбой INSERT роняет NightSlot, гонка
sent_at). Подход общий (гварды на каждом переходе, честный журнал), но
контуры НЕ сливаются: тут — файловая очередь ingress (без новых таблиц
SQLite, ~140 и так под нагрузкой), там — owner_outbox.

State-машина события (файл <event_id>.json, атомарная запись fsync):
  RECEIVED → PENDING → PROCESSING → DONE
                        │            │ сбой обработки
                        ▼            ▼
                     PROCESSING   RETRY (экспоненциальный backoff,
                     (владелец      next_attempt_at) → PENDING-ветка
                      pid+hb)       опроса; после MAX_ATTEMPTS →
                                    DEAD_LETTER (+ dead_letter.jsonl
                                    для ручного разбора в главном чате).

kill -9 посреди PROCESSING: событие уже персистентно (запись была при
PENDING→PROCESSING); recover_stale() возвращает его в PENDING — сообщение
не теряется, обработка повторяется (DoD наряда).

Дедуп повторной доставки Telegram: event_id детерминирован —
u<update_id> при наличии update_id, иначе h<sha256(payload)[:16]
(canonical json, sort_keys). enqueue идемпотентен: существующий event_id
не создаёт второй файл.

Один poller на токен: flock на .watch.lock (плюс fsync) — второй процесс/
поток честно уходит (защита от дублирующих poller'ов и класса Telegram 409).

UNKNOWN-гвард отправки (send_ledger.jsonl, окно 24 ч): таймаут записи
ответа (network timeout до Telegram) фиксируется как UNKNOWN — исход
неизвестен, сообщение могло дойти. Повтор той же отправки (метод+chat+
payload_hash) в окне блокируется — вслепую дублировать запрещено.
Статусы: SENT (ok:true от Telegram), FAILED (явный отказ Telegram),
UNKNOWN (таймаут/сеть). sendChatAction/getFile — вне гварда (без
видимого содержимого, повтор безопасен).
"""
import errno
import fcntl
import hashlib
import json
import logging
import os
import time

log = logging.getLogger("proxy.ingress_queue")

# ── Конфигурация (env-изирована, как весь офис) ────────────────────────────

def _queue_dir():
    """Каталог очереди: DATABASE_PATH/ingress_queue (рядом с fosved.db)."""
    base = os.environ.get("DATABASE_PATH", "./data")
    return os.path.join(base, "ingress_queue")


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


MAX_ATTEMPTS = lambda: _env_int("INGRESS_MAX_ATTEMPTS", 5)          # → DEAD_LETTER
RETRY_BASE_SEC = lambda: _env_int("INGRESS_RETRY_BASE_SEC", 5)      # backoff база
RETRY_CAP_SEC = lambda: _env_int("INGRESS_RETRY_CAP_SEC", 3600)     # потолок backoff
STALE_HB_SEC = lambda: _env_int("INGRESS_STALE_HB_SEC", 900)        # PROCESSING без hb
LEDGER_WINDOW_H = lambda: _env_int("INGRESS_LEDGER_WINDOW_H", 24)   # окно UNKNOWN

# Вне UNKNOWN-гварда: нет видимого содержимого — повтор безопасен.
LEDGER_EXEMPT_METHODS = frozenset({"sendChatAction", "getFile"})


# ── Атомарная запись: tmp → fsync файла → rename → fsync каталога ─────────

def _fsync_dir(d):
    try:
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as e:
        # fsync каталога не поддержан ФС — записи уже fsync-нуты, не критично
        log.warning("[ingress_queue/fsync_dir] dir fsync unavailable: %s", e)


def atomic_write_json(path, data):
    """Атомарная запись JSON с fsync (наряд: fsync на каждую запись)."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(os.path.dirname(path) or ".")


def atomic_append_jsonl(path, record):
    """Аппенд JSONL-строки с fsync (dead_letter.jsonl, send_ledger.jsonl)."""
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


# ── flock-обёртка (один мутатор состояния и один poller на токен) ──────────

class _DirLock:
    """fcntl flock на файл-замок; blocking=False → честный отказ."""

    def __init__(self, path):
        self.path = path
        self._fd = None

    def acquire(self):
        self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(self._fd)
            self._fd = None
            if e.errno in (errno.EACCES, errno.EAGAIN):
                return False
            raise
        return True

    def release(self):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self):
        self.ok = self.acquire()
        return self

    def __exit__(self, *exc):
        if self.ok:
            self.release()


def _mut_lock():
    return _DirLock(os.path.join(_queue_dir(), "queue.lock"))


def _watch_lock_path(token="default"):
    """Замок poller'а на токен: .watch.lock (один poller на токен, 409-класс)."""
    if token and token != "default":
        suffix = hashlib.sha256(token.encode()).hexdigest()[:12]
        return os.path.join(_queue_dir(), f".watch.{suffix}.lock")
    return os.path.join(_queue_dir(), ".watch.lock")


# ── event_id и дедуп ────────────────────────────────────────────────────────

def event_id_for_payload(payload):
    """Детерминированный event_id: u<update_id> / h<sha256[:16]>."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {"_raw": payload}
    uid = payload.get("update_id")
    if uid not in (None, ""):
        return f"u{uid}"
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return "h" + hashlib.sha256(body.encode()).hexdigest()[:16]


def _event_path(event_id):
    return os.path.join(_queue_dir(), f"{event_id}.json")


def _new_event(event_id, payload, source):
    now = time.time()
    return {
        "event_id": event_id,
        "source": source,
        "state": "PENDING",          # RECEIVED фиксируется фактом записи файла
        "payload": payload,
        "attempts": 0,
        "next_attempt_at": 0.0,
        "created_at": now,
        "updated_at": now,
        "last_error": "",
    }


def enqueue(payload, source="webhook"):
    """Идемпотентная постановка в очередь. Возврат (event_id, is_new, event).

    Дедуп повторной доставки: существующий event_id → файл не трогаем
    (is_new=False), текущее состояние возвращается как есть.
    """
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", errors="replace")
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except ValueError:
            parsed = {"_raw": payload}
        payload = parsed
    event_id = event_id_for_payload(payload)
    d = _queue_dir()
    os.makedirs(d, exist_ok=True)
    with _mut_lock() as lk:
        if not lk.ok:
            # flock занят — всё равно пишем: файл-атомарный, дедуп по имени
            pass
        p = _event_path(event_id)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return event_id, False, json.load(f)
        ev = _new_event(event_id, payload, source)
        atomic_write_json(p, ev)
        return event_id, True, ev


def _load(event_id):
    p = _event_path(event_id)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _save(ev):
    ev["updated_at"] = time.time()
    atomic_write_json(_event_path(ev["event_id"]), ev)


def _transitions_allowed():
    return {
        ("PENDING", "PROCESSING"), ("RETRY", "PROCESSING"),
        ("PROCESSING", "DONE"),
        ("PROCESSING", "RETRY"), ("PROCESSING", "DEAD_LETTER"),
        ("RETRY", "DEAD_LETTER"),
        ("PROCESSING", "PENDING"),  # recover_stale (kill -9)
    }


def mark(event_id, state, error="", touch_hb=True):
    """Переход состояния под flock; запрещённый переход — честный отказ."""
    d = _queue_dir()
    os.makedirs(d, exist_ok=True)
    with _mut_lock() as lk:
        if not lk.ok:
            return None, "queue lock busy"
        ev = _load(event_id)
        if ev is None:
            return None, "no such event"
        if (ev["state"], state) not in _transitions_allowed():
            return ev, f"bad transition {ev['state']}->{state}"
        ev["state"] = state
        ev["last_error"] = str(error)[:300]
        if state == "PROCESSING" and touch_hb:
            ev["hb_at"] = time.time()
            ev["hb_pid"] = os.getpid()
        if state == "RETRY":
            ev["attempts"] = int(ev.get("attempts", 0)) + 1
            delay = min(RETRY_BASE_SEC() * (2 ** ev["attempts"]), RETRY_CAP_SEC())
            ev["next_attempt_at"] = time.time() + delay
        if state in ("DONE", "DEAD_LETTER"):
            ev["finished_at"] = time.time()
        _save(ev)
        if state == "DEAD_LETTER":
            atomic_append_jsonl(os.path.join(d, "dead_letter.jsonl"), {
                "ts": time.time(),
                "event_id": ev["event_id"],
                "source": ev.get("source", ""),
                "attempts": ev.get("attempts", 0),
                "last_error": ev.get("last_error", ""),
                "payload": ev.get("payload", {}),
            })
        return ev, ""


def recover_stale(stale_sec=None):
    """PROCESSING без живого heartbeat (kill -9) → PENDING. Возврат списка id."""
    stale_sec = STALE_HB_SEC() if stale_sec is None else stale_sec
    d = _queue_dir()
    if not os.path.isdir(d):
        return []
    out = []
    now = time.time()
    for fn in os.listdir(d):
        if not fn.endswith(".json"):
            continue
        p = os.path.join(d, fn)
        try:
            with open(p, encoding="utf-8") as f:
                ev = json.load(f)
        except (ValueError, OSError):
            continue  # битый файл после крэша — не роняем очередь
        if ev.get("state") == "PROCESSING" and \
                now - float(ev.get("hb_at", 0.0)) > stale_sec:
            ev2, err = mark(ev["event_id"], "PENDING",
                            error="recover_stale: PROCESSING без живого hb")
            if err == "" or (ev2 and ev2["state"] == "PENDING"):
                out.append(ev["event_id"])
    return out


def due_events(now=None):
    """PENDING/RETRY с наступившим next_attempt_at — в порядке создания."""
    d = _queue_dir()
    if not os.path.isdir(d):
        return []
    now = time.time() if now is None else now
    out = []
    for fn in os.listdir(d):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                ev = json.load(f)
        except (ValueError, OSError):
            continue
        if ev.get("state") in ("PENDING", "RETRY") and \
                float(ev.get("next_attempt_at", 0.0)) <= now:
            out.append(ev)
    out.sort(key=lambda e: e.get("created_at", 0.0))
    return out


def poll_once(deliver_fn, token="default"):
    """Один проход poller'а: recover → обработка due-событий.

    deliver_fn(payload) -> None  = успех (DONE);
                            str  = честная ошибка (RETRY/DEAD_LETTER).
    Один poller на токен: flock занят другим процессом — это не ошибка,
    проход пропускается (возврат {"skipped": "lock_busy"}).
    """
    os.makedirs(_queue_dir(), exist_ok=True)
    wl = _DirLock(_watch_lock_path(token))
    if not wl.acquire():
        return {"skipped": "lock_busy"}
    try:
        stats = {"recovered": recover_stale(), "done": 0, "retry": 0,
                 "dead_letter": 0, "errors": []}
        for ev in due_events():
            eid = ev["event_id"]
            ev2, err = mark(eid, "PROCESSING")
            if err:
                continue  # забрал другой процесс — не дублируем
            try:
                failure = deliver_fn(ev2.get("payload", {}))
            except Exception as e:  # noqa: BLE001 — сбой доставки = RETRY
                failure = f"deliver exception: {e}"
            if failure is None or failure == "":
                mark(eid, "DONE")
                stats["done"] += 1
            else:
                ev3, _ = mark(eid, "RETRY", error=str(failure))
                if ev3 and int(ev3.get("attempts", 0)) >= MAX_ATTEMPTS():
                    mark(eid, "DEAD_LETTER", error=str(failure))
                    stats["dead_letter"] += 1
                else:
                    stats["retry"] += 1
        return stats
    finally:
        wl.release()


def start_poller_thread(deliver_fn, token="default", interval=None):
    """Фоновый poller (daemon). Повторный старт в том же процессе — нет."""
    import threading
    interval = RETRY_BASE_SEC() if interval is None else interval

    def _loop():
        while True:
            try:
                poll_once(deliver_fn, token=token)
            except Exception as e:  # noqa: BLE001 — poller не умирает молча
                log.warning("[ingress_queue/poller] pass failed: %s", e)
            time.sleep(interval)

    t = threading.Thread(target=_loop, name="ingress-poller", daemon=True)
    t.start()
    return t


# ── UNKNOWN-гвард отправки (send_ledger.jsonl, окно 24 ч) ──────────────────

def _ledger_path():
    return os.path.join(_queue_dir(), "send_ledger.jsonl")


def _ledger_key(method, chat_id, payload_hash):
    return f"{method}|{chat_id}|{payload_hash}"


def payload_hash(payload):
    if not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def ledger_record(method, chat_id, phash, status):
    """SENT / FAILED / UNKNOWN — append + fsync + prune старше окна."""
    os.makedirs(_queue_dir(), exist_ok=True)
    atomic_append_jsonl(_ledger_path(), {
        "ts": time.time(),
        "method": method,
        "chat_id": str(chat_id),
        "payload_hash": phash,
        "status": status,
    })
    _ledger_prune()


def _ledger_read():
    p = _ledger_path()
    if not os.path.exists(p):
        return []
    out = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _ledger_prune():
    cutoff = time.time() - LEDGER_WINDOW_H() * 3600
    rows = [r for r in _ledger_read() if float(r.get("ts", 0)) >= cutoff]
    p = _ledger_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def send_guard_blocked(method, chat_id, payload, window_h=None):
    """True = та же отправка недавно кончилась UNKNOWN: дублировать нельзя.

    В окне LEDGER_WINDOW_H (24 ч) последний исход по ключу
    (method|chat_id|payload_hash) — UNKNOWN → True. Exempt-методы и
    отсутствие записей → False.
    """
    if method in LEDGER_EXEMPT_METHODS:
        return False
    phash_ = payload if isinstance(payload, str) and len(payload) == 16 \
        else payload_hash(payload)
    key = _ledger_key(method, str(chat_id), phash_)
    window = LEDGER_WINDOW_H() * 3600 if window_h is None else window_h * 3600
    last = None
    for r in _ledger_read():
        if _ledger_key(r.get("method", ""), r.get("chat_id", ""),
                       r.get("payload_hash", "")) == key:
            if time.time() - float(r.get("ts", 0)) <= window:
                last = r
            # записи старше окна не учитываются
    return bool(last and last.get("status") == "UNKNOWN")

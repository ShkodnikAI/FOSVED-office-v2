#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #820 INGRESS-1: долговечная очередь Telegram-ingress + UNKNOWN-гвард.

Контекст: Telegram → reverse_proxy → app.mlog (WebhookBody) — обработка в
памяти; смерть mlog/proxy/LLM посреди обработки теряет сообщение без следа.
Родственник #786 (ночной outbox) — подход общий, контур другой (файловая
очередь, без новых SQLite-таблиц).

Гварды:
- DoD kill -9: событие в PROCESSING без живого heartbeat → recover_stale()
  возвращает в PENDING → poller доставляет → DONE (сообщение не теряется);
- дедуп повторной доставки: детерминированный event_id (u<update_id> /
  h<sha256[:16]>), enqueue идемпотентен — второй файл не создаётся;
- state-машина: запрещённые переходы отклоняются честно; RETRY —
  экспоненциальный backoff (base*2^attempts, потолок); после лимита
  попыток — DEAD_LETTER + строка в dead_letter.jsonl (ручной разбор);
- один poller на токен: flock на .watch.lock — второй poller честно
  получает lock_busy, дубль доставки невозможен (класс Telegram 409);
- записи персистентны: fsync на каждую запись (atomic_write_json /
  atomic_append_jsonl); битый файл после крэша не роняет очередь;
- UNKNOWN-гвард отправки (/tg-api): таймаут → UNKNOWN (не FAILED); повтор
  той же отправки (method|chat|payload_hash) в окне 24 ч блокируется;
  success (SENT) снимает блок; sendChatAction/getFile вне гварда;
- интеграция reverse_proxy: /webhook/telegram — persist-first, сбой
  доставки → RETRY + 200 queued, poller доставляет; DONE-дубликат
  форвардится (контракт WH-3 mlog-дедупа сохранён); сбой enqueue —
  честный fallback в прямой форвард (ingress не блокируется).
"""
import json
import os
import time

import pytest

from proxy import ingress_queue as iq


@pytest.fixture()
def qdir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path))
    monkeypatch.setenv("INGRESS_RETRY_BASE_SEC", "1")
    return str(tmp_path / "ingress_queue")


def _upd(uid=1, text="привет"):
    return {"update_id": uid, "message": {"message_id": uid,
            "text": text, "chat": {"id": 42}, "from": {"id": 7}}}


# ── A. event_id / дедуп ─────────────────────────────────────────────────────

def test_a1_event_id_deterministic(qdir):
    """update_id → u<id>; без update_id — стабильный sha256-хеш payload."""
    assert iq.event_id_for_payload(_upd(777)) == "u777"
    p1 = {"message": {"text": "x"}}
    p2 = {"message": {"text": "x"}}
    assert iq.event_id_for_payload(p1) == iq.event_id_for_payload(p2)
    assert iq.event_id_for_payload({"a": 1}) != iq.event_id_for_payload({"a": 2})
    # порядок ключей не влияет (canonical sort_keys)
    assert iq.event_id_for_payload({"a": 1, "b": 2}) == \
        iq.event_id_for_payload({"b": 2, "a": 1})


def test_a2_enqueue_idempotent(qdir):
    """Дедуп повторной доставки Telegram: один event_id — один файл."""
    eid1, is_new1, ev1 = iq.enqueue(_upd(5))
    eid2, is_new2, ev2 = iq.enqueue(_upd(5))
    assert eid1 == eid2 and not is_new2 and is_new1
    assert ev1["state"] == ev2["state"] == "PENDING"
    files = [f for f in os.listdir(qdir) if f.endswith(".json")]
    assert files == [f"{eid1}.json"], files
    # идемпотентный enqueue не сбрасывает состояние
    iq.mark(eid1, "PROCESSING")
    _, _, ev3 = iq.enqueue(_upd(5))
    assert ev3["state"] == "PROCESSING"


def test_a3_state_machine_bad_transitions(qdir):
    """Запрещённые переходы отклоняются честно (не молча)."""
    eid, _, _ = iq.enqueue(_upd(6))
    ev, err = iq.mark(eid, "DONE")  # PENDING → DONE запрещён
    assert err and ev["state"] == "PENDING"
    ev, err = iq.mark(eid, "PROCESSING")
    assert err == "" and ev["state"] == "PROCESSING"
    ev, err = iq.mark(eid, "DONE")
    assert err == "" and ev["state"] == "DONE"


# ── B. DoD: kill -9 посреди PROCESSING ──────────────────────────────────────

def test_b1_kill9_mid_processing_not_lost(qdir):
    """kill -9 после PENDING→PROCESSING: событие персистентно на диске;
    recover_stale → PENDING → poller доставляет → DONE. Сообщение
    не теряется — главный DoD наряда."""
    eid, _, _ = iq.enqueue(_upd(9))
    # «процесс умер»: PROCESSING записан, DONE — нет, heartbeat устарел
    iq.mark(eid, "PROCESSING")
    path = os.path.join(qdir, f"{eid}.json")
    with open(path, encoding="utf-8") as f:
        ev = json.load(f)
    assert ev["state"] == "PROCESSING" and ev.get("hb_at")
    ev["hb_at"] = time.time() - 10_000  # hb давно мёртв (как после kill -9)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ev, f)
    recovered = iq.recover_stale()
    assert recovered == [eid]
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["state"] == "PENDING"
    # poller доставляет восстановленное
    stats = iq.poll_once(lambda payload: None)
    assert stats["done"] == 1 and stats["recovered"] == []
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["state"] == "DONE"


def test_b2_fresh_hb_not_stolen(qdir):
    """Живой PROCESSING (свежий heartbeat) recover_stale не трогает."""
    eid, _, _ = iq.enqueue(_upd(10))
    iq.mark(eid, "PROCESSING")  # hb_at = сейчас
    assert iq.recover_stale() == []
    with open(os.path.join(qdir, f"{eid}.json"), encoding="utf-8") as f:
        assert json.load(f)["state"] == "PROCESSING"


# ── C. RETRY backoff + DEAD_LETTER ──────────────────────────────────────────

def test_c1_retry_backoff_exponential(qdir):
    """Сбой доставки → RETRY с экспоненциальным backoff (base*2^attempts)."""
    eid, _, _ = iq.enqueue(_upd(11))
    iq.mark(eid, "PROCESSING")
    t0 = time.time()
    ev1, _ = iq.mark(eid, "RETRY", error="mlog http 502")
    assert ev1["attempts"] == 1
    d1 = ev1["next_attempt_at"] - t0
    assert 1.0 < d1 <= 4.5, d1  # base=1 → 1*2^1 = 2 c ±шум
    iq.mark(eid, "PROCESSING")
    ev2, _ = iq.mark(eid, "RETRY", error="mlog http 502")
    d2 = ev2["next_attempt_at"] - t0
    assert ev2["attempts"] == 2 and d2 > d1, (d1, d2)  # 1*2^2 = 4 c
    # due_events ждёт next_attempt_at: свежий RETRY не берём
    assert all(e["event_id"] != eid for e in iq.due_events(now=t0))


def test_c2_dead_letter_after_max_attempts(qdir):
    """После INGRESS_MAX_ATTEMPTS — DEAD_LETTER + строка в dead_letter.jsonl."""
    monkey_max = 3
    os.environ["INGRESS_MAX_ATTEMPTS"] = str(monkey_max)
    try:
        eid, _, _ = iq.enqueue(_upd(12))
        for i in range(monkey_max - 1):
            iq.mark(eid, "PROCESSING")
            ev, _ = iq.mark(eid, "RETRY", error=f"fail {i}")
            assert ev["state"] == "RETRY"
        iq.mark(eid, "PROCESSING")
        ev, _ = iq.mark(eid, "RETRY", error="fail final")
        assert ev["attempts"] == monkey_max
        ev, err = iq.mark(eid, "DEAD_LETTER", error="fail final")
        assert err == "" and ev["state"] == "DEAD_LETTER"
        dl = os.path.join(qdir, "dead_letter.jsonl")
        assert os.path.exists(dl)
        with open(dl, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
        assert len(rows) == 1
        assert rows[0]["event_id"] == eid
        assert rows[0]["payload"] == _upd(12)      # payload сохранён для разбора
        assert rows[0]["last_error"] == "fail final"
        # мёртвое событие poller больше не берёт
        assert all(e["event_id"] != eid for e in iq.due_events())
    finally:
        os.environ.pop("INGRESS_MAX_ATTEMPTS", None)


def test_c3_poller_fail_then_success(qdir):
    """poll_once: сбой deliver → RETRY, успех после → DONE (попытки копятся)."""
    eid, _, _ = iq.enqueue(_upd(13))
    calls = {"n": 0}

    def flaky(payload):
        calls["n"] += 1
        return None if calls["n"] >= 2 else "boom"

    stats1 = iq.poll_once(flaky)
    assert stats1["retry"] == 1 and stats1["done"] == 0
    # заставим retry стать due немедленно
    p = os.path.join(qdir, f"{eid}.json")
    with open(p, encoding="utf-8") as f:
        ev = json.load(f)
    ev["next_attempt_at"] = 0.0
    with open(p, "w", encoding="utf-8") as f:
        json.dump(ev, f)
    stats2 = iq.poll_once(flaky)
    assert stats2["done"] == 1
    with open(p, encoding="utf-8") as f:
        assert json.load(f)["state"] == "DONE"


# ── D. Один poller на токен (.watch.lock) ───────────────────────────────────

def test_d1_single_poller_per_token(qdir):
    """Второй poller при занятом flock честно пропускается (lock_busy)."""
    eid, _, _ = iq.enqueue(_upd(14))
    lock_path = os.path.join(qdir, ".watch.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)  # «другой» poller держит замок
        stats = iq.poll_once(lambda payload: None)
        assert stats == {"skipped": "lock_busy"}
        with open(os.path.join(qdir, f"{eid}.json"), encoding="utf-8") as f:
            assert json.load(f)["state"] == "PENDING"  # не тронут
    finally:
        os.close(fd)
    # замок свободен → poller работает
    stats = iq.poll_once(lambda payload: None)
    assert stats["done"] == 1


def test_d2_watch_lock_per_token(qdir):
    """Разные токены — разные .watch.lock (суффикс = sha256(token)[:12])."""
    p1 = iq._watch_lock_path("tokenA")
    p2 = iq._watch_lock_path("tokenB")
    assert p1 != p2 and ".watch." in os.path.basename(p1)
    assert iq._watch_lock_path("") == os.path.join(qdir, ".watch.lock")


# ── E. Персистентность ──────────────────────────────────────────────────────

def test_e1_broken_file_not_fatal(qdir):
    """Битый json-файл после крэша не роняет очередь (recover/due молча
    пропускают только его, остальные события живут)."""
    eid, _, _ = iq.enqueue(_upd(15))
    with open(os.path.join(qdir, "broken.json"), "w", encoding="utf-8") as f:
        f.write("{not json")
    assert iq.due_events() and iq.recover_stale() == []
    assert iq.due_events()[0]["event_id"] == eid


def test_e2_fsync_writes(qdir):
    """Каждая запись — fsync: у event-файла нет .tmp-остатка после переходов."""
    eid, _, _ = iq.enqueue(_upd(16))
    iq.mark(eid, "PROCESSING")
    iq.mark(eid, "DONE")
    leftovers = [f for f in os.listdir(qdir) if f.endswith(".tmp")]
    assert leftovers == [], leftovers
    assert os.path.exists(os.path.join(qdir, f"{eid}.json"))


# ── F. UNKNOWN-гвард отправки (send_ledger) ─────────────────────────────────

def test_f1_unknown_blocks_resend(qdir):
    """Таймаут → UNKNOWN; повтор той же отправки в окне 24 ч блокируется."""
    payload = {"chat_id": 42, "text": "ответ департамента"}
    phash = iq.payload_hash(payload)
    iq.ledger_record("sendMessage", "42", phash, "UNKNOWN")
    assert iq.send_guard_blocked("sendMessage", "42", payload)
    # тот же payload другим chat — не блокируется
    assert not iq.send_guard_blocked("sendMessage", "43", payload)
    # другой текст тому же chat — не блокируется
    assert not iq.send_guard_blocked("sendMessage", "42", {"chat_id": 42, "text": "другое"})
    # другие методы — независимые ключи
    assert not iq.send_guard_blocked("answerCallbackQuery", "42", payload)


def test_f2_sent_resets_guard(qdir):
    """SENT после UNKNOWN — последний исход успешный, повтор разрешён."""
    payload = {"chat_id": 1, "text": "x"}
    phash = iq.payload_hash(payload)
    iq.ledger_record("sendMessage", "1", phash, "UNKNOWN")
    assert iq.send_guard_blocked("sendMessage", "1", payload)
    iq.ledger_record("sendMessage", "1", phash, "SENT")
    assert not iq.send_guard_blocked("sendMessage", "1", payload)


def test_f3_failed_is_not_unknown(qdir):
    """Явный отказ Telegram (FAILED) — исход известен, повтор разрешён
    (гвард против именно UNKNOWN, не FAILED)."""
    payload = {"chat_id": 2, "text": "y"}
    iq.ledger_record("sendMessage", "2", iq.payload_hash(payload), "FAILED")
    assert not iq.send_guard_blocked("sendMessage", "2", payload)


def test_f4_exempt_methods(qdir):
    """sendChatAction/getFile — вне гварда (нет видимого содержимого)."""
    for m in ("sendChatAction", "getFile"):
        iq.ledger_record(m, "9", "a" * 16, "UNKNOWN")
        assert not iq.send_guard_blocked(m, "9", {"chat_id": 9})


def test_f5_window_expiry(qdir):
    """Запись старше 24 ч не блокирует (окно LEDGER_WINDOW_H)."""
    payload = {"chat_id": 3, "text": "z"}
    phash = iq.payload_hash(payload)
    iq.ledger_record("sendMessage", "3", phash, "UNKNOWN")
    # протезируем ts записи в прошлое за окно
    p = os.path.join(qdir, "send_ledger.jsonl")
    rows = [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    rows[0]["ts"] = time.time() - 25 * 3600
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    assert not iq.send_guard_blocked("sendMessage", "3", payload)


def test_f6_ledger_prune(qdir):
    """Prune: записи старше окна удаляются при следующей записи."""
    os.makedirs(qdir, exist_ok=True)
    p = os.path.join(qdir, "send_ledger.jsonl")
    with open(p, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time() - 48 * 3600, "method": "sendMessage",
                            "chat_id": "1", "payload_hash": "b" * 16,
                            "status": "SENT"}) + "\n")
    iq.ledger_record("sendMessage", "1", "c" * 16, "SENT")
    rows = [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    assert len(rows) == 1 and rows[0]["payload_hash"] == "c" * 16


# ── G. Интеграция reverse_proxy (/webhook/telegram) ─────────────────────────

@pytest.fixture()
def rp(monkeypatch, qdir):
    """reverse_proxy с подменой upstream-форварда.

    Возврат (rp_mod, calls, post) — post(body) добавляет заголовок
    SEC-3: в полном прогоне тест-модули ставят TELEGRAM_WEBHOOK_SECRET
    при импорте (test_error_hygiene и др.), и без заголовка апдейт
    честно отлупается 404 до очереди."""
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import reverse_proxy as rp_mod
    calls = {"bodies": [], "fail": False}

    class FakeResp:
        status_code = 200
        content = b"200 ok"
        raw = type("R", (), {"headers": {"Content-Type": "text/plain"}})()
        headers = {"Content-Type": "text/plain"}

    def fake_request(method=None, url=None, data=None, **kw):
        assert method == "POST" and url.endswith("/webhook/telegram")
        if calls["fail"]:
            raise __import__("requests").exceptions.ConnectionError("mlog down")
        calls["bodies"].append(data)
        return FakeResp()

    monkeypatch.setattr(rp_mod.requests, "request", fake_request)
    client = rp_mod.app.test_client()

    def post(body):
        headers = {"Content-Type": "application/json"}
        if rp_mod.WEBHOOK_SECRET:
            headers["X-Telegram-Bot-Api-Secret-Token"] = rp_mod.WEBHOOK_SECRET
        return client.post("/webhook/telegram", data=body, headers=headers)

    return rp_mod, calls, post


def test_g1_webhook_persist_first_then_done(rp, qdir):
    """Успешный апдейт: сначала файл в очереди (fsync), потом форвард; DONE."""
    rp_mod, calls, post = rp
    body = json.dumps(_upd(21)).encode()
    resp = post(body)
    assert resp.status_code == 200
    eid = iq.event_id_for_payload(_upd(21))
    with open(os.path.join(qdir, f"{eid}.json"), encoding="utf-8") as f:
        ev = json.load(f)
    assert ev["state"] == "DONE" and ev["attempts"] == 0
    assert calls["bodies"] == [body]  # в mlog ушло ровно тело апдейта


def test_g2_webhook_mlog_down_retry_then_poller(rp, qdir):
    """mlog недоступен: 200 queued, событие RETRY; poller доставляет → DONE.
    Сообщение не теряется — контур выживает падение mlog."""
    rp_mod, calls, post = rp
    body = json.dumps(_upd(22)).encode()
    calls["fail"] = True
    resp = post(body)
    assert resp.status_code == 200
    eid = iq.event_id_for_payload(_upd(22))
    with open(os.path.join(qdir, f"{eid}.json"), encoding="utf-8") as f:
        ev = json.load(f)
    assert ev["state"] == "RETRY" and ev["attempts"] == 1
    assert ev["payload"] == _upd(22)  # payload персистентен
    # backoff ещё не истёк — ускоряем: событие становится due немедленно
    ev["next_attempt_at"] = 0.0
    with open(os.path.join(qdir, f"{eid}.json"), "w", encoding="utf-8") as f:
        json.dump(ev, f)
    calls["fail"] = False
    stats = iq.poll_once(rp_mod._poller_deliver)
    assert stats["done"] == 1
    with open(os.path.join(qdir, f"{eid}.json"), encoding="utf-8") as f:
        assert json.load(f)["state"] == "DONE"
    # poller доставил тот же payload
    delivered = json.loads(calls["bodies"][-1].decode())
    assert delivered == _upd(22)


def test_g3_webhook_duplicate_done_forwards(rp, qdir):
    """Дубликат DONE-события форвардится (контракт WH-3: медленный ретрай
    проходит, финальное слово за 90-сек webhook_dedup mlog)."""
    rp_mod, calls, post = rp
    body = json.dumps(_upd(23)).encode()
    post(body)
    n1 = len(calls["bodies"])
    resp = post(body)
    assert resp.status_code == 200
    assert len(calls["bodies"]) == n1 + 1  # форванился снова
    with open(os.path.join(qdir, "u23.json"), encoding="utf-8") as f:
        assert json.load(f)["state"] == "DONE"


def test_g4_webhook_enqueue_failure_fallback(rp, qdir, monkeypatch):
    """Сбой самой очереди (диск) — честный fallback в прямой форвард:
    ingress не блокируется, сбой в лог."""
    rp_mod, calls, post = rp
    body = json.dumps(_upd(24)).encode()
    monkeypatch.setattr(rp_mod._iq, "enqueue",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    resp = post(body)
    assert resp.status_code == 200
    assert calls["bodies"] == [body]  # форвард состоялся без очереди
    assert not os.path.exists(os.path.join(qdir, "u24.json"))


def test_g5_webhook_processing_elsewhere_not_duplicated(rp, qdir):
    """Событие в PROCESSING у другого владельца — дубль не доставляется
    (гонка poller/потока: одно событие — одна доставка)."""
    rp_mod, calls, post = rp
    eid, _, _ = iq.enqueue(_upd(25))
    iq.mark(eid, "PROCESSING")  # «кто-то уже взял»
    resp = post(json.dumps(_upd(25)).encode())
    assert resp.status_code == 200
    assert calls["bodies"] == []  # форварда не было — дубликат не уходит

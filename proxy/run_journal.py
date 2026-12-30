#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""proxy/run_journal.py — #828 RUNJOURNAL-1: единый журнал прогона ночного цикла.

Эталон — perplexityai/hydra (Journal/trajectory: events.jsonl + usage.json +
result.json + артефакты с SHA-256): постмортем прогона — чтение трёх файлов,
без раскопок логов. В офисе ночной цикл Admin (NightTickSlot/NightSlot в mlog,
фазы — HTTP-вызовы фасада) разбросан по логам и ~140 таблицам; журнал
агрегирует его на единой точке наблюдения — Flask-фасаде: ночные фазы и
исходящие вызовы проходят через python-слой, mlog не тронут (граница наряда
«сам ночной цикл не трогаем» — наблюдение, не вмешательство).

Каталог прогона: <DATABASE_PATH>/runs/<YYYY-MM-DD>/ (дата ночи по Минску,
UTC+3 — как ночные ленты scheduler.mlog). Файлы:
  events.jsonl  — строка = JSON-событие {schema_version, ts, run_id, event,
                  agent, path, status, attempt, detail}: вызовы фаз
                  (phase/task_created/task_status), отправка исходящих
                  (message_sent), ошибки (не-2xx / status=failed) и ретраи
                  (повторный вызов той же фазы в прогоне — attempt N);
  usage.json   — токены и вызовы по департаментам за окно прогона
                  (token_usage FO-004); строки с 0/0 токенов при живом ответе —
                  «provider не отдал usage»: считаются отдельной пометкой
                  calls_without_usage, токенам не приписываются
                  («Counts are not invoices»);
  result.json  — исход по каждой задаче прогона (ok/failed/running + причина,
                  попытки, last_ts) и overall (ok/partial/failed/incomplete);
  manifest.json— SHA-256 файловых артефактов прогона (события, usage,
                  result, dead-letter ночи, LLM-трейсы дня, последний бэкап).

Прогоны в один день делят каталог (дата = ключ каталога по наряду): события
различаются run_id. run_id чеканится при первом событии прогона; новый прогон,
если от последнего события прошло больше RUNJOURNAL_GAP_SECS (default 3 ч:
тик 05:00 и доставка ночного отчёта 07:15 — один прогон; догон через часы
после рестарта — честно новый прогон, спираль рестартов #728 видна в run_id).
Прогон, начатый до полуночи, продолжает писать в свой каталог (run не рвётся
сменой даты); новый прогон после полуночи — новый каталог.

Границы наряда: файловые артефакты, НЕ новая БД и не дубль таблиц (~140
таблиц офиса не трогаем); формат версионирован (schema_version); трассы
агентов не заменяет — агрегирует, ссылки на первичные данные по месту;
сам ночной цикл не тронут (логику #786/#778/#779 чинят их наряды).

Отказ журнала — fail-open (#581 shadow-модель): сбой записи не роняет
запрос/фазу, понижается в log.warning. Модуль автономен: не импортирует
proxy.core (flask — лениво, только внутри install(); doctor и тесты
импортят модуль без поднятия приложения), БД читает read-only.
"""
from __future__ import annotations

import contextlib
import fcntl
import glob
import hashlib
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("run_journal")

SCHEMA_VERSION = 1

# ── Пути, дата ночи, окно прогона ───────────────────────────────────────────


def _data_dir() -> str:
    return os.environ.get("DATABASE_PATH", "./data")


def _runs_root() -> str:
    return os.path.join(_data_dir(), "runs")


def _db_file() -> str:
    return os.path.join(_data_dir(), "fosved.db")


def _minsk_now() -> datetime:
    """Дата/время ночи по Минску (UTC+3) — как ночные ленты scheduler.mlog."""
    return datetime.now(timezone.utc) + timedelta(hours=3)


def _minsk_day(offset_days: int = 0) -> str:
    return (_minsk_now() + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def _gap_secs() -> int:
    """Окно «живого» прогона: события ближе зазора — тот же run_id."""
    try:
        return int(os.environ.get("RUNJOURNAL_GAP_SECS", str(3 * 3600)))
    except ValueError:
        return 3 * 3600


def _catalog_dir(date: str) -> str:
    return os.path.join(_runs_root(), date)


def _events_path(date: str) -> str:
    return os.path.join(_catalog_dir(date), "events.jsonl")


def _state_path(date: str) -> str:
    return os.path.join(_catalog_dir(date), "state.json")


def _usage_path(date: str) -> str:
    return os.path.join(_catalog_dir(date), "usage.json")


def _result_path(date: str) -> str:
    return os.path.join(_catalog_dir(date), "result.json")


def _manifest_path(date: str) -> str:
    return os.path.join(_catalog_dir(date), "manifest.json")


# ── Файловая дисциплина: lock + атомарные записи (идиомы #820) ──────────────


@contextlib.contextmanager
def _journal_lock():
    """flock на runs/.lock: взаимное исключение потоков фасада и процессов."""
    os.makedirs(_runs_root(), exist_ok=True)
    lock_file = os.path.join(_runs_root(), ".lock")
    with open(lock_file, "a", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:  # каталог мог исчезнуть между вызовами
        log.warning("run_journal: fsync_dir(%s) не удался: %s", path, e)


def _atomic_json(path: str, obj: dict) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(d)


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}  # норма: первое событие каталога — файла ещё нет
    except (OSError, ValueError) as e:
        log.warning("run_journal: читаем %s — сбой (%s), считаем пустым", path, e)
        return {}


# ── Состояние прогонов каталога ─────────────────────────────────────────────


def _new_state() -> dict:
    return {"schema_version": SCHEMA_VERSION,
            "active_run_id": None, "last_event_ts": 0.0, "runs": []}


def _resolve_catalog(now_ts: float) -> tuple[str, dict]:
    """Каталог живого прогона: сегодня, иначе вчера (run не рвётся сменой даты).

    Возвращает (дата-каталог, state). Новый прогон НЕ чеканится здесь.
    """
    today = _minsk_day()
    st = _read_json(_state_path(today))
    if st.get("active_run_id") and now_ts - st.get("last_event_ts", 0.0) <= _gap_secs():
        return today, st
    yesterday = _minsk_day(-1)
    st_y = _read_json(_state_path(yesterday))
    if st_y.get("active_run_id") and now_ts - st_y.get("last_event_ts", 0.0) <= _gap_secs():
        return yesterday, st_y
    return today, st if st else _new_state()


def _mint_run(state: dict, now_ts: float, now_iso: str) -> str:
    run_id = "run" + str(len(state.get("runs", [])) + 1)
    state.setdefault("runs", []).append(
        {"run_id": run_id, "started_at": now_iso, "last_event_ts": now_ts})
    state["active_run_id"] = run_id
    return run_id


# ── events.jsonl: события прогона ───────────────────────────────────────────


def _append_event(events_path: str, ev: dict) -> None:
    d = os.path.dirname(events_path)
    os.makedirs(d, exist_ok=True)
    with open(events_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())  # kill -9 посреди ночи: событие уже на диске


def _read_events(date: str) -> list[dict]:
    """Все события каталога (public: читают тесты, doctor, постмортем)."""
    out = []
    try:
        with open(_events_path(date), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    log.warning("run_journal: events.jsonl битая строка пропущена")
    except OSError:
        pass  # каталог ещё не создан — честное «нет событий»
    return out


def _attempt_no(events: list[dict], run_id: str, agent: str) -> int:
    """Номер попытки: повторный вызов той же фазы в прогоне — attempt N."""
    n = 0
    for ev in events:
        if ev.get("run_id") == run_id and ev.get("agent") == agent \
                and ev.get("event") in ("phase", "task_created"):
            n += 1
    return n


# ── usage.json: токены и вызовы по департаментам за окно прогона ────────────


def _iso_naive(s: str) -> str:
    """token_usage.created_at — naive-UTC ISO (providers.py); границы окна
    нормализуем к тому же виду — лексикографическое сравнение честно."""
    return str(s or "").replace("+00:00", "")


def _usage_window(db_file: str, from_iso: str, to_iso: str) -> tuple[dict, int]:
    """token_usage (FO-004) за окно. 0/0-токены при живом ответе — provider
    не отдал usage: считаем calls_without_usage, токенам не приписываем."""
    agents: dict[str, dict] = {}
    no_usage_total = 0
    if not os.path.exists(db_file):
        return agents, no_usage_total
    try:
        con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(
                "SELECT COALESCE(dept,'?'), COUNT(*), "
                "COALESCE(SUM(CAST(input_tokens AS REAL)),0), "
                "COALESCE(SUM(CAST(output_tokens AS REAL)),0), "
                "COALESCE(SUM(CAST(cost_usd AS REAL)),0), "
                "COALESCE(SUM(CASE WHEN CAST(input_tokens AS REAL)=0 AND "
                "CAST(output_tokens AS REAL)=0 THEN 1 ELSE 0 END),0) "
                "FROM token_usage WHERE created_at >= ? AND created_at <= ? "
                "GROUP BY COALESCE(dept,'?')", (from_iso, to_iso)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.warning("run_journal: token_usage за окно не прочитан: %s", e)
        return agents, no_usage_total
    for dept, calls, t_in, t_out, cost, no_usage in rows:
        agents[dept] = {"calls": int(calls), "input_tokens": int(t_in),
                        "output_tokens": int(t_out),
                        "cost_usd": round(float(cost), 6),
                        "calls_without_usage": int(no_usage)}
        no_usage_total += int(no_usage)
    return agents, no_usage_total


def _write_usage(date: str, state: dict, now_iso: str) -> None:
    runs = []
    totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0,
              "cost_usd": 0.0, "calls_without_usage": 0}
    db_file = _db_file()
    for r in state.get("runs", []):
        agents, no_usage = _usage_window(
            db_file, _iso_naive(r.get("started_at", "")),
            _iso_naive(r.get("last_event_iso", now_iso)))
        runs.append({"run_id": r["run_id"],
                     "window": {"from": r.get("started_at"),
                                "to": r.get("last_event_iso")},
                     "agents": agents,
                     "calls_without_usage": no_usage,
                     "note": ("counts are not invoices: строки с 0/0 токенов — "
                              "provider не отдал usage, считаются отдельно, "
                              "токенам не приписываются")})
        for a in agents.values():
            totals["calls"] += a["calls"]
            totals["input_tokens"] += a["input_tokens"]
            totals["output_tokens"] += a["output_tokens"]
            totals["cost_usd"] += a["cost_usd"]
        totals["calls_without_usage"] += no_usage
    _atomic_json(_usage_path(date),
                 {"schema_version": SCHEMA_VERSION, "updated_at": now_iso,
                  "runs": runs, "totals": totals})


# ── result.json: исход по каждой задаче прогона ─────────────────────────────


def _job_state(ev: dict) -> str:
    d = ev.get("detail") or {}
    return str(d.get("state") or "").lower()


def _derive_tasks(events: list[dict], run_id: str) -> list[dict]:
    tasks: dict[str, dict] = {}
    for ev in events:
        if ev.get("run_id") != run_id:
            continue
        agent = ev.get("agent") or "?"
        evn = ev.get("event")
        if evn == "collect_run_start":
            # #860 A.3: чекан прогона collect-конвейера — служебное событие,
            # задачей result.json не является (resume-якорь, не фаза).
            continue
        # #860 A.3: collect-события группируются по path «профиль/источник»
        # (каждый источник — отдельная задача result.json); ночные фазы
        # группируются по agent как раньше — их поведение не меняется.
        key = (str(ev.get("path") or agent) if evn == "collect" else agent)
        t = tasks.setdefault(key, {"task": key, "status": None,
                                     "attempts": 0, "reason": "",
                                     "last_ts": None})
        t["last_ts"] = ev.get("ts")
        if evn == "collect":
            # #860 A.3: исходы сбора — ok/empty/partial доведены (пустой
            # источник — честный ответ, не сбой; partial — собрано с
            # известными потерями, пометка в warnings строки журнала);
            # blocked/error — задача не выполнена.
            st = str(ev.get("status") or "")
            if st in ("ok", "empty", "partial"):
                t["status"], t["reason"] = "ok", ""
            else:
                t["status"] = "failed"
                t["reason"] = str((ev.get("detail") or {}).get("reason")
                                  or f"сбор {st or 'unknown'}")[:200]
            continue
        if evn in ("phase", "task_created"):
            t["attempts"] += 1
            code = ev.get("status")
            if isinstance(code, int):
                if 200 <= code < 300:
                    t["status"], t["reason"] = "ok", ""
                else:
                    t["status"], t["reason"] = "failed", f"HTTP {code}"
        elif evn == "task_status":
            code = ev.get("status")
            state = _job_state(ev)
            if state in ("done", "ok"):
                t["status"], t["reason"] = "ok", ""
            elif state == "failed":
                t["status"] = "failed"
                t["reason"] = str((ev.get("detail") or {}).get("error")
                                  or "задание failed")[:200]
            elif state == "timeout":
                t["status"], t["reason"] = "failed", "таймаут поллинга"
            elif state in ("running", "accepted"):
                t["status"] = "running"
            elif state == "unknown":
                t["status"], t["reason"] = "unknown", "job не найден (TTL реестра)"
            elif isinstance(code, int) and not (200 <= code < 300):
                t["status"], t["reason"] = "failed", f"HTTP {code} при опросе статуса"
    return list(tasks.values())


def _overall(tasks: list[dict]) -> str:
    """ok — всё доведено; failed — всё упало; incomplete — оборван без
    падений (есть running/unknown/None и ни одного failed); partial —
    смешанный с падениями исход."""
    statuses = [t["status"] for t in tasks]
    if not statuses:
        return "empty"
    if all(s == "ok" for s in statuses):
        return "ok"
    if all(s == "failed" for s in statuses):
        return "failed"
    undone = [s for s in statuses if s != "ok" and s != "failed"]
    if undone and not any(s == "failed" for s in statuses):
        return "incomplete"  # прогон оборван посреди ночи — падений нет
    return "partial"


def _write_result(date: str, state: dict, now_iso: str) -> None:
    events = _read_events(date)
    runs = []
    for r in state.get("runs", []):
        tasks = _derive_tasks(events, r["run_id"])
        runs.append({"run_id": r["run_id"],
                     "window": {"from": r.get("started_at"),
                                "to": r.get("last_event_iso")},
                     "tasks": tasks,
                     "overall": _overall(tasks)})
    _atomic_json(_result_path(date),
                 {"schema_version": SCHEMA_VERSION, "updated_at": now_iso,
                  "runs": runs})


# ── manifest.json: SHA-256 файловых артефактов прогона ──────────────────────


def _sha256(path: str) -> dict:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return {"sha256": h.hexdigest(), "bytes": os.path.getsize(path)}


def _day_artifacts(date: str) -> dict:
    """Артефакты ночи вне каталога: dead-letter, LLM-трейсы дня, бэкап."""
    base = _data_dir()
    out: dict[str, dict] = {}
    dl = os.path.join(base, "ingress_queue", "dead_letter.jsonl")
    if os.path.exists(dl):
        out["dead_letter.jsonl"] = _sha256(dl)
    for tf in sorted(glob.glob(os.path.join(base, "traces",
                                            f"llm_{date}*.jsonl"))):
        out[os.path.basename(tf)] = _sha256(tf)
    # Последний бэкап: <FORGE_REPOS_DIR>/forge/backups/*.bundle, fallback —
    # data/forge_exports (proxy/forge_backup.py); свежий по mtime.
    for d in (os.path.join(os.environ.get("FORGE_REPOS_DIR", "/var/forge/repos"),
                           "forge", "backups"),
              os.path.join(base, "forge_exports")):
        try:
            bundles = [os.path.join(d, n) for n in os.listdir(d)
                       if n.endswith(".bundle")]
        except OSError:
            continue
        if bundles:
            newest = max(bundles, key=os.path.getmtime)
            out[os.path.basename(newest)] = _sha256(newest)
            break
    return out


def _write_manifest(date: str, now_iso: str) -> None:
    arts: dict[str, dict] = {}
    for name, path in (("events.jsonl", _events_path(date)),
                       ("usage.json", _usage_path(date)),
                       ("result.json", _result_path(date))):
        if os.path.exists(path):
            try:
                arts[name] = _sha256(path)
            except OSError as e:
                log.warning("run_journal: manifest-артефакт %s не прочитан: %s",
                            name, e)
    for name, meta in _day_artifacts(date).items():
        arts[name] = meta
    _atomic_json(_manifest_path(date),
                 {"schema_version": SCHEMA_VERSION, "updated_at": now_iso,
                  "artifacts": arts})


# ── Точка входа журнала ─────────────────────────────────────────────────────


def journal_event(event: str, agent: str, path: str, status=None,
                  detail: dict | None = None, mint_run: bool = True):
    """Записать событие прогона. mint_run=False — только в живой прогон
    (отправки дневного трафика прогоны не создают). Возвращает run_id или None
    (нет живого прогона / сбой записи — fail-open, исключений наружу нет)."""
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with _journal_lock():
            date, state = _resolve_catalog(now_ts)
            run_id = state.get("active_run_id")
            if not (run_id and now_ts - state.get("last_event_ts", 0.0) <= _gap_secs()):
                if not mint_run:
                    return None  # дневная отправка без живого прогона
                run_id = _mint_run(state, now_ts, now_iso)
            events = _read_events(date)
            ev = {"schema_version": SCHEMA_VERSION, "ts": now_iso,
                  "run_id": run_id, "event": event, "agent": agent,
                  "path": path, "status": status,
                  "attempt": (_attempt_no(events, run_id, agent) + 1
                              if event in ("phase", "task_created") else None),
                  "detail": detail or {}}
            _append_event(_events_path(date), ev)
            # состояние и окно прогона — по факту события (не по записи)
            state["last_event_ts"] = now_ts
            state["schema_version"] = SCHEMA_VERSION
            for r in state.get("runs", []):
                if r["run_id"] == run_id:
                    r["last_event_iso"] = now_iso
                    r["last_event_ts"] = now_ts
                    break
            _atomic_json(_state_path(date), state)
            # снапшоты обновляются на каждом событии: kill -9 посреди ночи —
            # usage/result/manifest актуальны до последнего события
            _write_usage(date, state, now_iso)
            _write_result(date, state, now_iso)
            _write_manifest(date, now_iso)
            return run_id
    except OSError as e:
        log.warning("run_journal: событие %s/%s не записано: %s", event, agent, e)
        return None


# ── Интеграция с Flask-фасадом (наблюдение, mlog не тронут) ─────────────────

# Фазы ночного цикла, видимые фасадом (вызовы NightTickSlot/NightSlot):
# точные пути → (задача, тип события по умолчанию).
_PHASE_PATHS = {
    "/cron/backup": ("backup", "phase"),
    "/cron/shop-tick": ("shop", "phase"),
    "/scheduler/indicator-pre-reminders": ("indicators", "phase"),
    "/scheduler/golden-evals": ("evals", "task_created"),
    "/scheduler/golden-evals/status": ("evals", "task_status"),
    "/admin-ua/night-cycle": ("night", "task_created"),
    "/admin-ua/night-cycle/status": ("night", "task_status"),
    "/admin/keys/night-check": ("keys", "phase"),
}

# Исходящие с видимым содержимым (аналог hydra message.sent); гард отправки
# (#820 UNKNOWN-ledger), getMe/answerCallbackQuery — служебные, не журналируем.
_VISIBLE_SEND_METHODS = {
    "sendMessage", "sendPhoto", "sendDocument", "sendVoice", "sendVideo",
    "sendAnimation", "sendAudio", "sendMediaGroup", "sendRichMessageDraft",
    "editMessageText", "editMessageCaption",
}


def _response_json(response) -> dict | None:
    """Тело ответа whitelisted-пути (маленькие JSON фаз). Best-effort."""
    try:
        return json.loads(response.get_data(as_text=True))
    except (ValueError, RuntimeError) as e:
        log.warning("run_journal: тело ответа не разобрано: %s", e)
        return None


def _handle_request(request, response) -> None:
    path = request.path.rstrip("/") or "/"  # strict_slashes=False на фасаде
    code = response.status_code
    hit = _PHASE_PATHS.get(path)
    if hit is not None:
        agent, ev_hint = hit
        detail: dict = {"method": request.method}
        if ev_hint == "task_created":
            if request.args.get("async") == "1":
                body = _response_json(response) or {}
                if body.get("job_id"):
                    detail["job_id"] = str(body["job_id"])
                else:
                    ev_hint = "phase"  # синхронный вызов — обычная фаза
            else:
                ev_hint = "phase"
        elif ev_hint == "task_status":
            job = request.args.get("job", "")
            if job:
                detail["job"] = job
            body = _response_json(response) or {}
            state = body.get("status") or body.get("state")
            if state:
                detail["state"] = str(state)
            if body.get("error"):
                detail["error"] = str(body.get("error"))[:200]
        journal_event(ev_hint, agent, path, status=code, detail=detail)
        return
    if path.startswith("/tg-api/"):
        method = path.rsplit("/", 1)[-1]
        if method in _VISIBLE_SEND_METHODS:
            journal_event("message_sent", "telegram", path, status=code,
                          detail={"method": method}, mint_run=False)


def install(app):
    """Повесить after_request-наблюдатель на фасад. Идемпотентно, fail-open."""
    from flask import request  # лениво: doctor/тесты импортируют модуль без flask

    if getattr(app, "_run_journal_installed", False):
        return app
    app._run_journal_installed = True  # noqa: B010 — маркер идемпотентности

    @app.after_request
    def _run_journal_hook(response):
        try:
            _handle_request(request, response)
        except Exception as e:  # noqa: BLE001 — журнал не роняет фасад (#581)
            log.warning("run_journal: хук не сработал: %s", e)
        return response

    return app


# ── Читатели (постмортем одной командой, doctor #823) ───────────────────────


def latest_catalog() -> str | None:
    """Дата-каталог последнего прогона (новейший runs/<date>/ с events.jsonl)."""
    try:
        dates = [n for n in os.listdir(_runs_root())
                 if len(n) == 10 and n[4] == "-" and n[7] == "-"
                 and os.path.exists(_events_path(n))]
    except OSError:
        return None
    return max(dates) if dates else None


def read_events(date: str) -> list[dict]:
    return _read_events(date)


def read_events_for_run(run_id: str) -> list[dict]:
    """События одного прогона по run_id в окне каталогов (сегодня/вчера).

    #860 A.3: resume-проверки collect-конвейера («источник уже ok в этом
    прогоне — сеть повторно не дёргается») и постмортем без знания даты
    каталога. Прогон, начатый до полуночи, продолжает свой каталог —
    окно в два дня его покрывает (граница _resolve_catalog)."""
    out: list[dict] = []
    for d in dict.fromkeys((_minsk_day(0), _minsk_day(-1))):
        out.extend(ev for ev in _read_events(d)
                   if ev.get("run_id") == run_id)
    return out


def read_result(date: str) -> dict:
    return _read_json(_result_path(date))


def read_usage(date: str) -> dict:
    return _read_json(_usage_path(date))


def read_manifest(date: str) -> dict:
    return _read_json(_manifest_path(date))


def read_state(date: str) -> dict:
    return _read_json(_state_path(date))

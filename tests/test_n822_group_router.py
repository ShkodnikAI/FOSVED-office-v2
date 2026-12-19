#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #822 GROUP-ROUTER-1: zero-token роутер групповых чатов WAKE/AMBIENT/DROP.

Гварды:
- СТАТИКА A.1: ветка WebhookBody — GroupRouter ДО owner-check (не-владельческие
  группы не умирают на гейте молча), после ветки #817 mgs; личка и без-текстные
  апдейты — passthrough (граница наряда);
- СТАТИКА A.2: fail-closed allowlists (kv group_router_users/group_router_chats,
  пустые = всё DROP; владелец неявно в юзерах); DROP → audited-журнал БЕЗ текста
  (privacy: text_len, не содержимое) + python /group-router/unknown →
  data/unknown_senders.json (эталон моста);
- СТАТИКА A.3: WAKE-триггеры — департаментская команда "/" / @упоминание бота
  (kv tg_bot_username, кэш python getMe) / ответ на сообщение бота; свободный
  текст БЕЗ упоминания — всегда AMBIENT (ключевые слова детектора не будят);
  общая не-деп команда — честная подсказка без LLM (hint);
- СТАТИКА A.4: ambient-буфер — 30 записей / окно 24 ч, изоляция
  chat_id+thread_id; AMBIENT-подмешивание — только департаментам из kv
  group_router_ambient_depts (fail-closed default off, граница наряда);
- PYTHON A.5: /group-router/unknown — JSONL-append unknown_senders.json без
  текста сообщения, 400 на пустых аргументах; /group-router/botname — кэш
  getMe общий с #818;
- ИНТЕГРАЦИЯ A.6 (DoD, настоящий bin/mlog serve): настоящие GroupRouter /
  GroupBotUsername / GroupAmbientPush / GroupAmbientSnapshot / GroupWakeDispatch
  + стабы-зависимости; python-стаб Telegram-стороны на :4000: AMBIENT не зовёт
  департамент (0 вызовов HandleDeptQuery = 0 токенов), WAKE диспетчерит с
  ambient-подмешиванием, DROP пишет журнал без текста, буфер ≤30 и изолирован
  по топикам.

Харнесс — по идиоме test_n818_tg_topics.py (_extract по балансу скобок,
настоящие прод-паттерны + стабы, serve на vm-бэке).
"""
import json
import os
import pathlib
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
MLOG = ROOT / "bin" / "mlog"
APP_MLOG = ROOT / "app.mlog"

OWNER_ID = "777000777"

os.environ.setdefault("API_SECRET", "test-secret-123")
os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "tg-wh-secret")
os.environ.setdefault("OWNER_TELEGRAM_ID", OWNER_ID)
os.environ.setdefault("ZAI_API_KEY", "fake-key")
os.environ.setdefault("INTERNAL_API_TOKEN", "tok-n822-test-123456")
os.environ.setdefault("DATABASE_PATH", "/tmp/fosved-n822-test")

sys.path.insert(0, str(ROOT))

APP_SRC = APP_MLOG.read_text(encoding="utf-8")
LLMPROXY_SRC = (ROOT / "llm_proxy.py").read_text(encoding="utf-8")
DEADCALL_SRC = (ROOT / "scripts" / "deadcall_detector.py").read_text(encoding="utf-8")
GROUP_ROUTER_SRC = (ROOT / "proxy" / "group_router.py").read_text(encoding="utf-8")
UTILS_SRC = (ROOT / "dept" / "utils.mlog").read_text(encoding="utf-8")


def _extract(pattern_name, src, extra_assert=None, path="app.mlog"):
    """№588: тело паттерна режем по балансу фигурных скобок."""
    m = re.search(r"pattern %s\(" % pattern_name, src)
    assert m, f"pattern {pattern_name} не найден в {path}"
    depth = 0
    started = False
    for i in range(m.start(), len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
            started = True
        elif ch == "}":
            depth -= 1
            if started and depth == 0:
                text = src[m.start():i + 1]
                break
    else:
        raise AssertionError(f"pattern {pattern_name}: несбалансированные скобки в {path}")
    if extra_assert:
        assert extra_assert in text, f"{pattern_name}: нет {extra_assert!r}"
    return text


# ── СТАТИКА A.1: ветка WebhookBody ─────────────────────────────────────────

def test_a1_webhook_router_branch_before_owner_check():
    assert "GroupRouter(data, chat_id, user_id, gr_text)" in APP_SRC
    branch_pos = APP_SRC.index("let gr_route = GroupRouter")
    # ДО owner-check: не-владельческие группы не умирают на гейте молча
    assert branch_pos < APP_SRC.index("// Owner check")
    # после ветки #817 (mgs) — порядок слоёв вебхука сохранён
    assert branch_pos > APP_SRC.index("message_generation_stopped.chat.id")
    # личка и без-текстные апдейты — passthrough (границы наряда)
    router = _extract("GroupRouter", APP_SRC)
    assert 'chat_type != "group" and chat_type != "supergroup"' in router
    assert 'redact(text, "hash_only") == redact("", "hash_only") then { return "" }' in router


def test_a2_fail_closed_allowlists_and_drop_journal():
    router = _extract("GroupRouter", APP_SRC)
    assert 'kv_get("group_router_users")' in router
    assert 'kv_get("group_router_chats")' in router
    assert "chat_ok == false or user_ok == false" in router
    assert 'AuditLog("group_router_drop"' in router
    # privacy: в журнале длина, не содержимое
    assert "text_len: length(text)" in router
    assert '"text":' not in router.replace('"message.text"', "")
    assert "/group-router/unknown" in router
    assert "unknown_senders.json" in GROUP_ROUTER_SRC
    # владелец неявно в allowlist юзеров
    assert "redact(user_id, \"hash_only\") == redact(owner_id, \"hash_only\")" in router


def test_a3_wake_triggers_and_free_text_is_ambient():
    router = _extract("GroupRouter", APP_SRC)
    # департаментская команда будит; общая — честная подсказка без LLM
    assert "DetectDepartment(text)" in router
    assert 'AuditLog("group_router_hint"' in router
    # упоминание — по kv-кэшу username (python getMe), ответ боту — is_bot
    assert "GroupBotUsername()" in router
    assert 'message.reply_to_message.from.is_bot' in router
    # порядок возвратов: hint до ambient (позиции return, не первых вхождений —
    # слово «ambient» есть и в шапке-комментарии)
    hint_pos = router.index('return "hint"')
    ambient_pos = router.index('return "ambient"')
    assert hint_pos < ambient_pos
    # свободный текст без упоминания НЕ будит через детектор:
    # WAKE-ветка упоминания не содержит условия dept_guess != ""
    wake_seg = router[router.index("if mentioned or replies_bot"):]
    assert "GroupWakeDispatch(text, chat_id, thread_id, user_id, \"\")" in wake_seg
    assert 'AuditLog("group_router_ambient"' in router


def test_a4_ambient_buffer_caps_and_dept_allowlist():
    push = _extract("GroupAmbientPush", APP_SRC, "ambient_")
    assert "86400.0" in push, "окно 24 ч"
    assert "30.0" in push, "max 30 записей"
    assert '"ambient_" + chat_id + "_" + thread_id' in push, "изоляция chat+thread"
    wake = _extract("GroupWakeDispatch", APP_SRC)
    assert 'kv_get("group_router_ambient_depts")' in wake, (
        "AMBIENT-подмешивание — только явно разрешённым департаментам "
        "(fail-closed default off, граница наряда)")
    assert "Контекст обсуждения в группе" in wake


def test_a4b_python_module_registered():
    assert "import proxy.group_router" in LLMPROXY_SRC
    assert '"proxy/group_router.py"' in DEADCALL_SRC, (
        "deadcall-детектор знает новый модуль роутов (урок #818)")


# ── PYTHON A.5: /group-router/* ─────────────────────────────────────────────

class TestGroupRouterPython:
    def test_unknown_appends_journal_without_text(self, monkeypatch, tmp_path):
        import llm_proxy
        import proxy.group_router as gr
        monkeypatch.setattr(gr, "_journal_path", lambda: str(tmp_path / "unknown_senders.json"))
        c = llm_proxy.app.test_client()
        r = c.post("/group-router/unknown", json={
            "chat_id": "-100555", "user_id": "666", "username": "spammer",
            "first_name": "Спам", "text_len": 42, "ts": 1700000000.0})
        data = r.get_json()
        assert r.status_code == 200 and data["ok"] is True
        line = (tmp_path / "unknown_senders.json").read_text(encoding="utf-8").strip()
        entry = json.loads(line)
        assert entry["chat_id"] == "-100555" and entry["user_id"] == "666"
        assert entry["text_len"] == 42
        assert "text" not in entry, "privacy: содержимое сообщения в журнал не попадает"

    def test_unknown_rejects_empty_args(self):
        import llm_proxy
        c = llm_proxy.app.test_client()
        assert c.post("/group-router/unknown", json={}).status_code == 400
        assert c.post("/group-router/unknown", json={"chat_id": "1"}).status_code == 400

    def test_botname_uses_shared_getme_cache(self, monkeypatch):
        import llm_proxy
        import proxy.group_router as gr
        monkeypatch.setattr("proxy.topics._tg_bot_username", lambda: "fosved_bot")
        c = llm_proxy.app.test_client()
        data = c.get("/group-router/botname").get_json()
        assert data == {"username": "fosved_bot"}

    def test_botname_empty_when_unavailable(self, monkeypatch):
        import llm_proxy
        monkeypatch.setattr("proxy.topics._tg_bot_username", lambda: None)
        c = llm_proxy.app.test_client()
        assert c.get("/group-router/botname").get_json() == {"username": ""}


# ── ИНТЕГРАЦИЯ A.6: настоящий bin/mlog serve (DoD наряда) ───────────────────

class _StubTG:
    """Python-стаб Telegram-стороны на 127.0.0.1:4000: /group-router/unknown
    (журнал DROP), /group-router/botname, /tg-api/sendMessage — payload пишется
    в records."""

    def __init__(self):
        self.unknown_calls = []
        self.send_calls = []
        stub = self

        class _Handler(BaseHTTPRequestHandler):
            def _reply(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except Exception:
                    payload = {}
                if self.path == "/group-router/unknown":
                    stub.unknown_calls.append(payload)
                    self._reply(200, {"ok": True, "journal": "unknown_senders.json"})
                elif self.path == "/group-router/botname":
                    self._reply(200, {"username": "fosved_bot"})
                elif self.path == "/tg-api/sendMessage":
                    stub.send_calls.append(payload)
                    self._reply(200, {"ok": True, "result": {"message_id": 42}})
                else:
                    self._reply(404, {"ok": False, "error": "unknown path"})

            def log_message(self, *a):  # тишина в pytest-лог
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 4000), _Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def _harness_mlog(port):
    """Харнесс: НАСТОЯЩИЕ GroupRouter / GroupBotUsername / GroupAmbientPush /
    GroupAmbientSnapshot / GroupWakeDispatch / SendTelegramReplyThread;
    DetectDepartment — стаб (свой набор гвардов); зависимости — стабы в БД."""
    app = APP_SRC
    parts = [
        "// #822 GROUP-ROUTER-1: автогенерируемый харнесс — настоящие прод-паттерны\n"
        "// роутера групп; зависимости — стабы в таблицы-записи. Мост как в\n"
        "// entrypoint.sh прода (№391); capability-профиль — прод-форма app.mlog:1.\n"
        'profile capability { allow_carrier: "http_post" allow_carrier: "send_message" allow_carrier: "exec" }\n'
        'profile legacy { egress: permissive_with_audit }\n\n'
        'db { url: env("DATABASE_URL") }\n'
        'memory { persist: "kv_n822.db" }\n\n',
        _extract("TryVal", UTILS_SRC, "x.value", path="dept/utils.mlog"),
        "\n\n",
        _extract("SendTelegramReplyThread", app, "message_thread_id"),
        "\n\n",
        _extract("GroupRouter", app, "group_router_users"),
        "\n\n",
        _extract("GroupBotUsername", app, "tg_bot_username"),
        "\n\n",
        _extract("GroupAmbientPush", app, "86400.0"),
        "\n\n",
        _extract("GroupAmbientSnapshot", app, "ambient_"),
        "\n\n",
        _extract("GroupWakeDispatch", app, "group_router_ambient_depts"),
        "\n\n",
        "pattern AuditLog(action: String, dept: String, details: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO audit_log (action, actor, dept, details, status) VALUES (?, 'system', ?, ?, 'ok')\", [action, dept, details])\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern DetectDepartment(text: String) -> String {\n"
        "  // стаб детектора: /finance и бюджетные слова → finance; остальное — \"\"\n"
        "  if starts_with(text, \"/finance\") then { return \"finance\" }\n"
        "  if contains(lower(text), \"бюджет\") then { return \"finance\" }\n"
        "  return \"\"\n"
        "}\n\n"
        "pattern HandleDeptQuery(dept: String, query: String, chat_id: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO router_dispatch_calls (dept, query, chat_id) VALUES (?1, ?2, ?3)\", [dept, query, chat_id])\n"
        "  if contains(query, \"EMPTY\") then { return \"\" }\n"
        "  return \"ОТВЕТ:\" + dept\n"
        "}\n\n"
        "pattern SendTelegramReply(chat_id: String, text: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO router_delivery_calls (kind, dept, chat_id, text) VALUES ('reply', 'stub', ?1, ?2)\", [chat_id, text])\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern SendVoiceReply(chat_id: String, reply: String, dept: String) -> String {\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern SendReport(reply: String, dept: String, query: String, confidence: String, chat_id: String) -> String {\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern RecordUserMessage(chat_id: String, dept: String, text: String) -> String {\n"
        "  return \"ok\"\n"
        "}\n\n"
        + f"mlogserver {{\n  port: {port}\n  host: \"127.0.0.1\"\n\n"
        + '  route "/setup" method=GET {\n'
        + "    // тест-сетап kv: allowlists / ambient-depts / username / буфер\n"
        + '    let _ = kv_set(redact(query_param("k"), "all"), redact(query_param("v"), "all"))\n'
        + '    return "ok"\n'
        + "  }\n"
        + '  route "/route" method=POST {\n'
        + "    // ТОЧНАЯ копия ветки WebhookBody #822: GroupRouter до owner-check\n"
        + "    let data = json_body()\n"
        + '    let chat_id = redact(to_string(json_get(data, "message.chat.id", "0")), "all")\n'
        + '    let user_id = redact(to_string(json_get(data, "message.from.id", "0")), "all")\n'
        + '    let gr_text = redact(to_string(json_get(data, "message.text", "")), "all")\n'
        + "    return GroupRouter(data, chat_id, user_id, gr_text)\n"
        + "  }\n"
        + '  route "/kv" method=GET {\n'
        + '    return to_string(kv_get(redact(query_param("key"), "all")))\n'
        + "  }\n"
        + '  route "/dispatch-calls" method=GET {\n'
        + '    let rows = query("SELECT COUNT(*) AS c FROM router_dispatch_calls", [])\n'
        + '    return to_string(json_get(rows[0], "c", "0"))\n'
        + "  }\n"
        + "}\n",
    ]
    return "".join(parts)


def _free_port(preferred):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


class _Serve:
    """bin/mlog serve — по образцу tests/test_n821_bot_loop.py A.4."""

    def __init__(self, port):
        self.dir = tempfile.mkdtemp(prefix="n822-serve-")
        self.port = _free_port(port)
        self.db = os.path.join(self.dir, "fosved.db")
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "timestamp TEXT DEFAULT (datetime('now')), action TEXT, actor TEXT, dept TEXT, details TEXT, status TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS router_dispatch_calls "
                    "(id INTEGER PRIMARY KEY AUTOINCREMENT, dept TEXT, query TEXT, chat_id TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS router_delivery_calls "
                    "(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, dept TEXT, chat_id TEXT, text TEXT)")
        con.commit()
        con.close()
        src = os.path.join(self.dir, "harness.mlog")
        with open(src, "w", encoding="utf-8") as f:
            f.write(_harness_mlog(self.port))
        env = dict(os.environ)
        env.update({
            "DATABASE_URL": f"sqlite:{self.db}",
            "METALOGOS_ENV_ALLOWLIST": "DATABASE_URL,OWNER_TELEGRAM_ID",
            "METALOGOS_SERVE_BACKEND": "vm",
            "METALOGOS_HTTP_ALLOW_PRIVATE": "1",
            "METALOGOS_DATA_DIR": self.dir,
        })
        os.chmod(MLOG, 0o755)
        self.log = open(os.path.join(self.dir, "serve.log"), "w")
        self.proc = subprocess.Popen(
            [str(MLOG), "serve", src], cwd=self.dir, env=env,
            stdout=self.log, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid)
        self.url = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 90
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = open(self.log.name, errors="replace").read()[-800:]
                raise RuntimeError(f"mlog serve умер при старте:\n{tail}")
            try:
                requests.get(self.url + "/kv?key=probe", timeout=2)
                return
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("mlog serve не поднялся за 90 c")

    def stop(self):
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception:
                pass

    def _db(self, sql, params=()):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        rows = con.execute(sql, params).fetchall()
        con.close()
        return [dict(r) for r in rows]

    def setup_kv(self, key, value):
        r = requests.get(self.url + "/setup", params={"k": key, "v": value}, timeout=10)
        assert r.text == "ok"


GROUP_UPDATE = {
    "message": {
        "chat": {"id": -100555, "type": "supergroup"},
        "from": {"id": 22, "is_bot": False, "username": "member",
                 "first_name": "Участник"},
        "text": "текст",
    }
}


def _group_update(text, user_id=22, reply_to_bot=False, thread=None):
    u = json.loads(json.dumps(GROUP_UPDATE))
    u["message"]["text"] = text
    u["message"]["from"]["id"] = user_id
    if reply_to_bot:
        u["message"]["reply_to_message"] = {"from": {"id": 999, "is_bot": True}}
    if thread is not None:
        u["message"]["message_thread_id"] = thread
    return u


@pytest.fixture(scope="module")
def stub_tg():
    s = _StubTG()
    yield s
    s.stop()


@pytest.fixture(scope="module")
def serve():
    if os.name != "posix" or not MLOG.exists():
        pytest.skip("нужен bin/mlog (Linux)")
    s = _Serve(10441)
    yield s
    s.stop()


def _route(serve, update):
    r = requests.post(serve.url + "/route", json=update, timeout=30)
    return r.text


def test_a6a_private_chat_passthrough(serve):
    """Граница наряда: личка не трогается роутером (пустой возврат)."""
    u = {"message": {"chat": {"id": OWNER_ID, "type": "private"},
                     "from": {"id": int(OWNER_ID), "is_bot": False},
                     "text": "/finance прогноз"}}
    assert _route(serve, u) == ""


def test_a6b_drop_fail_closed_with_journal(serve, stub_tg):
    """DoD (fail-closed): пустые allowlists — всё DROP + audited-журнал без текста."""
    before = len(stub_tg.unknown_calls)
    assert _route(serve, _group_update("привет группа")) == "drop"
    assert len(stub_tg.unknown_calls) == before + 1
    payload = stub_tg.unknown_calls[-1]
    assert int(payload["chat_id"]) == -100555 and int(payload["user_id"]) == 22
    assert int(payload["text_len"]) == len("привет группа")
    assert "text" not in payload, "privacy: содержимое в журнал не идёт"
    drops = serve._db("SELECT dept FROM audit_log WHERE action='group_router_drop'")
    assert drops, "аудит DROP-решения"


def test_a6c_ambient_zero_llm_calls(serve, stub_tg):
    """DoD: сообщение группы без упоминания не вызывает LLM — 0 dispatch."""
    serve.setup_kv("group_router_users", "22")
    serve.setup_kv("group_router_chats", "-100555")
    before = serve._db("SELECT COUNT(*) AS c FROM router_dispatch_calls")[0]["c"]
    assert _route(serve, _group_update("обсуждаем поставки без упоминания")) == "ambient"
    after = serve._db("SELECT COUNT(*) AS c FROM router_dispatch_calls")[0]["c"]
    assert after == before, "AMBIENT = 0 вызовов департамента (0 токенов)"
    ambient = serve._db("SELECT dept FROM audit_log WHERE action='group_router_ambient'")
    assert ambient, "аудит ambient-записи"
    buf = requests.get(serve.url + "/kv",
                       params={"key": "ambient_-100555_"}, timeout=10).text
    assert "обсуждаем поставки" in buf, "текст в буфере (изоляция: thread пуст → ключ без суффикса)"


def test_a6d_wake_dept_command_dispatches(serve, stub_tg):
    """DoD: департаментская команда будит профильный отдел, ответ в группу."""
    r = _route(serve, _group_update("/finance прогноз кассового разрыва"))
    assert r == "wake"
    calls = serve._db("SELECT dept, query FROM router_dispatch_calls")
    assert calls and calls[-1]["dept"] == "finance"
    assert "прогноз кассового разрыва" in calls[-1]["query"]
    delivered = serve._db("SELECT text FROM router_delivery_calls WHERE kind='reply'")
    assert delivered and "ОТВЕТ:finance" in delivered[-1]["text"], (
        "ответ отдела доставлен в группу (без thread — через SendTelegramReply)")
    wake = serve._db("SELECT dept FROM audit_log WHERE action='group_router_wake'")
    assert wake and wake[-1]["dept"] == "finance"


def test_a6e_wake_by_mention_goes_to_yana(serve):
    """@упоминание бота (kv-кэш username) — WAKE в Яну (диспетчер офиса)."""
    serve.setup_kv("tg_bot_username", "fosved_bot")
    r = _route(serve, _group_update("вопрос @fosved_bot срочно"))
    assert r == "wake"
    calls = serve._db("SELECT dept FROM router_dispatch_calls")
    assert calls and calls[-1]["dept"] == "yana"


def test_a6f_wake_by_reply_to_bot(serve):
    """Ответ на сообщение бота — WAKE без упоминания."""
    r = _route(serve, _group_update("уточни деталь", reply_to_bot=True))
    assert r == "wake"
    calls = serve._db("SELECT dept FROM router_dispatch_calls")
    assert calls and calls[-1]["dept"] == "yana"


def test_a6g_general_command_hint_no_llm(serve, stub_tg):
    """Общая не-деп команда в группе — честная подсказка без LLM (не буфер)."""
    before_disp = serve._db("SELECT COUNT(*) AS c FROM router_dispatch_calls")[0]["c"]
    before_buf = requests.get(serve.url + "/kv",
                              params={"key": "ambient_-100555_"}, timeout=10).text
    r = _route(serve, _group_update("/stats"))
    assert r == "hint"
    after_disp = serve._db("SELECT COUNT(*) AS c FROM router_dispatch_calls")[0]["c"]
    assert after_disp == before_disp, "подсказка без LLM-вызова"
    after_buf = requests.get(serve.url + "/kv",
                             params={"key": "ambient_-100555_"}, timeout=10).text
    assert after_buf == before_buf, "hint не пишется в ambient-буфер"
    hints = serve._db("SELECT text FROM router_delivery_calls WHERE kind='reply'")
    assert hints and "личном чате бота" in hints[-1]["text"], "подсказка доставлена в группу"


def test_a6h_ambient_mixed_into_wake_query(serve):
    """DoD: ambient-контекст реально подмешивается при wake (разрешённый dept)."""
    serve.setup_kv("group_router_ambient_depts", "finance")
    assert _route(serve, _group_update("поставки задерживаются на неделе")) == "ambient"
    assert _route(serve, _group_update("контрагент молчит два дня")) == "ambient"
    r = _route(serve, _group_update("/finance что делать с контрагентом"))
    assert r == "wake"
    calls = serve._db("SELECT dept, query FROM router_dispatch_calls")
    q = calls[-1]["query"]
    assert "Контекст обсуждения в группе" in q, "ambient-заголовок в промпте"
    assert "поставки задерживаются" in q and "контрагент молчит" in q, (
        "ambient-записи подмешаны в запрос департамента")
    assert "что делать с контрагентом" in q, "сам запрос на месте"


def test_a6i_ambient_not_mixed_for_unlisted_dept(serve):
    """Граница наряда: подмешивание только разрешённым департаментам."""
    serve.setup_kv("group_router_ambient_depts", "finance")  # qa не в списке
    # qa-команда отсутствует в стабе детектора — проверяем через yana-упоминание
    assert _route(serve, _group_update("ещё контекст для буфера")) == "ambient"
    r = _route(serve, _group_update("вопрос @fosved_bot по общим делам"))
    assert r == "wake"
    calls = serve._db("SELECT dept, query FROM router_dispatch_calls")
    q = calls[-1]["query"]
    assert "Контекст обсуждения в группе" not in q, (
        "yana не в ambient-allowlist — подмешивания нет")


def test_a6j_buffer_cap_30_and_thread_isolation(serve):
    """Буфер: ≤30 записей; изоляция по chat_id+thread_id (наряд п.2)."""
    for i in range(35):
        assert _route(serve, _group_update(f"шумовое сообщение номер {i}")) == "ambient"
    buf = requests.get(serve.url + "/kv",
                       params={"key": "ambient_-100555_"}, timeout=10).text
    lines = [ln for ln in buf.split("\n") if ln.strip()]
    assert len(lines) <= 30, f"кольцо буфера: {len(lines)} > 30"
    assert "номер 34" in buf and "номер 0" not in buf, "свежие хвостом, старые вытеснены"
    # изоляция: ambient в топике 5 — отдельный ключ, основной буфер не тронут
    assert _route(serve, _group_update("топиковый контекст", thread=5)) == "ambient"
    tbuf = requests.get(serve.url + "/kv",
                        params={"key": "ambient_-100555_5"}, timeout=10).text
    assert "топиковый контекст" in tbuf
    main_after = requests.get(serve.url + "/kv",
                              params={"key": "ambient_-100555_"}, timeout=10).text
    assert "топиковый контекст" not in main_after, "изоляция thread_id"

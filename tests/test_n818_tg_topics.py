#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #818 TG-TOPICS-1: нативные топики департаментов в личном чате владельца.

Bot API 9.4 (createForumTopic в личке) + 10.4 (deep links t.me/<bot>/<thread>)
+ 10.5 (has_topic_sidebar). Сайдбар = навигация; сообщение в топике
диспетчерится профильному департаменту БЕЗ команды (DoD).

Гварды:
- СТАТИКА A.1: ветка WebhookBody по message_thread_id — после empty-text
  гварда, ДО callback-обработчика и командных блоков; не-командный текст
  (starts_with("/")==false); незнакомый топик — fail-open прежним путём;
- СТАТИКА A.2: команда /topics → TopicsBootstrap (создание/обновление
  сайдбара); kv-маппинг dept_topic_<dept> / topic_dept_<thread> / dept_link_<dept>;
- СТАТИКА A.3: TopicDispatch — HandleDeptQuery + SendVoiceReply + SendReport
  (каналы не менялись — границы пилота); пустой ответ — громкое сообщение
  В ТОПИК (SendTelegramReplyThread, message_thread_id в payload прозрачного
  шлюза /tg-api) + аудит topic_delegate_empty; аудит topic_routed = аналитика
  «топик против 106 команд» (наряд п.4);
- СТАТИКА A.4: шлюз /tg-api НЕ расширен (createForumTopic/getMe — python-only,
  #784 ст.4; app.mlog не зовёт createForumTopic сам); llm_proxy импортирует
  proxy.topics;
- PYTHON A.5: /topics/ensure — ok/deep_link, 400 на пустых аргументах и
  dept вне списка, честный {ok:false} при сбое Telegram; createForumTopic
  URL/payload; getMe-кэш;
- ИНТЕГРАЦИЯ A.6 (DoD, настоящий bin/mlog serve): настоящие TopicDispatch /
  TopicsBootstrap / SendTelegramReplyThread + стабы-зависимости; python-стаб
  Telegram API на :4000 (topics/ensure + tg-api/sendMessage с записью payload):
  маршрутизация без команды, команды — приоритет (passthrough), незнакомый
  топик — passthrough, пустой ответ — сообщение в топик с thread_id,
  bootstrap — 12 топиков + kv-маппинг + идемпотентность (повтор — без дублей).

Харнесс — по идиоме test_n821_bot_loop.py (_extract по балансу скобок,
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

# env ДО импорта proxy (конвенция тестов офиса)
os.environ.setdefault("API_SECRET", "test-secret-123")
os.environ.setdefault("TELEGRAM_WEBHOOK_SECRET", "tg-wh-secret")
os.environ.setdefault("OWNER_TELEGRAM_ID", OWNER_ID)
os.environ.setdefault("ZAI_API_KEY", "fake-key")
os.environ.setdefault("INTERNAL_API_TOKEN", "tok-n818-test-1234567")
os.environ.setdefault("DATABASE_PATH", "/tmp/fosved-n818-test")

sys.path.insert(0, str(ROOT))

APP_SRC = APP_MLOG.read_text(encoding="utf-8")
LLMPROXY_SRC = (ROOT / "llm_proxy.py").read_text(encoding="utf-8")
ROUTES_CORE_SRC = (ROOT / "proxy" / "routes_core.py").read_text(encoding="utf-8")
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

def test_a1_webhook_topic_branch_placement():
    assert '"message.message_thread_id"' in APP_SRC
    branch_pos = APP_SRC.index("let tg_thread_id")
    # после empty-text гварда (text уже финален: голос/документ/обычный текст)
    assert branch_pos > APP_SRC.index('if text == "" then { return respond("200 ok") }')
    # до callback-обработчика и командных блоков (приоритет маршрутизации)
    assert branch_pos < APP_SRC.index("// Callback query handler")
    # не-командный текст: команды в топике идут прежним путём (наряд п.4)
    assert 'starts_with(trim(text), "/") == false' in APP_SRC
    # kv-маппинг и диспетчер
    assert 'kv_get("topic_dept_" + tg_thread_id)' in APP_SRC
    assert "TopicDispatch(topic_dept, text, chat_id, tg_thread_id)" in APP_SRC


def test_a2_topics_command_bootstrap():
    cmd_pos = APP_SRC.index('starts_with(text, "/topics")')
    assert cmd_pos < APP_SRC.index("// DEPARTMENT ROUTING (13 depts)")
    assert "TopicsBootstrap(chat_id)" in APP_SRC
    boot = _extract("TopicsBootstrap", APP_SRC, "topics/ensure")
    assert '"dept_topic_" + d' in boot and '"topic_dept_" + new_tid' in boot
    assert '"dept_link_" + d' in boot, "глубокие ссылки t.me/<bot>/<thread> (10.4)"
    assert 'AuditLog("topic_bootstrap"' in boot


def test_a3_topic_dispatch_shape():
    disp = _extract("TopicDispatch", APP_SRC, "HandleDeptQuery")
    assert 'AuditLog("topic_routed", dept' in disp, "аналитика топик/команды (наряд п.4)"
    assert "SendVoiceReply(chat_id, reply, dept)" in disp
    assert "SendReport(reply, dept, query" in disp
    assert 'AuditLog("topic_delegate_empty", dept' in disp
    assert "SendTelegramReplyThread(chat_id" in disp, "пустой ответ — громко В ТОПИК"
    thread = _extract("SendTelegramReplyThread", APP_SRC, "message_thread_id")
    assert "to_float(thread_id)" in thread


def test_a4_gateway_not_extended_python_only():
    seg = ROUTES_CORE_SRC[ROUTES_CORE_SRC.index("_TG_API_METHODS"):
                          ROUTES_CORE_SRC.index("}", ROUTES_CORE_SRC.index("_TG_API_METHODS"))]
    assert "createForumTopic" not in seg and "getMe" not in seg
    # mlog сам в api.telegram.org не ходит (только loopback :4000) —
    # createForumTopic/getMe живёт в python (proxy/topics.py), токен не
    # пересекает mlog-слой (#784 ст.4)
    assert "api.telegram.org" not in APP_SRC
    assert "import proxy.topics" in LLMPROXY_SRC


# ── PYTHON A.5: /topics/ensure ─────────────────────────────────────────────

class TestTopicsEnsure:
    def test_ok_deep_link(self, monkeypatch):
        import llm_proxy
        import proxy.topics as tm
        monkeypatch.setattr(tm, "_tg_create_forum_topic", lambda cid, name: 55)
        monkeypatch.setattr(tm, "_tg_bot_username", lambda: "testbot")
        c = llm_proxy.app.test_client()
        r = c.post("/topics/ensure", json={"chat_id": "42", "dept": "finance"})
        data = r.get_json()
        assert r.status_code == 200 and data["ok"] is True
        assert data["thread_id"] == 55
        assert data["deep_link"] == "https://t.me/testbot/55"

    def test_missing_args_400(self):
        import llm_proxy
        c = llm_proxy.app.test_client()
        assert c.post("/topics/ensure", json={}).status_code == 400
        assert c.post("/topics/ensure", json={"chat_id": "42"}).status_code == 400

    def test_dept_outside_list_400(self):
        import llm_proxy
        c = llm_proxy.app.test_client()
        # yana/admin — диспетчер и системный слой, их топики не заводим
        assert c.post("/topics/ensure", json={"chat_id": "42", "dept": "yana"}).status_code == 400
        assert c.post("/topics/ensure", json={"chat_id": "42", "dept": "admin"}).status_code == 400

    def test_telegram_fail_honest_ok_false(self, monkeypatch):
        import llm_proxy
        import proxy.topics as tm
        monkeypatch.setattr(tm, "_tg_create_forum_topic", lambda cid, name: None)
        c = llm_proxy.app.test_client()
        r = c.post("/topics/ensure", json={"chat_id": "42", "dept": "finance"})
        assert r.status_code == 200 and r.get_json()["ok"] is False

    def test_create_forum_topic_url_payload(self, monkeypatch):
        import proxy.topics as tm
        seen = []
        monkeypatch.setattr(tm, "TELEGRAM_BOT_TOKEN", "tok-n818")
        monkeypatch.setattr(tm.http_requests, "post",
                            lambda url, json=None, timeout=None:
                            seen.append((url, json)) or
                            type("R", (), {"status_code": 200,
                                           "json": lambda s: {"ok": True,
                                                              "result": {"message_thread_id": 7}}})())
        tid = tm._tg_create_forum_topic("42", "Финансы")
        assert tid == 7
        url, payload = seen[0]
        assert "/createForumTopic" in url and "tok-n818" not in url.split("/bot")[0]
        assert payload == {"chat_id": "42", "name": "Финансы"}

    def test_bot_username_cached(self, monkeypatch):
        import proxy.topics as tm
        tm._reset_bot_username_cache()
        monkeypatch.setattr(tm, "TELEGRAM_BOT_TOKEN", "tok-n818")
        gets = []
        monkeypatch.setattr(tm.http_requests, "get",
                            lambda url, timeout=None:
                            gets.append(url) or
                            type("R", (), {"status_code": 200,
                                           "json": lambda s: {"ok": True,
                                                              "result": {"username": "fosved_bot"}}})())
        assert tm._tg_bot_username() == "fosved_bot"
        assert tm._tg_bot_username() == "fosved_bot"  # второй вызов — из кэша
        assert len(gets) == 1 and "/getMe" in gets[0]

    def test_deep_link_empty_without_username(self, monkeypatch):
        import llm_proxy
        import proxy.topics as tm
        monkeypatch.setattr(tm, "_tg_create_forum_topic", lambda cid, name: 66)
        monkeypatch.setattr(tm, "_tg_bot_username", lambda: None)
        c = llm_proxy.app.test_client()
        data = c.post("/topics/ensure", json={"chat_id": "42", "dept": "qa"}).get_json()
        assert data["ok"] is True and data["deep_link"] == "" and data["thread_id"] == 66


# ── ИНТЕГРАЦИЯ A.6: настоящий bin/mlog serve (DoD «тест диспетчера») ───────

class _StubTG:
    """Python-стаб Telegram-стороны на 127.0.0.1:4000: /topics/ensure
    (createForumTopic 9.4) и /tg-api/sendMessage — payload пишется в records."""

    def __init__(self):
        self.ensure_calls = []
        self.send_calls = []
        self._counter = 900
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
                if self.path == "/topics/ensure":
                    stub.ensure_calls.append(payload)
                    stub._counter += 1
                    tid = stub._counter
                    self._reply(200, {"ok": True, "thread_id": tid,
                                      "deep_link": f"https://t.me/testbot/{tid}",
                                      "dept": payload.get("dept", "")})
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
    """Харнесс: НАСТОЯЩИЕ TopicDispatch / TopicsBootstrap / SendTelegramReplyThread;
    зависимости — стабы с записью в БД (прод-формы вызовов сохранены)."""
    app = APP_SRC
    parts = [
        "// #818 TG-TOPICS-1: автогенерируемый харнесс — настоящие прод-паттерны\n"
        "// диспетчера топиков; зависимости — стабы в таблицы-записи.\n"
        "// TryVal — прод-паттерн dept/utils.mlog (контракт 0.19 для try-сайтов).\n"
        "// Мост как в entrypoint.sh прода (№391 redact-барьеры); capability-\n"
        "// профиль — прод-форма app.mlog:1, иначе http_post = NO_GRANT.\n"
        'profile capability { allow_carrier: "http_post" allow_carrier: "send_message" allow_carrier: "exec" }\n'
        'profile legacy { egress: permissive_with_audit }\n\n'
        'db { url: env("DATABASE_URL") }\n'
        'memory { persist: "kv_n818.db" }\n\n',
        _extract("TryVal", UTILS_SRC, "x.value", path="dept/utils.mlog"),
        "\n\n",
        _extract("SendTelegramReplyThread", app, "message_thread_id"),
        "\n\n",
        _extract("TopicDispatch", app, "HandleDeptQuery"),
        "\n\n",
        _extract("TopicsBootstrap", app, "topics/ensure"),
        "\n\n",
        "pattern AuditLog(action: String, dept: String, details: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO audit_log (action, actor, dept, details, status) VALUES (?, 'system', ?, ?, 'ok')\", [action, dept, details])\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern RecordUserMessage(chat_id: String, dept: String, text: String) -> String {\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern HandleDeptQuery(dept: String, query: String, chat_id: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO topic_dispatch_calls (dept, query, chat_id) VALUES (?1, ?2, ?3)\", [dept, query, chat_id])\n"
        "  if contains(query, \"EMPTY\") then { return \"\" }\n"
        "  return \"ОТВЕТ:\" + dept\n"
        "}\n\n"
        "pattern SendVoiceReply(chat_id: String, reply: String, dept: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO topic_delivery_calls (kind, dept, chat_id, text) VALUES ('voice', ?1, ?2, ?3)\", [dept, chat_id, reply])\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern SendReport(reply: String, dept: String, query: String, confidence: String, chat_id: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO topic_delivery_calls (kind, dept, chat_id, text) VALUES ('report', ?1, ?2, ?3)\", [dept, chat_id, reply])\n"
        "  return \"ok\"\n"
        "}\n\n"
        "pattern SendTelegramReply(chat_id: String, text: String) -> String {\n"
        "  let _ = db_execute(\"INSERT INTO topic_delivery_calls (kind, dept, chat_id, text) VALUES ('reply', 'stub', ?1, ?2)\", [chat_id, text])\n"
        "  return \"ok\"\n"
        "}\n\n"
        + f"mlogserver {{\n  port: {port}\n  host: \"127.0.0.1\"\n\n"
        + '  route "/setup" method=GET {\n'
        + "    // тест-сетап: kv-маппинг топик→департамент (как TopicsBootstrap кладёт)\n"
        + '    let _ = kv_set("topic_dept_" + redact(query_param("thread"), "all"), redact(query_param("dept"), "all"))\n'
        + '    return "ok"\n'
        + "  }\n"
        + '  route "/dispatch" method=POST {\n'
        + "    // ТОЧНАЯ копия ветки WebhookBody #818 (условия — те же)\n"
        + "    let data = json_body()\n"
        + '    let tg_thread_id = redact(to_string(json_get(data, "thread", "")), "all")\n'
        + '    let text = redact(to_string(json_get(data, "text", "")), "all")\n'
        + '    let chat = redact(to_string(json_get(data, "chat", "1")), "all")\n'
        + '    if tg_thread_id != "" then {\n'
        + '      if starts_with(trim(text), "/") == false then {\n'
        + '        let topic_dept = redact(to_string(kv_get("topic_dept_" + tg_thread_id)), "all")\n'
        + '        if topic_dept != "" then {\n'
        + "          let _ = TopicDispatch(topic_dept, text, chat, tg_thread_id)\n"
        + '          return "dispatched:" + topic_dept\n'
        + "        }\n"
        + "      }\n"
        + "    }\n"
        + '    return "passthrough"\n'
        + "  }\n"
        + '  route "/bootstrap" method=POST {\n'
        + "    let data = json_body()\n"
        + '    let chat = redact(to_string(json_get(data, "chat", "1")), "all")\n'
        + "    return TopicsBootstrap(chat)\n"
        + "  }\n"
        + '  route "/kv" method=GET {\n'
        + '    return to_string(kv_get(redact(query_param("key"), "all")))\n'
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
        self.dir = tempfile.mkdtemp(prefix="n818-serve-")
        self.port = _free_port(port)
        self.db = os.path.join(self.dir, "fosved.db")
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "timestamp TEXT DEFAULT (datetime('now')), action TEXT, actor TEXT, dept TEXT, details TEXT, status TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS topic_dispatch_calls "
                    "(id INTEGER PRIMARY KEY AUTOINCREMENT, dept TEXT, query TEXT, chat_id TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS topic_delivery_calls "
                    "(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, dept TEXT, chat_id TEXT, text TEXT)")
        con.commit()
        con.close()
        src = os.path.join(self.dir, "harness.mlog")
        with open(src, "w", encoding="utf-8") as f:
            f.write(_harness_mlog(self.port))
        env = dict(os.environ)
        env.update({
            "DATABASE_URL": f"sqlite:{self.db}",
            "METALOGOS_ENV_ALLOWLIST": "DATABASE_URL",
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


@pytest.fixture(scope="module")
def stub_tg():
    s = _StubTG()
    yield s
    s.stop()


@pytest.fixture(scope="module")
def serve():
    if os.name != "posix" or not MLOG.exists():
        pytest.skip("нужен bin/mlog (Linux)")
    s = _Serve(10431)
    yield s
    s.stop()


def _setup_topic(serve, thread, dept):
    r = requests.get(serve.url + "/setup", params={"thread": thread, "dept": dept}, timeout=10)
    assert r.text == "ok"


def test_a6a_dispatch_routes_without_command(serve):
    """DoD: сообщение в топике доходит до департамента БЕЗ команды."""
    _setup_topic(serve, "777", "finance")
    r = requests.post(serve.url + "/dispatch",
                      json={"thread": "777", "text": "прогноз по выручке на квартал",
                            "chat": "55"}, timeout=30)
    assert r.text == "dispatched:finance"
    calls = serve._db("SELECT dept, query, chat_id FROM topic_dispatch_calls")
    assert calls and calls[-1]["dept"] == "finance"
    assert calls[-1]["query"] == "прогноз по выручке на квартал"
    assert calls[-1]["chat_id"] == "55"
    delivery = serve._db("SELECT kind, dept FROM topic_delivery_calls WHERE dept='finance'")
    kinds = {d["kind"] for d in delivery}
    assert {"voice", "report"} <= kinds, "доставка — прежними каналами (границы пилота)"
    routed = serve._db("SELECT dept FROM audit_log WHERE action='topic_routed'")
    assert routed and routed[-1]["dept"] == "finance"


def test_a6b_command_in_topic_keeps_legacy_path(serve):
    """Наряд п.4: команды в топике — прежний командный путь (legacy)."""
    before = serve._db("SELECT COUNT(*) AS c FROM topic_dispatch_calls")[0]["c"]
    r = requests.post(serve.url + "/dispatch",
                      json={"thread": "777", "text": "/osp deep вопрос", "chat": "55"},
                      timeout=30)
    assert r.text == "passthrough"
    after = serve._db("SELECT COUNT(*) AS c FROM topic_dispatch_calls")[0]["c"]
    assert after == before, "команда не должна диспетчериться топиком"


def test_a6c_unknown_thread_passthrough(serve):
    """Fail-open: незнакомый топик — прежний путь без шума."""
    r = requests.post(serve.url + "/dispatch",
                      json={"thread": "999", "text": "свободный текст", "chat": "55"},
                      timeout=30)
    assert r.text == "passthrough"


def test_a6d_empty_reply_loud_into_topic(serve, stub_tg):
    """Пустой ответ отдела → громкое сообщение В ТОПИК (thread_id в payload
    прозрачного шлюза /tg-api — python-гейт не менялся)."""
    _setup_topic(serve, "888", "legal")
    before_sends = len(stub_tg.send_calls)
    r = requests.post(serve.url + "/dispatch",
                      json={"thread": "888", "text": "EMPTY пожалуйста", "chat": "55"},
                      timeout=30)
    assert r.text == "dispatched:legal"
    assert len(stub_tg.send_calls) == before_sends + 1
    payload = stub_tg.send_calls[-1]
    assert int(payload["message_thread_id"]) == 888, "ответ ушёл именно В ТОПИК"
    assert "не ответил" in payload["text"] and "legal" in payload["text"]
    empty_audit = serve._db("SELECT dept FROM audit_log WHERE action='topic_delegate_empty'")
    assert empty_audit and empty_audit[-1]["dept"] == "legal"


def test_a6e_bootstrap_creates_topics_kv_idempotent(serve, stub_tg):
    """DoD: сайдбар — 12 топиков департаментов; kv-маппинг; глубокие ссылки;
    повторный /topics — без дублей (идемпотентность по dept_topic_<dept>)."""
    r = requests.post(serve.url + "/bootstrap", json={"chat": "55"}, timeout=60)
    assert r.text == "ok"
    assert len(stub_tg.ensure_calls) == 12, "12 рабочих департаментов"
    finance_tid = requests.get(serve.url + "/kv", params={"key": "dept_topic_finance"},
                               timeout=10).text
    assert finance_tid.strip() != "", "kv: dept_topic_finance создан"
    back = requests.get(serve.url + f"/kv?key=topic_dept_{finance_tid}", timeout=10).text
    assert back.strip() == "finance", "обратный маппинг thread→dept"
    link = requests.get(serve.url + "/kv", params={"key": "dept_link_finance"}, timeout=10).text
    assert link.startswith("https://t.me/testbot/"), "глубокая ссылка 10.4"
    boot_audit = serve._db("SELECT dept FROM audit_log WHERE action='topic_bootstrap'")
    assert boot_audit, "аудит бутстрапа"
    replies = serve._db("SELECT text FROM topic_delivery_calls WHERE kind='reply'")
    assert replies and "t.me/testbot/" in replies[-1]["text"], "сводка с ссылками"
    # идемпотентность: повторный bootstrap не создаёт дублей топиков
    r2 = requests.post(serve.url + "/bootstrap", json={"chat": "55"}, timeout=60)
    assert r2.text == "ok"
    assert len(stub_tg.ensure_calls) == 12, "повтор без новых createForumTopic"

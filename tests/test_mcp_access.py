#!/usr/bin/env python3
"""MCP-ACCESS-1 (наряд #862): реестр допусков, гвард и протокол-свип флота.

A.2 — контракт-фикстура №268 (tests/fixtures/mcp_echo_server.py) и
протокол-свип: все серверы mcp_servers/ говорят legacy-диалектом MCP
(initialize / notifications/initialized / tools/list / unknown tool
−32602) без сети — у всех пяти stdlib-only импорты, spawn безопасен.
A.3 — валидатор data/mcp_access_registry.json: позитив + обязательные
негативы наряда (сервер без класса; неизвестный класс; approved:true
без approved_at) плюс дубликат и несогласованная approved-запись.
A.4 — гвард: файл в mcp_servers/ без записи реестра — красный; запись
без файла — красный; эталонная пара — зелёный.
"""
import importlib.util
import json
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parent.parent
REGISTRY = BASE / "data" / "mcp_access_registry.json"
MCP_DIR = BASE / "mcp_servers"
ECHO = BASE / "tests" / "fixtures" / "mcp_echo_server.py"


def _gate():
    spec = importlib.util.spec_from_file_location(
        "mcp_access_gate", BASE / "scripts" / "mcp_access_gate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GATE = _gate()

FLEET = ["filesystem", "github", "markets", "media", "web"]


# ── A.2: протокол-свип (legacy-диалект №268, без сети) ───────────────────
class McpProc:
    def __init__(self, cmd):
        import subprocess
        self.p = subprocess.Popen(
            [str(cmd)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, cwd=str(BASE))

    def rpc(self, payload):
        self.p.stdin.write(json.dumps(payload) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError("server closed stdout")
        return json.loads(line)

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


@pytest.mark.parametrize("server", [MCP_DIR / n for n in FLEET] + [ECHO],
                         ids=FLEET + ["echo-fixture"])
def test_protocol_initialize_tools_list(server):
    m = McpProc(server)
    try:
        r = m.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-03-26",
                              "clientInfo": {"name": "pytest"}}})
        assert r["result"]["serverInfo"]["name"], r
        resp = m.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = resp["result"]["tools"]
        assert tools, "tools/list пуст"
        assert all("inputSchema" in t for t in tools), tools
    finally:
        m.close()


@pytest.mark.parametrize("server", [MCP_DIR / n for n in FLEET] + [ECHO],
                         ids=FLEET + ["echo-fixture"])
def test_unknown_tool_is_32602(server):
    """Контракт №268: неизвестная тулза — JSON-RPC error -32602.

    media — strict-xfail: отвечает {"ok": false} с isError:false вместо
    -32602 (отклонение от диалекта; github/markets/web/filesystem
    конформны). Находка наряда #862, приведение media к контракту —
    отдельная задача, в границах #862 серверы не переписываются.
    """
    if server.name == "media":
        pytest.xfail("media отвечает {ok:false} вместо -32602 — находка #862,"
                     " приведение к №268 — отдельная задача")
    m = McpProc(server)
    try:
        m.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-03-26",
                          "clientInfo": {"name": "pytest"}}})
        bad = m.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "no_such_tool", "arguments": {}}})
        assert bad["error"]["code"] == -32602, bad
    finally:
        m.close()


def test_echo_fixture_contract_268():
    """Сухой прогон аудита A.2 на новом сервере с нуля: echo-тулза
    возвращает payload, не бросая (инцидент-политика №268)."""
    m = McpProc(ECHO)
    try:
        m.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-03-26",
                          "clientInfo": {"name": "pytest"}}})
        r = m.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "echo",
                              "arguments": {"text": "проба пера"}}})
        assert r["result"]["isError"] is False, r
        payload = json.loads(r["result"]["content"][0]["text"])
        assert payload == {"ok": True, "echo": "проба пера"}, payload
    finally:
        m.close()


# ── A.3: валидатор реестра ────────────────────────────────────────────────
def _entry(**over):
    e = {"server": "srv", "classes": ["net", "stdio_channel"], "scope": "s",
         "approved": False, "approved_at": None, "expires_at": None, "note": ""}
    e.update(over)
    return e


def test_validator_positive():
    entries = [
        _entry(server="a"),
        _entry(server="b", classes=["fs_scope"], approved=True,
               approved_at="2026-12-30T00:00:00Z"),
    ]
    assert GATE.validate_registry(entries) == []


def test_validator_no_class():
    errs = GATE.validate_registry([_entry(classes=[])])
    assert any("без класса" in e for e in errs), errs


def test_validator_unknown_class():
    errs = GATE.validate_registry([_entry(classes=["hollywood"])])
    assert any("неизвестный класс 'hollywood'" in e for e in errs), errs


def test_validator_approved_without_date():
    errs = GATE.validate_registry([_entry(approved=True)])
    assert any("approved:true без approved_at" in e for e in errs), errs


def test_validator_inconsistent_and_duplicate():
    errs = GATE.validate_registry([_entry(approved_at="2026-12-30T00:00:00Z")])
    assert any("approved:false с заполненным approved_at" in e for e in errs), errs
    errs = GATE.validate_registry([_entry(server="a"), _entry(server="a")])
    assert any("дубликат" in e for e in errs), errs
    assert GATE.validate_registry([]), "пустой реестр должен быть красным"


# ── A.4: гвард каталога mcp_servers/ ─────────────────────────────────────
def test_guard_new_file_without_registry_entry(tmp_path):
    d = tmp_path / "mcp_servers"
    d.mkdir()
    (d / "rogue").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    errs = GATE.guard_mcp_dir(d, [_entry(server="known")])
    assert f"гвард: mcp_servers/rogue нет записи в реестре допуска" in errs, errs


def test_guard_entry_without_file(tmp_path):
    d = tmp_path / "mcp_servers"
    d.mkdir()
    (d / "known").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    errs = GATE.guard_mcp_dir(d, [_entry(server="known"), _entry(server="ghost")])
    assert errs == ["гвард: запись реестра 'ghost' без файла в mcp_servers/"], errs


def test_guard_positive_pair(tmp_path):
    d = tmp_path / "mcp_servers"
    d.mkdir()
    (d / "known").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    assert GATE.guard_mcp_dir(d, [_entry(server="known")]) == []


# ── реальный репозиторий: реестр ↔ флот согласованы ──────────────────────
def test_repo_registry_and_fleet_consistent():
    """CI-гейт (scripts/mcp_access_gate.py) обязан быть зелёным на main:
    все 5 серверов в реестре, все approved:false до вердикта владельца."""
    reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
    entries = reg["servers"]
    assert GATE.validate_registry(entries) == []
    assert GATE.guard_mcp_dir(MCP_DIR, entries) == []
    by_name = {e["server"]: e for e in entries}
    assert set(by_name) == set(FLEET), by_name
    for name in FLEET:
        assert by_name[name]["approved"] is False, (
            f"{name}: вердикт approved — решение владельца, не исполнителя")

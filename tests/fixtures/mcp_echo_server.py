#!/usr/bin/env python3
"""tests/fixtures/mcp_echo_server.py — контракт-образец legacy-диалекта MCP (№268).

Локальная офисная копия эталона: в офисном репо файла не было — шапки
mcp_servers/* ссылались на tests/fixtures/mcp_echo_server.py из Metalogos
(№268), которого здесь нет (проверено шагом 0 наряда MCP-ACCESS-1 #862).
Назначение:
  - образец протокола для новых СВОИХ серверов: минимальный stdio-сервер,
    с которого начинается предподключенческий аудит (docs/mcp-access-policy.md);
  - фикс-мишень для протокол-свипа и сухого прогона аудита.

Диалект: newline-delimited JSON-RPC 2.0 over stdio.
  initialize                  -> result(protocolVersion, capabilities, serverInfo)
  notifications/initialized   -> notification, без ответа
  tools/list                  -> result.tools (одна тулза echo с inputSchema)
  tools/call (echo)           -> result.content=[{type:text}], isError=false
  tools/call (неизвестная)    -> error -32602
  неизвестный метод           -> error -32601
  shutdown                    -> закрытие stdin со стороны клиента

Инцидент-политика №268 соблюдена: тулза не бросает — отказ возвращается
в payload, stdout содержит ТОЛЬКО JSON-RPC. Вывод echo — недоверенные
данные (taint UserInput на стороне mlog), реальных источников не имеет.
"""
import json
import sys

SERVER_NAME = "fosved-echo"
SERVER_VERSION = "1.0.0"

TOOLS = [
    {"name": "echo",
     "description": "Вернуть текст как есть (контракт-образец №268): text",
     "inputSchema": {"type": "object",
                     "properties": {"text": {"type": "string"}},
                     "required": ["text"]}},
]


def _reply(rid, result):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})


def _err(rid, code, message):
    return json.dumps({"jsonrpc": "2.0", "id": rid,
                       "error": {"code": code, "message": message}})


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            print(_err(None, -32700, "parse error"), flush=True)
            continue
        method = req.get("method", "")
        rid = req.get("id")
        if method == "initialize":
            print(_reply(rid, {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }), flush=True)
        elif method == "notifications/initialized":
            pass  # notification: ответа нет
        elif method == "tools/list":
            print(_reply(rid, {"tools": TOOLS}), flush=True)
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name", "")
            args = params.get("arguments") or {}
            if name not in (t["name"] for t in TOOLS):
                print(_err(rid, -32602, f"unknown tool: {name}"), flush=True)
                continue
            text = str(args.get("text", ""))
            print(_reply(rid, {
                "content": [{"type": "text",
                             "text": json.dumps({"ok": True, "echo": text},
                                                ensure_ascii=False)}],
                "isError": False,
            }), flush=True)
        elif rid is not None:
            print(_err(rid, -32601, f"method not found: {method}"), flush=True)


if __name__ == "__main__":
    main()

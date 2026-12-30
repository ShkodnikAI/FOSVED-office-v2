#!/usr/bin/env python3
"""scripts/mcp_access_gate.py — MCP-ACCESS-1 (наряд #862): валидатор реестра
допусков MCP-серверов + гвард каталога mcp_servers/.

Третий контур допуска MCP (рядом с ядерным allowlist mcp_call и
Guardian-правилами mcp__*): каждый файл в mcp_servers/ обязан иметь запись
в data/mcp_access_registry.json; запись без файла и файл без записи —
красный CI. Вердикт approved:true — только владелец (до утверждения все
approved:false). Правила риска — docs/mcp-access-policy.md.

Правила валидатора (наряд A.3):
  - сервер без класса (classes пуст/отсутствует)          -> ошибка;
  - неизвестный класс (вне KNOWN_CLASSES)                 -> ошибка;
  - approved:true без approved_at                          -> ошибка;
  - approved:false с approved_at (несогласованная запись)  -> ошибка;
  - дубликат записи по имени сервера                       -> ошибка;
  - пустой/отсутствующий scope                             -> ошибка.

Гвард (наряд A.4): файл в mcp_servers/ без записи реестра -> ошибка;
запись реестра без файла -> ошибка.

CLI:
  python3 scripts/mcp_access_gate.py            # проверка реального репо
  python3 scripts/mcp_access_gate.py --json     # машинный вывод
  python3 scripts/mcp_access_gate.py --selftest # встроенные сценарии

Коды выхода: 0 — чисто; 1 — ошибки проверки; 2 — selftest не сошёлся.
"""
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "data" / "mcp_access_registry.json"
MCP_DIR = REPO_ROOT / "mcp_servers"

KNOWN_CLASSES = ("fs_scope", "net", "exec", "stdio_channel", "domain_data")

REQUIRED_FIELDS = ("server", "classes", "scope", "approved")


def validate_registry(entries):
    """Валидация списка записей реестра. Возвращает список строк-ошибок."""
    errors = []
    if not isinstance(entries, list) or not entries:
        return ["реестр пуст или не список серверов"]
    seen = set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            errors.append(f"запись #{i}: не объект")
            continue
        name = e.get("server")
        if not name or not isinstance(name, str):
            errors.append(f"запись #{i}: пустое/отсутствующее поле server")
            continue
        for field in REQUIRED_FIELDS:
            if field not in e:
                errors.append(f"{name}: отсутствует обязательное поле {field}")
        classes = e.get("classes")
        if not isinstance(classes, list) or not classes:
            errors.append(f"{name}: сервер без класса (classes пуст)")  # A.3-негатив 1
        else:
            for c in classes:
                if c not in KNOWN_CLASSES:
                    errors.append(f"{name}: неизвестный класс '{c}'")  # A.3-негатив 2
        approved = e.get("approved")
        if not isinstance(approved, bool):
            errors.append(f"{name}: поле approved не bool")
        approved_at = e.get("approved_at")
        if approved is True and not approved_at:
            errors.append(f"{name}: approved:true без approved_at")  # A.3-негатив 3
        if approved is False and approved_at:
            errors.append(f"{name}: approved:false с заполненным approved_at")
        if not e.get("scope") or not isinstance(e.get("scope"), str):
            errors.append(f"{name}: пустое/отсутствующее поле scope")
        expires_at = e.get("expires_at")
        if expires_at is not None and not isinstance(expires_at, str):
            errors.append(f"{name}: expires_at не строка/null")
        if not isinstance(e.get("note", ""), str):
            errors.append(f"{name}: note не строка")
        if name in seen:
            errors.append(f"{name}: дубликат записи в реестре")
        seen.add(name)
    return errors


def guard_mcp_dir(mcp_dir, entries):
    """Гвард каталога mcp_servers/ против реестра. Возвращает ошибки."""
    errors = []
    known = {e.get("server") for e in entries if isinstance(e, dict)}
    files = set()
    if mcp_dir.is_dir():
        for p in sorted(mcp_dir.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                files.add(p.name)
    else:
        errors.append(f"каталог {mcp_dir} не найден")
        return errors
    for f in sorted(files - known):
        errors.append(f"гвард: mcp_servers/{f} нет записи в реестре допуска")  # A.4-негатив
    for s in sorted(known - files):
        errors.append(f"гвард: запись реестра '{s}' без файла в mcp_servers/")
    return errors


def check_repo():
    """Полная проверка реального репозитория (валидатор + гвард)."""
    errors = []
    try:
        reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"реестр {REGISTRY_PATH} не читается: {e}"]
    entries = reg.get("servers") if isinstance(reg, dict) else None
    errors += validate_registry(entries)
    if entries:
        errors += guard_mcp_dir(MCP_DIR, entries)
    return errors


def selftest():
    """Встроенные сценарии: позитив и обязательные негативы наряда."""
    ok = [
        {"server": "a", "classes": ["net", "stdio_channel"], "scope": "s",
         "approved": False, "approved_at": None, "expires_at": None, "note": ""},
        {"server": "b", "classes": ["fs_scope"], "scope": "s",
         "approved": True, "approved_at": "2026-12-30T00:00:00Z",
         "expires_at": None, "note": ""},
    ]
    scenarios = [
        ("позитив", validate_registry(ok), []),
        ("без класса", validate_registry(
            [{**ok[0], "classes": []}]),
         ["a: сервер без класса (classes пуст)"]),
        ("неизвестный класс", validate_registry(
            [{**ok[0], "classes": ["hollywood"]}]),
         ["a: неизвестный класс 'hollywood'"]),
        ("approved без даты", validate_registry(
            [{**ok[0], "approved": True}]),
         ["a: approved:true без approved_at"]),
        ("дубликат", validate_registry([ok[0], ok[0]]),
         ["a: дубликат записи в реестре"]),
    ]
    bad = False
    for name, got, want in scenarios:
        if sorted(got) != sorted(want):
            print(f"selftest FAIL {name}: got={got} want={want}")
            bad = True
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        srv = tmp / "mcp_servers"
        srv.mkdir()
        for name in ("a", "b"):
            (srv / name).write_text("#!/usr/bin/env python3\n")
        assert guard_mcp_dir(srv, ok) == [], "эталонная пара обязана быть зелёной"
        (srv / "rogue").write_text("#!/usr/bin/env python3\n")
        errs = guard_mcp_dir(srv, ok)
        want_err = ["гвард: mcp_servers/rogue нет записи в реестре допуска"]
        if errs != want_err:
            print(f"selftest FAIL guard-негатив: got={errs} want={want_err}")
            bad = True
    return not bad


def main(argv):
    if "--selftest" in argv:
        return 0 if selftest() else 2
    errors = check_repo()
    if "--json" in argv:
        print(json.dumps({"ok": not errors, "errors": errors},
                         ensure_ascii=False, indent=2))
    else:
        if errors:
            for e in errors:
                print(f"MCP-ACCESS: {e}")
            print(f"MCP-ACCESS: {len(errors)} ошибок")
        else:
            print("MCP-ACCESS: реестр и mcp_servers/ согласованы, допуск чист")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

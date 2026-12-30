#!/usr/bin/env python3
"""scripts/lz_facts_gate.py — VFACTS-1 (наряд #863, A.1): валидатор
факт-профиля ЛЗ (data/lz_fact_profiles.json).

Образцы — scripts/price_watch_gate.py (наряд #858) и
scripts/mcp_access_gate.py (наряд #862): встроенный selftest обязательных
негативов + проверка реального репо; CI-джоба lz-facts.

Правила валидатора (наряд A.1):
  - факт без source_url                       -> ошибка (факт без ссылки
    не существует — устав ЛЗ, library/lz.md «Источники и ссылки»);
  - source_url не http(s)-URL                 -> ошибка;
  - факт без approved_at                      -> ошибка (дата обязательна
    всегда; у approved:true это дата утверждения — «approved:true без
    даты -> ошибка»);
  - неизвестный scope                         -> ошибка (сферы мониторинга
    ЛЗ: tech/politics/economics/events, library/lz.md «Сферы»);
  - status вне {active, retired}              -> ошибка;
  - пустой text / пустой fact_id              -> ошибка;
  - дубликат fact_id                          -> ошибка;
  - approved не bool                          -> ошибка.

Отличие от паттерна #858/#862: здесь approved_at обязателен и при
approved:false — наряд #863 A.1 задаёт это явно («без approved_at ->
ошибка» без условий); смысл поля — дата фиксации записи, у утверждённых
фактов — дата утверждения владельцем.

CLI:
  python3 scripts/lz_facts_gate.py            # проверка реального репо
  python3 scripts/lz_facts_gate.py --json     # машинный вывод
  python3 scripts/lz_facts_gate.py --selftest # встроенные сценарии

Коды выхода: 0 — чисто; 1 — ошибки; 2 — selftest не сошёлся.
"""
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILE_PATH = REPO_ROOT / "data" / "lz_fact_profiles.json"

SCOPES = ("tech", "politics", "economics", "events")
STATUSES = ("active", "retired")
TOP_KEYS = {"_comment", "version", "facts"}

_URL_RE = re.compile(r"^https?://\S+$")


def validate_facts(data):
    """Валидация факт-профиля. Возвращает список строк-ошибок."""
    errors = []
    if not isinstance(data, dict):
        return ["профиль: не объект {facts, version}"]
    extra = set(data) - TOP_KEYS
    for key in sorted(extra):
        errors.append(f"профиль: неизвестный ключ верхнего уровня {key!r}")
    facts = data.get("facts")
    if not isinstance(facts, list) or not facts:
        return errors + ["facts: пусто или не список"]
    seen = set()
    for i, f in enumerate(facts):
        if not isinstance(f, dict):
            errors.append(f"факт #{i}: не объект")
            continue
        fact_id = f.get("fact_id")
        if not isinstance(fact_id, str) or not fact_id.strip():
            errors.append(f"факт #{i}: пустой/отсутствующий fact_id")
            continue
        if fact_id in seen:
            errors.append(f"{fact_id}: дубликат fact_id в профиле")
        seen.add(fact_id)
        if not isinstance(f.get("text"), str) or not f["text"].strip():
            errors.append(f"{fact_id}: пустой/отсутствующий text")
        # факт без source_url не существует (устав ЛЗ; наряд A.1)
        url = f.get("source_url")
        if not isinstance(url, str) or not url.strip():
            errors.append(f"{fact_id}: факт без source_url — не существует")
        elif not _URL_RE.match(url.strip()):
            errors.append(f"{fact_id}: source_url не http(s)-URL: {url!r}")
        # approved_at обязателен всегда (наряд A.1: без approved_at -> ошибка)
        approved_at = f.get("approved_at")
        if not isinstance(approved_at, str) or not approved_at.strip():
            errors.append(f"{fact_id}: без approved_at")
        if f.get("scope") not in SCOPES:
            errors.append(f"{fact_id}: неизвестный scope: {f.get('scope')!r} "
                          f"(вне {SCOPES})")
        if f.get("status") not in STATUSES:
            errors.append(f"{fact_id}: status вне {STATUSES}: "
                          f"{f.get('status')!r}")
        approved = f.get("approved")
        if not isinstance(approved, bool):
            errors.append(f"{fact_id}: поле approved не bool")
        elif approved is True and not (
                isinstance(approved_at, str) and approved_at.strip()):
            # approved:true без даты -> ошибка (наряд A.1)
            errors.append(f"{fact_id}: approved:true без approved_at")
    return errors


def check_repo():
    """Проверка реального факт-профиля репозитория."""
    try:
        data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"профиль {PROFILE_PATH} не читается: {e}"]
    return validate_facts(data)


def selftest():
    """Встроенные сценарии: позитив и обязательные негативы наряда A.1."""

    def fact(**over):
        base = {"fact_id": "lz-f-0001",
                "text": "Архитектура Transformer представлена в 2017 году.",
                "source_url": "https://arxiv.org/abs/1706.03762",
                "approved_at": "2026-12-30", "scope": "tech",
                "status": "active", "approved": False}
        base.update(over)
        return base

    ok = {"version": 1, "facts": [fact()]}
    scenarios = [
        ("позитив", validate_facts(ok), []),
        ("факт без source_url", validate_facts(
            {"version": 1, "facts": [fact(source_url=None)]}),
         ["lz-f-0001: факт без source_url — не существует"]),
        ("факт без approved_at", validate_facts(
            {"version": 1, "facts": [fact(approved_at=None)]}),
         ["lz-f-0001: без approved_at"]),
        ("неизвестный scope", validate_facts(
            {"version": 1, "facts": [fact(scope="gossip")]}),
         ["lz-f-0001: неизвестный scope: 'gossip' "
          "(вне ('tech', 'politics', 'economics', 'events'))"]),
        ("approved:true без даты", validate_facts(
            {"version": 1, "facts": [fact(approved=True, approved_at=None)]}),
         ["lz-f-0001: без approved_at",
          "lz-f-0001: approved:true без approved_at"]),
    ]
    bad = False
    for name, got, want in scenarios:
        if sorted(got) != sorted(want):
            print(f"selftest FAIL {name}: got={got} want={want}")
            bad = True
    dup = validate_facts({"version": 1, "facts": [fact(), fact()]})
    if dup != ["lz-f-0001: дубликат fact_id в профиле"]:
        print(f"selftest FAIL дубликат fact_id: got={dup}")
        bad = True
    st = validate_facts({"version": 1, "facts": [fact(status="draft")]})
    if not any("status вне" in e for e in st):
        print(f"selftest FAIL кривой status: got={st}")
        bad = True
    return not bad


def main(argv):
    if "--selftest" in argv:
        return 0 if selftest() else 2
    errors = check_repo()
    if "--json" in argv:
        print(json.dumps({"ok": not errors, "errors": errors},
                         ensure_ascii=False, indent=2))
    elif errors:
        for e in errors:
            print(f"LZ-FACTS: {e}")
        print(f"LZ-FACTS: {len(errors)} ошибок")
    else:
        print("LZ-FACTS: факт-профиль ЛЗ валиден")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""scripts/collect_profiles_gate.py — INFO-PIPELINE-1 (наряд #860, A.1):
валидатор реестра профилей сбора (data/collect_profiles.json).

Образцы — scripts/price_watch_gate.py (#858), scripts/lz_facts_gate.py
(#863): встроенный selftest обязательных негативов + проверка реального
репо; CI-джоба collect-profiles.

Правила (наряд A.1 + структура):
  профиль:
  - без profile_id / дубликат profile_id       -> ошибка;
  - dept без/вне {lz, supply, acc, marketing,
    finance}                                   -> ошибка (неизвестный dept);
  - schedule вне {every_4h, daily, weekly}     -> ошибка;
  - output вне {brief_line, card, table}       -> ошибка;
  - cap_per_digest не int или < 1              -> ошибка;
  - approved не bool; approved:true без
    approved_at                                -> ошибка;
  - sources пусто/не список                    -> ошибка.
  источник:
  - без source_id / дубликат в профиле         -> ошибка;
  - kind вне {rss, json_api, db_view}          -> ошибка;
  - rss/json_api без http(s)-url               -> ошибка;
  - json_api без mapping.url/title             -> ошибка;
  - db_view без view вне {news_cache,
    lz_channels, price_journal}                -> ошибка;
  - max_items не int или < 1                   -> ошибка;
  - approved не bool                           -> ошибка.

CLI: [--json] [--selftest]; коды: 0 чисто, 1 ошибки, 2 selftest не сошёлся.
"""
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILE_PATH = REPO_ROOT / "data" / "collect_profiles.json"

DEPTS = ("lz", "supply", "acc", "marketing", "finance")
SCHEDULES = ("every_4h", "daily", "weekly")
OUTPUTS = ("brief_line", "card", "table")
KINDS = ("rss", "json_api", "db_view")
DB_VIEWS = ("news_cache", "lz_channels", "price_journal")

_URL_RE = re.compile(r"^https?://\S+$")


def _approved_sync(name, entry, errors):
    """approved:true без approved_at — ошибка (паттерн #858/#863)."""
    approved = entry.get("approved")
    if not isinstance(approved, bool):
        errors.append(f"{name}: approved не bool")
        return
    if approved is True and not entry.get("approved_at"):
        errors.append(f"{name}: approved:true без approved_at")


def validate_sources(profile_id, sources):
    errors = []
    if not isinstance(sources, list) or not sources:
        return [f"{profile_id}: sources пусто или не список"]
    seen = set()
    for i, s in enumerate(sources):
        if not isinstance(s, dict):
            errors.append(f"{profile_id}: источник #{i} не объект")
            continue
        sid = s.get("source_id")
        if not isinstance(sid, str) or not sid.strip():
            errors.append(f"{profile_id}: источник #{i} без source_id")
            continue
        name = f"{profile_id}/{sid}"
        if sid in seen:
            errors.append(f"{name}: дубликат source_id в профиле")
        seen.add(sid)
        if s.get("kind") not in KINDS:
            errors.append(f"{name}: kind вне {KINDS}: {s.get('kind')!r}")
            continue
        kind = s["kind"]
        if kind in ("rss", "json_api"):
            url = s.get("url")
            if not isinstance(url, str) or not _URL_RE.match(url.strip()):
                errors.append(f"{name}: {kind} без http(s)-url")
            if kind == "json_api":
                mapping = s.get("mapping")
                if not isinstance(mapping, dict) or not mapping.get("url") \
                        or not mapping.get("title"):
                    errors.append(f"{name}: json_api без mapping.url/title")
        if kind == "db_view":
            if s.get("view") not in DB_VIEWS:
                errors.append(f"{name}: db_view view вне {DB_VIEWS}: "
                              f"{s.get('view')!r}")
        mi = s.get("max_items", 8)
        if not isinstance(mi, int) or isinstance(mi, bool) or mi < 1:
            errors.append(f"{name}: max_items не int >= 1")
        _approved_sync(name, s, errors)
    return errors


def validate_profiles(data):
    errors = []
    if not isinstance(data, dict):
        return ["реестр: не объект {profiles}"]
    extra = set(data) - {"_comment", "version", "profiles"}
    for key in sorted(extra):
        errors.append(f"реестр: неизвестный ключ верхнего уровня {key!r}")
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        return errors + ["profiles: пусто или не список"]
    seen = set()
    for i, p in enumerate(profiles):
        if not isinstance(p, dict):
            errors.append(f"профиль #{i}: не объект")
            continue
        pid = p.get("profile_id")
        if not isinstance(pid, str) or not pid.strip():
            errors.append(f"профиль #{i}: без profile_id")
            continue
        if pid in seen:
            errors.append(f"{pid}: дубликат profile_id в реестре")
        seen.add(pid)
        if p.get("dept") not in DEPTS:
            errors.append(f"{pid}: неизвестный dept: {p.get('dept')!r} "
                          f"(вне {DEPTS})")
        if p.get("schedule") not in SCHEDULES:
            errors.append(f"{pid}: schedule вне {SCHEDULES}")
        if p.get("output") not in OUTPUTS:
            errors.append(f"{pid}: output вне {OUTPUTS}")
        cap = p.get("cap_per_digest")
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            errors.append(f"{pid}: cap_per_digest не int >= 1")
        _approved_sync(pid, p, errors)
        errors.extend(validate_sources(pid, p.get("sources")))
    return errors


def check_repo():
    try:
        data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"реестр {PROFILE_PATH} не читается: {e}"]
    return validate_profiles(data)


def selftest():
    def src(**over):
        base = {"source_id": "arxiv-rss", "kind": "rss",
                "url": "http://export.arxiv.org/rss/cs.AI",
                "max_items": 8, "approved": False}
        base.update(over)
        return base

    def prof(**over):
        base = {"profile_id": "lz-default", "dept": "lz",
                "schedule": "every_4h", "output": "brief_line",
                "cap_per_digest": 10, "approved": False,
                "approved_at": None, "sources": [src()]}
        base.update(over)
        return base

    ok = {"version": 1, "profiles": [prof()]}
    scenarios = [
        ("позитив", validate_profiles(ok), []),
        ("источник без kind", validate_profiles(
            {"version": 1, "profiles": [
                prof(sources=[src(kind=None)])]}),
         ["lz-default/arxiv-rss: kind вне ('rss', 'json_api', 'db_view'): "
          "None"]),
        ("источник без url", validate_profiles(
            {"version": 1, "profiles": [prof(sources=[src(url=None)])]}),
         ["lz-default/arxiv-rss: rss без http(s)-url"]),
        ("cap_per_digest < 1", validate_profiles(
            {"version": 1, "profiles": [prof(cap_per_digest=0)]}),
         ["lz-default: cap_per_digest не int >= 1"]),
        ("неизвестный dept", validate_profiles(
            {"version": 1, "profiles": [prof(dept="marketing2")]}),
         ["lz-default: неизвестный dept: 'marketing2' "
          "(вне ('lz', 'supply', 'acc', 'marketing', 'finance'))"]),
    ]
    bad = False
    for name, got, want in scenarios:
        if sorted(got) != sorted(want):
            print(f"selftest FAIL {name}: got={got} want={want}")
            bad = True
    dup = validate_profiles({"version": 1, "profiles": [prof(), prof()]})
    if dup != ["lz-default: дубликат profile_id в реестре"]:
        print(f"selftest FAIL дубликат profile_id: got={dup}")
        bad = True
    dbv = validate_profiles({"version": 1, "profiles": [
        prof(sources=[src(kind="db_view", view="shop_products",
                          url=None)])]})
    if not any("db_view view вне" in e for e in dbv):
        print(f"selftest FAIL db_view: got={dbv}")
        bad = True
    ja = validate_profiles({"version": 1, "profiles": [
        prof(sources=[src(kind="json_api", mapping={"title": "t"})])]})
    if not any("json_api без mapping.url/title" in e for e in ja):
        print(f"selftest FAIL json_api mapping: got={ja}")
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
            print(f"COLLECT-PROFILES: {e}")
        print(f"COLLECT-PROFILES: {len(errors)} ошибок")
    else:
        print("COLLECT-PROFILES: реестр профилей сбора валиден")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

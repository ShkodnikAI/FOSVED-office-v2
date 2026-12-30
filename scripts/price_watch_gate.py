#!/usr/bin/env python3
"""scripts/price_watch_gate.py — SUPPLY-PRICE-1 (наряд #858, A.4): валидатор
реестра позиций ценового дозора и параметров цен (data/price_watch_positions.json).

Образец — scripts/mcp_access_gate.py (наряд #862): встроенный selftest
обязательных негативов + проверка реального репо; CI-джоба price-watch.

Правила валидатора (наряд A.4):
  параметры (params):
  - отрицательный порог (outlier_pct/jump_pct < 0)            -> ошибка;
  - min_sources < 1                                           -> ошибка;
  - stale_days < 1                                            -> ошибка;
  - frequency вне {daily, weekly, monthly}                    -> ошибка;
  - пустые vat/price_kind                                     -> ошибка;
  - approved:true без approved_at                             -> ошибка;
  - approved:false с approved_at                              -> ошибка.
  позиции (positions):
  - позиция без имени/id                                      -> ошибка;
  - дубликат позиции                                          -> ошибка;
  - источник не http(s)-URL                                   -> ошибка;
  - позиция без источников                                    -> warning
    completeness_unverified (НЕ ошибка — наряд задаёт именно warning);
  - frequency позиции вне множества                           -> ошибка;
  - product_id не int/null                                    -> ошибка;
  - approved:true/false без/с approved_at (синхронность)      -> ошибка.

CLI:
  python3 scripts/price_watch_gate.py            # проверка реального репо
  python3 scripts/price_watch_gate.py --json     # машинный вывод
  python3 scripts/price_watch_gate.py --selftest # встроенные сценарии

Коды выхода: 0 — чисто (warnings допустимы); 1 — ошибки; 2 — selftest не сошёлся.
"""
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "data" / "price_watch_positions.json"

FREQUENCIES = ("daily", "weekly", "monthly")

REQUIRED_PARAMS = ("outlier_pct", "jump_pct", "stale_days", "min_sources",
                   "vat", "price_kind", "frequency")

WARN_COMPLETENESS = "completeness_unverified"

_URL_RE = re.compile(r"^https?://\S+$")


def _approved_sync(name, entry, errors, kind=""):
    """approved:true без approved_at / approved:false с датой — ошибка
    (паттерн реестра допусков #862)."""
    approved = entry.get("approved")
    if not isinstance(approved, bool):
        errors.append(f"{kind}{name}: поле approved не bool")
        return
    approved_at = entry.get("approved_at")
    if approved is True and not approved_at:
        errors.append(f"{kind}{name}: approved:true без approved_at")
    if approved is False and approved_at:
        errors.append(f"{kind}{name}: approved:false с заполненным approved_at")


def _validate_param(name, spec, errors):
    if not isinstance(spec, dict):
        errors.append(f"params.{name}: не объект {{value, approved}}")
        return
    if "value" not in spec:
        errors.append(f"params.{name}: отсутствует value")
        return
    v = spec["value"]
    if name in ("outlier_pct", "jump_pct"):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            errors.append(f"params.{name}: порог не число")
        elif v < 0:
            errors.append(f"params.{name}: отрицательный порог ({v})")  # A.4-негатив 1
        elif v >= 100:
            errors.append(f"params.{name}: порог ≥ 100% не имеет смысла")
    elif name == "stale_days":
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            errors.append(f"params.stale_days: должно быть целым ≥ 1")
    elif name == "min_sources":
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            errors.append(f"params.min_sources: меньше 1")  # A.4-негатив 2
    elif name in ("vat", "price_kind"):
        if not isinstance(v, str) or not v.strip():
            errors.append(f"params.{name}: пустое значение")
    elif name == "frequency":
        if v not in FREQUENCIES:
            errors.append(f"params.frequency: вне {FREQUENCIES}")
    if not isinstance(spec.get("approved"), bool):
        errors.append(f"params.{name}: поле approved не bool")


def validate_params(params):
    """Валидация блока параметров цен. Возвращает список строк-ошибок."""
    errors = []
    if not isinstance(params, dict):
        return ["params: не объект"]
    for name in REQUIRED_PARAMS:
        if name not in params:
            errors.append(f"params: отсутствует параметр {name}")
            continue
        _validate_param(name, params[name], errors)
    extra = set(params) - set(REQUIRED_PARAMS) - {"_comment"}
    for name in sorted(extra):
        errors.append(f"params: неизвестный параметр {name}")
    return errors


def validate_positions(positions):
    """Валидация списка позиций. Возвращает (errors, warnings)."""
    errors, warnings = [], []
    if not isinstance(positions, list) or not positions:
        return ["positions: пусто или не список"], warnings
    seen = set()
    for i, p in enumerate(positions):
        if not isinstance(p, dict):
            errors.append(f"позиция #{i}: не объект")
            continue
        pos_id = p.get("position")
        if not pos_id or not isinstance(pos_id, str):
            errors.append(f"позиция #{i}: пустое/отсутствующее поле position")
            continue
        if not str(p.get("name") or "").strip():
            errors.append(f"{pos_id}: пустое/отсутствующее поле name")
        if pos_id in seen:
            errors.append(f"{pos_id}: дубликат позиции в реестре")
        seen.add(pos_id)
        sources = p.get("sources")
        if not isinstance(sources, list) or not sources:
            warnings.append(f"{pos_id}: позиция без источников")  # A.4: warning
            warnings.append(f"{pos_id}:{WARN_COMPLETENESS}")
        else:
            for s in sources:
                if not isinstance(s, str) or not _URL_RE.match(s.strip()):
                    errors.append(f"{pos_id}: источник не http(s)-URL: {s!r}")
        freq = p.get("frequency")
        if freq is not None and freq not in FREQUENCIES:
            errors.append(f"{pos_id}: frequency вне {FREQUENCIES}")
        pid = p.get("product_id")
        if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool)):
            errors.append(f"{pos_id}: product_id не int/null")
        if not isinstance(p.get("synonyms", []), list):
            errors.append(f"{pos_id}: synonyms не список")
        _approved_sync(pos_id, p, errors)
    return errors, warnings


def check_repo():
    """Полная проверка реального репозитория. Возвращает (errors, warnings)."""
    try:
        reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"реестр {REGISTRY_PATH} не читается: {e}"], []
    if not isinstance(reg, dict):
        return ["реестр не объект {params, positions}"], []
    errors = validate_params(reg.get("params"))
    pos_errors, warnings = validate_positions(reg.get("positions"))
    errors += pos_errors
    return errors, warnings


def selftest():
    """Встроенные сценарии: позитив и обязательные негативы наряда."""
    def params(**over):
        base = {"outlier_pct": 30, "jump_pct": 20, "stale_days": 30,
                "min_sources": 3, "vat": "unknown", "price_kind": "unknown",
                "frequency": "weekly"}
        base.update(over)
        return {k: {"value": v, "approved": False} for k, v in base.items()}

    def position(**over):
        base = {"position": "lopata-shtyk-25kg", "name": "Лопата штыковая",
                "sources": ["https://21vek.by/"], "frequency": "weekly",
                "product_id": None, "approved": False, "approved_at": None}
        base.update(over)
        return base

    ok_params = params()
    ok_positions = [position()]
    scenarios = [
        ("позитив", validate_params(ok_params) +
         validate_positions(ok_positions)[0], []),
        ("отрицательный порог", validate_params(
            {**params(), "outlier_pct": {"value": -5, "approved": False}}),
         ["params.outlier_pct: отрицательный порог (-5)"]),
        ("min_sources < 1", validate_params(
            {**params(), "min_sources": {"value": 0, "approved": False}}),
         ["params.min_sources: меньше 1"]),
        ("неизвестная частота", validate_params(
            {**params(), "frequency": {"value": "hourly", "approved": False}}),
         ["params.frequency: вне ('daily', 'weekly', 'monthly')"]),
    ]
    bad = False
    for name, got, want in scenarios:
        if sorted(got) != sorted(want):
            print(f"selftest FAIL {name}: got={got} want={want}")
            bad = True
    # позиция без источников — warning, не ошибка (наряд A.4)
    errs, warns = validate_positions([position(sources=[])])
    if errs or f"lopata-shtyk-25kg:{WARN_COMPLETENESS}" not in warns:
        print(f"selftest FAIL позиция без источников: errors={errs} "
              f"warnings={warns}")
        bad = True
    if validate_positions([position(), position()])[0] != \
            ["lopata-shtyk-25kg: дубликат позиции в реестре"]:
        print("selftest FAIL дубликат позиции")
        bad = True
    if validate_positions([position(approved=True)])[0] != \
            ["lopata-shtyk-25kg: approved:true без approved_at"]:
        print("selftest FAIL approved-синхронность")
        bad = True
    return not bad


def main(argv):
    if "--selftest" in argv:
        return 0 if selftest() else 2
    errors, warnings = check_repo()
    if "--json" in argv:
        print(json.dumps({"ok": not errors, "errors": errors,
                          "warnings": warnings}, ensure_ascii=False, indent=2))
    else:
        for w in warnings:
            print(f"PRICE-WATCH warning: {w}")
        if errors:
            for e in errors:
                print(f"PRICE-WATCH: {e}")
            print(f"PRICE-WATCH: {len(errors)} ошибок")
        else:
            print("PRICE-WATCH: реестр позиций и параметров валиден")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

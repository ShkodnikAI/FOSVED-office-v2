"""№514-барьер для выхлопа LLM-верификатора: извлечение score — тихое.

Наряд #848: идиома `to_float(TryVal(try json_get(<X>_parsed, "result",
"0.5")))` роняет обработчик отдела [TYPE_MISMATCH], если верификатор
(untrusted, B1/№806) вернёт "result" нечисловой строкой или структурой.
Живая проба bin/mlog test (main @ 816efb3, 2026-12-23):
  to_float("высокая")            -> [TYPE_MISMATCH] (№514);
  to_float_or(мусор-строка, 0.5) -> тихий дефолт;
  to_float_or(<Struct>, 0.5)     -> тоже бросает ("use to_string first"),
                                    поэтому исправная форма — to_string ПЕРВЫМ.
Гварды ct_eq(<resp>, "()")/contains(<resp>, "error") от нечислового
"result" не защищают: to_float стоит вне try.

Контракт закреплён для app.mlog/dept/*.mlog: каждое чтение
json_get(<X>_parsed, "result", "0.5") идёт через
to_float_or(to_string(...), 0.5) — тихо, с дефолтом.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent

# место извлечения score верификатора (untrusted выхлоп)
RE_SCORE_SITE = re.compile(r'json_get\(\w+_parsed, "result", "0\.5"\)')
# бросающая форма — to_float сразу по TryVal (№514: TYPE_MISMATCH)
RE_THROWING = re.compile(
    r'to_float\(TryVal\(try json_get\(\w+_parsed, "result", "0\.5"\)\)')
# тихая форма — to_string первым, затем to_float_or с дефолтом
RE_QUIET = re.compile(
    r'to_float_or\(to_string\(TryVal\(try json_get\(\w+_parsed, "result", "0\.5"\)\)\), 0\.5\)')


def _files():
    return [ROOT / "app.mlog"] + sorted((ROOT / "dept").glob("*.mlog"))


def _sites(pattern):
    out = []
    for f in _files():
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("//"):
                continue
            if pattern.search(line):
                out.append(f"{f.relative_to(ROOT)}:{i}")
    return out


def test_no_throwing_to_float_on_verifier_score():
    bad = _sites(RE_THROWING)
    assert not bad, (
        "извлечение score верификатора бросает to_float (№514): нечисловой "
        "result роняет обработчик отдела [TYPE_MISMATCH]:\n" + "\n".join(bad)
    )


def test_every_verifier_score_site_is_quiet():
    sites = _sites(RE_SCORE_SITE)
    assert sites, ("не найдено ни одного места извлечения score верификатора — "
                   "паттерн теста устарел, обновить по живому коду")
    quiet = set(_sites(RE_QUIET))
    missing = [s for s in sites if s not in quiet]
    assert not missing, (
        "места извлечения score верификатора без тихой формы "
        "to_float_or(to_string(...), 0.5):\n" + "\n".join(missing)
    )

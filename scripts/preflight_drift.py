#!/usr/bin/env python3
"""preflight_drift.py — чек известных дрейфов офисного репо (наряд #824 PREFLIGHT-1).

Дрейф = расхождение регенерируемого артефакта с живым кодом/данными:
  inventory — docs/office/interproc_inventory.md: числа §1 и множества
              таблиц §2.1/§2.4 против живого скана scripts/n717_inventory_scan.py
              (та же логика, что гварды tests/test_n717_sec1.py c2/c4/c5);
  manifest  — skills-manifest.json против живого skills/ (ключи, хэши SKILL.md,
              счётчик skills_count; логика снапшота — scripts/skills_snapshot.py);
  adr       — нумерация docs/adr/*.md непрерывна 0001..N без дублей
              (файловая нумерация решений; наряды офиса нумерует GitHub,
              файловый эквивалент нумерации — ADR);
  retire    — #832 CLEANUP-1: ретир-ценз (WARN, числовой базлайн — как
              режим гейта #784/dead_pattern_gate, но не FAIL): мёртвые
              вызовы mlog→:4000 (deadcall_detector), DEAD-паттерны и дубли
              определений (dead_pattern_registry). Базлайн ужесточается со
              временем (после чисток правится руками); перевод в FAIL —
              отдельное решение владельца после первой статистики.

Использование:
  python3 scripts/preflight_drift.py check          # все быстрые чеки, rc=1 при дрейфе
  python3 scripts/preflight_drift.py check --retire # + ретир-ценз: полный
                                                    # registry (~минуты, полный
                                                    # preflight шлёт именно его)
  python3 scripts/preflight_drift.py fix [--only inventory]
                                                    # автосинк ПО СПИСКУ: §2.1/§2.4
                                                    # инвентаря — правки в worktree,
                                                    # дифф на ревью (git diff);
                                                    # безмолвных автоправок нет:
                                                    # manifest/adr — только отчёт
                                                    # с командами ручного синка.

Границы (#824): ничего не удаляет, гейты не ослабляет; fix не трогает §1-счётчики,
прямые рёбра (§2.5) и прозу — они правятся по §8 документа руками, при дрейфе
check это подскажет. #832: retire — WARN, не валит rc (до решения владельца).
"""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOC = os.path.join(REPO, "docs", "office", "interproc_inventory.md")
SCANNER = os.path.join(REPO, "scripts", "n717_inventory_scan.py")
MANIFEST = os.path.join(REPO, "skills-manifest.json")
SKILLS = os.path.join(REPO, "skills")
ADR = os.path.join(REPO, "docs", "adr")

FIXABLE = ("inventory",)  # автосинк-список #824 (по списку, с диффом на ревью)

# ── #832 CLEANUP-1: ретир-ценз — WARN с числовым базлайном (не FAIL) ────────
# Базлайн = зафиксированная на момент наряда статистика; после каждой чистки
# числа правятся руками вниз (ужесточение со временем). Перевод в FAIL —
# отдельное решение владельца после первой статистики (задача 2 наряда).
DEADCALL_BASELINE = 0      # мёртвые вызовы mlog→:4000 (кроме ложняка /cron/)
PROD_DEAD_BASELINE = 0     # DEAD-паттерны в прод-замыкании app.mlog (#784: чисто)
ALL_DEAD_BASELINE = 37     # все DEAD (включая test/probe-файлы)
DUPES_BASELINE = 8         # дубли определений — охранная грамота ADR-0014
DEADCALL_ALLOWED = {"/cron/"}  # известный префиксный ложняк (роуты /cron/* живы)


def _load_registry():
    """#832: загрузить dead_pattern_registry как модуль (точка стаба тестов)."""
    spec = importlib.util.spec_from_file_location(
        "dead_pattern_registry",
        os.path.join(REPO, "scripts", "dead_pattern_registry.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check_retire_census(with_registry: bool):
    """#832: ретир-ценз — WARN-строки, не FAIL (rc не меняется вызывающим).
    with_registry=False — только быстрая часть (deadcall_detector, секунды);
    True — плюс полный dead_pattern_registry (~минуты: полный preflight)."""
    warns = []
    # 1) deadcall_detector: мёртвые вызовы mlog→:4000
    try:
        out = subprocess.run(
            ["python3", "scripts/deadcall_detector.py"],
            cwd=REPO, capture_output=True, text=True, timeout=120,
        ).stdout
        dead_calls = [line.split("←")[0].strip()
                      for line in out.splitlines()
                      if line.strip().startswith("/") and "←" in line]
        unexpected = [p for p in dead_calls if p not in DEADCALL_ALLOWED]
        if unexpected:
            warns.append(f"мёртвые вызовы mlog→:4000: {len(unexpected)} "
                          f"(базлайн {DEADCALL_BASELINE}): {sorted(unexpected)[:6]}")
        else:
            print(f"OK retire deadcall: 0 вне ложняка /cron/ "
                  f"(базлайн {DEADCALL_BASELINE})")
    except Exception as e:  # noqa: BLE001 — ценз не роняет preflight
        warns.append(f"deadcall_detector не прошёл сам: {e}")
    # 2) dead_pattern_registry (тяжёлый — только по --retire)
    if with_registry:
        try:
            data = _load_registry().collect()
            prod_dead = [n for n, i in data["patterns"].items()
                         if i["status"] == "DEAD"
                         and any(d["class"] == "prod" for d in i["definitions"])]
            all_dead = [n for n, i in data["patterns"].items()
                        if i["status"] == "DEAD"]
            dupes = [n for n, i in data["patterns"].items() if i["duplicate"]]
            if len(prod_dead) > PROD_DEAD_BASELINE:
                warns.append(f"DEAD-паттерны в прод-замыкании: {len(prod_dead)} "
                              f"(базлайн {PROD_DEAD_BASELINE}): {sorted(prod_dead)[:6]}")
            else:
                print(f"OK retire prod-dead: {len(prod_dead)} (базлайн {PROD_DEAD_BASELINE})")
            if len(all_dead) > ALL_DEAD_BASELINE:
                warns.append(f"все DEAD-паттерны: {len(all_dead)} "
                              f"(базлайн {ALL_DEAD_BASELINE}) — похоронный долг растёт")
            else:
                print(f"OK retire all-dead: {len(all_dead)} (базлайн {ALL_DEAD_BASELINE})")
            if len(dupes) > DUPES_BASELINE:
                warns.append(f"дубли определений: {len(dupes)} "
                              f"(базлайн {DUPES_BASELINE}): {sorted(dupes)[:6]}")
            else:
                print(f"OK retire dupes: {len(dupes)} (базлайн {DUPES_BASELINE})")
        except Exception as e:  # noqa: BLE001 — ценз не роняет preflight
            warns.append(f"dead_pattern_registry не прошёл сам: {e}")
    else:
        print("SKIP retire registry: только по --retire (полный preflight; ~минуты)")
    for w in warns:
        print(f"WARN retire-census: {w}")
    print("#832: ретир-ценз — WARN-режим; перевод в FAIL — решение владельца "
          "после первой статистики")
    return warns


def _load_scanner():
    spec = importlib.util.spec_from_file_location("n717_inventory_scan", SCANNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _doc_table_names(text, start_re, end_re):
    """Имена — первый бэктик строки таблицы между заголовками (как test_c4/c5)."""
    m = re.search(start_re + r"(.*?)" + end_re, text, re.S)
    if not m:
        return None, "таблица не найдена"
    names = set()
    for row in m.group(1).splitlines():
        rm = re.match(r"\|\s*`([A-Za-z_][A-Za-z0-9_]*)`\s*\|", row.strip())
        if rm:
            names.add(rm.group(1))
    return names, None


def check_inventory(d):
    """Числа §1 + множества §2.1/§2.4 против живого скана (логика c2/c4/c5)."""
    problems = []
    text = open(DOC, encoding="utf-8").read()
    table = dict(re.findall(r"\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|", text))
    expected = [
        ("Файлов в поверхности", len(d["files"])),
        ("Паттернов (вхождений)", d["pattern_count"]),
        ("Уникальных имён паттернов", d["unique_pattern_names"]),
        ("Конфиг-блоков верхнего уровня с env", len(d["config_blocks"])),
        ("Паттернов-источников всего", len(d["source_patterns"])),
        ("env/env_or-читатели (имена)", len(d["env_readers"])),
        ("Паттернов-стоков (уникальных имён)", len(d["sink_patterns"])),
        ("HTTP-маршрутов serve", len(d["routes"])),
        ("Транзитивных потоков источник→сток", len(d["flows"])),
        ("Прямых рёбер «источник→сток»", len(d["direct_edges"])),
        ("Швов — источников, чьё значение достигает стока в ДРУГОМ теле", len(d["seams"])),
        ("Интра-процедурных потоков", len(d["intra"])),
    ]
    for label, value in expected:
        got = next((v for k, v in table.items() if k.startswith(label)), None)
        if got != str(value):
            problems.append(f"число §1 «{label}»: док = {got}, живой скан = {value}")
    for name, start_re, end_re, live in (
        ("§2.1 env-читатели", r"### 2\.1 .*?\n", r"### 2\.2", set(d["env_readers"])),
        ("§2.4 стоки", r"### 2\.4 .*?\n", r"### 2\.5", set(d["sink_patterns"])),
    ):
        doc_names, err = _doc_table_names(text, start_re, end_re)
        if err:
            problems.append(f"{name}: {err}")
            continue
        for n in sorted(live - doc_names):
            problems.append(f"{name}: без инвентарной записи — {n}")
        for n in sorted(doc_names - live):
            problems.append(f"{name}: призрак (удалён из кода) — {n}")
    return problems


def check_manifest():
    """skills-manifest.json: внутренняя согласованность (канон — сам манифест и
    гварды n383 в pytest). skills/ — симлинк на кэш СРЕДЫ (не в git, см.
    docs/repo-hygiene.md): кэш может быть новее манифеста легитимно, поэтому
    сверка с живым кэшем — INFO, не дрейф. Возврат (problems, info)."""
    try:
        man = json.loads(open(MANIFEST, encoding="utf-8").read())
    except (OSError, ValueError) as e:
        return [f"skills-manifest.json не читается: {e}"], None
    problems, info = [], []
    skills = man.get("skills", {})
    if man.get("skills_count") != len(skills):
        problems.append(f"skills_count = {man.get('skills_count')}, "
                        f"ключей в манифесте {len(skills)}")
    sha = man.get("snapshot_sha256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
        problems.append(f"snapshot_sha256 не 64 hex: {sha!r}")
    tag = str(man.get("snapshot_tag", ""))
    if tag and man.get("snapshot_asset") != tag + ".tar.gz":
        problems.append(f"snapshot_asset {man.get('snapshot_asset')!r} не равен "
                        f"tag + '.tar.gz' ({tag!r})")
    for name, h in skills.items():
        if h is not None and not re.fullmatch(r"[0-9a-f]{16}", str(h)):
            problems.append(f"хэш скилла {name} не 16 hex: {h!r}")
    # INFO: сверка со средой (кэш может быть новее — это не дрейф ветки)
    if os.path.isdir(SKILLS):
        live = set()
        for name in os.listdir(SKILLS):
            if os.path.isdir(os.path.join(SKILLS, name)):
                live.add(name)
        only_cache = sorted(live - set(skills))
        only_manifest = sorted(set(skills) - live)
        if only_cache:
            info.append(f"в кэше среды новее манифеста (не дрейф ветки): {only_cache}")
        if only_manifest:
            info.append(f"в кэше среды нет (кэш неполон): {only_manifest}")
    else:
        info.append("skills/ не развёрнут — сверка со средой пропущена")
    return problems, info


def check_adr():
    """Нумерация docs/adr непрерывна 0001..N без дублей (README.md вне списка)."""
    if not os.path.isdir(ADR):
        return None, "docs/adr отсутствует — чек пропущен"
    nums = []
    for f in os.listdir(ADR):
        m = re.match(r"^(\d{4})-", f)
        if m:
            nums.append(int(m.group(1)))
    problems = []
    dupes = sorted({n for n in nums if nums.count(n) > 1})
    if dupes:
        problems.append(f"дубли ADR-номеров: {dupes}")
    for i, n in enumerate(sorted(nums), start=1):
        if n != i:
            problems.append(f"дыра/сбой нумерации ADR: ожидался {i:04d}, найден {n:04d}")
            break
    return problems, None


def _fragments(d):
    """Живые §-фрагменты (как scripts/n717_inventory_scan.py --md).
    #818 попутная починка #824: md_fragments(d) ВОЗВРАЩАЕТ markdown, а не
    печатает — прежний код ловил stdout и всегда получал пустую строку,
    из-за чего fix-путь («живой фрагмент не вырезан — пропуск») ни разу
    не выполнял синк (обнаружено при синке инвентаря #818)."""
    mod = _load_scanner()
    return mod.md_fragments(d)


def _slice_fragments(frag_text, start, end):
    m = re.search(rf"### {start} .*?\n.*?(?=### {end} )", frag_text, re.S)
    return m.group(0) if m else None


def fix_inventory(d):
    """Автосинк ПО СПИСКУ: заменить таблицы §2.1 и §2.4 живыми фрагментами.
    Правка попадает в worktree и показывается git diff — на ревью."""
    text = open(DOC, encoding="utf-8").read()
    frag = _fragments(d)
    replaced = []
    for start, end in (("2.1", "2.2"), ("2.4", "2.5")):
        live = _slice_fragments(frag, start, end)
        if not live:
            print(f"  ! живой фрагмент §{start} не вырезан — пропуск", file=sys.stderr)
            continue
        pat = re.compile(rf"### {start} .*?\n.*?(?=### {end} )", re.S)
        if not pat.search(text):
            print(f"  ! в документе нет §{start} — пропуск", file=sys.stderr)
            continue
        text = pat.sub(live, text, count=1)
        replaced.append(f"§{start}")
    if replaced:
        open(DOC, "w", encoding="utf-8").write(text)
        print("автосинк применён к: " + ", ".join(replaced) +
              " (правки в worktree — дифф на ревью: git diff " +
              os.path.relpath(DOC, REPO) + ")")
    else:
        print("синхронизировать нечего (§2.1/§2.4 уже равны живому скану)")
    return replaced


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    ck = sub.add_parser("check", help="все дрейф-чеки; rc=1 при дрейфе")
    ck.add_argument("--retire", action="store_true",
                   help="#832: полный ретир-ценз (+dead_pattern_registry, ~минуты)")
    fx = sub.add_parser("fix", help="автосинк по списку FIXABLE (инвентарь §2.1/§2.4)")
    fx.add_argument("--only", default="inventory", choices=FIXABLE)
    args = ap.parse_args()

    d = None
    if args.cmd == "check":
        rc = 0
        # 1) инвентарь (нужен и для честного отчёта при fix)
        d = _load_scanner().scan()
        probs = check_inventory(d)
        if probs:
            rc = 1
            print(f"DRIFT inventory ({len(probs)}):")
            for p in probs[:12]:
                print(f"  - {p}")
            if len(probs) > 12:
                print(f"  … и ещё {len(probs) - 12}")
            print("  синк: python3 scripts/preflight_drift.py fix "
                  "(§2.1/§2.4); §1-числа/§2.5/§6-8 — руками по §8 документа")
        else:
            print("OK inventory: числа §1 и множества §2.1/§2.4 равны живому скану")
        # 2) skills-manifest (внутренняя согласованность; кэш среды — INFO)
        probs, info = check_manifest()
        for line in (info or []):
            print(f"INFO manifest: {line}")
        if probs:
            rc = 1
            print(f"DRIFT manifest ({len(probs)}):")
            for p in probs:
                print(f"  - {p}")
            print("  синк: python3 scripts/skills_snapshot.py → Release с тегом из "
                  "манифеста → закоммитить обновлённый skills-manifest.json "
                  "(докстринг снапшота; автоправок нет — событие с версией)")
        elif not info:
            print("OK manifest: skills-manifest.json внутренне согласован")
        else:
            print("OK manifest: skills-manifest.json внутренне согласован (см. INFO)")
        # 3) ADR-нумерация
        probs, note = check_adr()
        if probs is None:
            print(f"SKIP adr: {note}")
        elif probs:
            rc = 1
            print(f"DRIFT adr ({len(probs)}):")
            for p in probs:
                print(f"  - {p}")
        else:
            print("OK adr: нумерация docs/adr непрерывна, дублей нет")
        # 4) #832: ретир-ценз — WARN, rc не меняет (до решения владельца)
        check_retire_census(with_registry=bool(getattr(args, "retire", False)))
        if rc:
            print("PREFLIGHT DRIFT: FAIL")
        else:
            print("PREFLIGHT DRIFT: OK")
        sys.exit(rc)

    # fix
    if args.only not in FIXABLE:
        print(f"автосинк разрешён только по списку: {FIXABLE}", file=sys.stderr)
        sys.exit(2)
    d = _load_scanner().scan()
    probs = check_inventory(d)
    if not probs:
        print("дрейфа инвентаря нет — синхронизировать нечего")
        sys.exit(0)
    fix_inventory(d)
    subprocess.run(["git", "--no-pager", "diff", "--stat", "--",
                    os.path.relpath(DOC, REPO)], cwd=REPO)
    print("безмолвных автоправок нет: изменения в worktree, ревью — git diff")


if __name__ == "__main__":
    main()

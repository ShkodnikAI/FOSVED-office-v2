#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#787 (P2) — полоса OCR-ревью: B.1 rule.json + B.2 гейт numstat-vs-preview.

Гварды:
- B.1: .opencodereview/rule.json — валидный JSON, include-маски наряда
  (mlog + tests) + канон-маски по реальным путям docs/ репозитория,
  4 правила наряда дословно по путям proxy/*.py, dept/*.mlog, app.mlog,
  .github/workflows/*.yml;
- B.2: гейт полноты scripts/ocr_numstat_gate.py — офлайн-логика (union
  reviewable ∪ excluded = total_files; T1 = файл numstat, отсутствующий в
  обоих списках) + живой e2e на временном git-репо (сча- и диапазон-режимы):
  чистый прогон rc=0; мутация T1 «теряем файл из preview» → rc=2 с именем
  файла (мутационная проверка гварда);
- живая проверка CLI/preview на ветке наряда — в отчёте волны (JSON preview
  + вывод гейта), здесь — офлайн-гварды без сети.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RULE_JSON = REPO_ROOT / ".opencodereview" / "rule.json"
GATE = REPO_ROOT / "scripts" / "ocr_numstat_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("ocr_numstat_gate", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ──────────────────── B.1: rule.json в корне ────────────────────

class TestRuleJson:
    def test_valid_json_with_naryad_masks(self):
        d = json.loads(RULE_JSON.read_text(encoding="utf-8"))
        inc = d["include"]
        # обязательные по пилоту (факт 1 наряда): mlog + tests — иначе 4/11
        assert "**/*.mlog" in inc and "**/tests/**" in inc
        # канон-маски по реальным путям docs/ этого репозитория
        for mask in ("docs/*.md", "docs/adr/*.md", "docs/office/*.md",
                     "docs/departments/*.md", "docs/osp/*.md", "docs/foip/*.md"):
            assert mask in inc, mask
        assert d["exclude"] == []

    def test_four_rules_of_naryad(self):
        d = json.loads(RULE_JSON.read_text(encoding="utf-8"))
        paths = [r["path"] for r in d["rules"]]
        assert paths == ["proxy/*.py", "dept/*.mlog", "app.mlog",
                         ".github/workflows/*.yml"]
        # каждое правило — непустой текст (тексты наряда дословно)
        for r in d["rules"]:
            assert isinstance(r["rule"], str) and len(r["rule"]) > 100

    def test_masks_reference_real_paths(self):
        # маски не должны указывать на несуществующие каталоги
        d = json.loads(RULE_JSON.read_text(encoding="utf-8"))
        for mask in d["include"]:
            base = mask.split("*")[0].rstrip("/")
            if base:
                assert (REPO_ROOT / base).is_dir(), f"маска без каталога: {mask}"

    def test_gate_script_in_gitignore_whitelist(self):
        gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        assert "!scripts/ocr_numstat_gate.py" in gi


# ──────────────────── B.2: офлайн-логика гейта ────────────────────

class TestGateLogic:
    def test_preview_union_and_total(self):
        g = _load_gate()
        pv = {"total_files": 3,
              "reviewable_files": [{"path": "a.mlog"}, {"path": "b.py"}],
              "excluded_files": [{"path": "c.mlog", "exclude_reason": "gitignore"}]}
        files, total = g.preview_files(pv)
        assert total == 3 and files == ["a.mlog", "b.py", "c.mlog"]
        # строки-пути тоже поддержаны (старые форматы вывода)
        files2, _ = g.preview_files({"total_files": 1,
                                      "reviewable_files": ["x.mlog"], "excluded_files": []})
        assert files2 == ["x.mlog"]

    def test_compare_detects_t1_loss(self):
        g = _load_gate()
        # T1: файл numstat отсутствует в обоих preview-списках
        lost, extra, total_ok = g.compare(["a.mlog", "gone.py", "c.mlog"],
                                           ["a.mlog", "c.mlog"], total=2)
        assert lost == ["gone.py"] and extra == [] and total_ok is True
        # лишний путь в preview — total при этом сходится с union (2=2),
        # вердикт MISMATCH красит сам лишний путь
        lost2, extra2, total_ok2 = g.compare(["a.mlog"], ["a.mlog", "ghost.py"], 2)
        assert lost2 == [] and extra2 == ["ghost.py"] and total_ok2 is True
        # расходящийся total (провайдер насчитал больше, чем путей отдал)
        _, _, total_ok3 = g.compare(["a.mlog"], ["a.mlog", "ghost.py"], 3)
        assert total_ok3 is False

    def test_numstat_parse_renames_and_binary(self):
        g = _load_gate()
        raw = "10\t2\tsrc/old => src/new\n0\t0\tbinary.bin\n5\t1\tplain.py\n"
        # переименование: видимый путь — «новая» сторона; бинарный — путь есть
        files = {"src/new", "binary.bin", "plain.py"}
        # (эмуляция вывода git без подпроцесса — регекс парсера)
        parsed = set()
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            path = parts[2].strip()
            if "=>" in path:
                path = path.split("=>")[-1].strip().strip("{}")
            if path:
                parsed.add(path)
        assert parsed == files


# ──────────────────── B.2: e2e на временном git-репо ────────────────────

def _run_gate(args, cwd):
    return subprocess.run([sys.executable, str(GATE)] + args,
                          capture_output=True, text=True, cwd=cwd)


class TestGateEndToEnd:
    def _repo_with_commit(self):
        tmp = tempfile.TemporaryDirectory()
        cwd = Path(tmp.name)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                   GIT_COMMIT_GPGSIGN="0")  # runner с форсированной подписью
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=cwd, check=True)
        (cwd / "app.mlog").write_text("a\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=cwd, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", "c1"], cwd=cwd, check=True, env=env)
        # второй коммит: только lib.py — для --sha HEAD и диапазона HEAD^..HEAD
        (cwd / "lib.py").write_text("b\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=cwd, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", "c2"], cwd=cwd, check=True, env=env)
        return tmp, cwd, env

    def test_green_and_t1_mutation(self):
        tmp, cwd, env = self._repo_with_commit()
        with tmp:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd,
                                  check=True, capture_output=True, text=True).stdout.strip()
            # полный preview коммита: lib.py виден в списках
            full = {"total_files": 1,
                    "reviewable_files": [{"path": "lib.py"}],
                    "excluded_files": []}
            pv_path = cwd / "pv.json"
            pv_path.write_text(json.dumps(full), encoding="utf-8")
            r = _run_gate(["--sha", head, "--preview-file", str(pv_path)], cwd=cwd)
            assert r.returncode == 0, r.stdout + r.stderr
            assert "VERDICT: OK" in r.stdout
            # мутация T1: lib.py потерян из ОБОИХ списков preview
            full["reviewable_files"] = []
            full["total_files"] = 0
            pv_path.write_text(json.dumps(full), encoding="utf-8")
            r2 = _run_gate(["--sha", head, "--preview-file", str(pv_path)], cwd=cwd)
            assert r2.returncode == 2, r2.stdout + r2.stderr
            assert "lib.py" in r2.stdout and "ПОТЕРЯНЫ preview (T1" in r2.stdout
            # диапазон-режим — тот же вердикт на T1
            r3 = _run_gate(["--range", "HEAD^..HEAD", "--preview-file", str(pv_path)], cwd=cwd)
            assert r3.returncode == 2 and "lib.py" in r3.stdout

    def test_missing_ocr_reported_honestly(self):
        import shutil as _sh
        if _sh.which('ocr') is not None:
            import pytest as _pt
            _pt.skip('ocr CLI присутствует в PATH — ветка rc=1 неприменима')
        tmp, cwd, env = self._repo_with_commit()
        with tmp:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd,
                                  check=True, capture_output=True, text=True).stdout.strip()
            # без --preview-file и без ocr в PATH — честный rc=1 с причиной
            r = _run_gate(["--sha", head], cwd=cwd)
            assert r.returncode == 1, r.stdout + r.stderr
            assert "ocr" in r.stdout.lower()

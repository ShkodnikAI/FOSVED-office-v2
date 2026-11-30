#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#781 OSP-FRESH-2: возраст данных — в шапку видимой карточки ОСП.

Перенос из #740 (закрыт по мержу; дефект задокументирован аудитом 25.11):
шапка свежести OSPFreshnessHeader формируется (:617-625) и вставляется
только в LLM-контекст (:870) — OSPFCardLine (строка карточки, которую
видит владелец) возраст не несла. Пример: карточка OSP 25.11 01:50
(Лукашенко/ВНС) — строки нет.

Что проверяем:
1) статгварды: OSPFCardLine читает question и зовёт OSPFreshnessCardLine;
   OSPFreshnessCardLine гейтится OSPSkipLiveSearch, источник — OSPFreshnessData,
   форма «Данные на: … (возраст N ч)», возраст -1 владельцу не показывается;
2) живой прогон фикстуры (мок свежести — по тексту вопроса):
   событийный вопрос → строка с временем и возрастом;
   вневременной вопрос (OSPSkipLiveSearch) → строки нет;
   unavailable → честное «недоступно»; пустой кэш → «нет записей по теме».
"""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

os.environ.setdefault("OWNER_TELEGRAM_ID", "12345")
os.environ.setdefault("ZAI_API_KEY", "fake-key")
os.environ.setdefault("API_SECRET", "test-secret-123")

OSP = (REPO / "dept" / "osp.mlog").read_text(encoding="utf-8")


def _segment(src: str, decl: str) -> str:
    start = src.index(decl)
    rest = src[start + len(decl):]
    nxt = rest.find("\npattern ")
    return (decl + rest[:nxt]) if nxt != -1 else (decl + rest)


CARD_SEG = _segment(OSP, "pattern OSPFCardLine(")
FRESHLINE_SEG = _segment(OSP, "pattern OSPFreshnessCardLine(")


# ─────────────── статические гварды ───────────────

def test_card_line_reads_question_and_calls_freshness():
    """OSPFCardLine читает question из строки и несёт строку свежести."""
    assert "resolve_by, question FROM osp_forecast" in CARD_SEG, \
        "в SELECT не добавлена колонка question"
    assert "OSPFreshnessCardLine(" in CARD_SEG, \
        "строка свежести не вшита в карточку"


def test_freshness_line_source_and_gates():
    """Источник — OSPFreshnessData; вневременные вопросы — без строки;
    форма «Данные на: … (возраст N ч)»; недоступность и пустой кэш
    называются честно; возраст -1 (нет данных) не показывается."""
    assert "OSPSkipLiveSearch(query)" in FRESHLINE_SEG
    assert "OSPFreshnessData(query, \"osp\")" in FRESHLINE_SEG
    assert '"\\nДанные на: " + latest + " (возраст " + age + " ч)"' in FRESHLINE_SEG
    assert "недоступно (свежесть не оценена)" in FRESHLINE_SEG
    assert "нет записей по теме" in FRESHLINE_SEG
    assert '"(возраст -1 ч)"' not in FRESHLINE_SEG  # -1 не показывается как возраст


# ─────────────── живой прогон фикстуры ───────────────

def _run_fixture() -> str:
    """Генерация фикстуры из актуального osp.mlog + mlog run → stdout."""
    subprocess.run([sys.executable, str(REPO / "scripts" / "n781_fixture.py"),
                    str(REPO / "test_n781v1.mlog")], check=True, cwd=REPO)
    dbdir = Path("/tmp/n781")
    dbdir.mkdir(parents=True, exist_ok=True)
    db = dbdir / "t.db"
    if db.exists():
        db.unlink()
    env = dict(os.environ, DATABASE_URL=f"sqlite:{db}")
    r = subprocess.run([str(REPO / "bin" / "mlog"), "run", "test_n781v1.mlog"],
                       capture_output=True, text=True, timeout=120, env=env, cwd=REPO)
    out = r.stdout + r.stderr
    assert "Карточка прогноза #4" in out, f"фикстура не дошла до карточек: {out[-400:]}"
    return out


class TestLiveFixture:
    """Живой прогон OSPFCardLine на реальном сегменте osp.mlog (мок свежести)."""

    def test_eventful_question_gets_freshness_line(self):
        """КРИТЕРИЙ НАРЯДА: карточка по вопросу без вневременных маркеров
        содержит «Данные на:» с временем самой свежей записи и возрастом."""
        out = _run_fixture()
        assert "Данные на: 2026-11-28 22:15 (возраст 6 ч)" in out, \
            "строка свежести с временем и возрастом не появилась"

    def test_atemporal_question_has_no_freshness_line(self):
        """Вневременной вопрос (OSPSkipLiveSearch) — строки свежести нет."""
        out = _run_fixture()
        block = out.split("-----")[1]  # вторая карточка — «как устроен…»
        assert "Данные на:" not in block, \
            f"вневременная карточка несёт строку свежести: {block}"

    def test_unavailable_and_empty_cache_named_honestly(self):
        """Недоступность и пустой кэш названы честно, возраст -1 не показан."""
        out = _run_fixture()
        assert "Данные на: недоступно (свежесть не оценена)" in out
        assert "Данные на: нет записей по теме" in out
        assert "(возраст -1 ч)" not in out

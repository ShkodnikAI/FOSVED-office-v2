#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#782 KK-1.2 (P2): причины провалов — в карточку /kk.

Гварды (структурные, по образцу test_n684_kk_card.py; поведенческая проверка —
mlog-тест батареи «n782: причины провалов 24ч», реальный путь):
- формат наряда «отдел — причина» по каждому провалу 24 ч: строки строятся
  KKDeptName(dept) + « — …» — три класса причин: note (форма ответа),
  kk_rej_flat за оба UTC-дня окна (валидатор), спорные исходы (evidence_quote);
- секция карточки: KKStatsSvg рисует «ПРОВАЛЫ (24ч) — причины» ТОЛЬКО при
  непустых причинах (чистая ночь — карточка без шума) и перед подвалом
  (строка брифа остаётся последней);
- запрет второй реализации подсчёта (аудитор 07.11): KKFailReasonLines24h
  не считает провалы заново — только причины уже посчитанных (числа — из
  kk_rej_flat/note-строк, счётчики 24ч остаются в KKStats24h);
- бриф не тронут: формат строки сводки (KKLine24hCore) без причин —
  подробности в /kk (критерий приёмки наряда).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('OWNER_TELEGRAM_ID', '12345')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-test-db-n782kk')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')
os.environ.setdefault('CRON_SECRET', 'cron-test-secret')

from pathlib import Path  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
KK = (REPO_ROOT / "dept" / "kk_training.mlog").read_text(encoding="utf-8")


def _pattern_src(name: str) -> str:
    """Текст паттерна NAME — до следующего 'pattern ' на границе строки."""
    start = KK.index(f"pattern {name}")
    nxt = KK.find("\npattern ", start + 1)
    return KK[start:nxt if nxt != -1 else len(KK)]


class TestNaryadFormat:
    def test_reason_lines_use_naryad_format(self):
        # формат наряда: «отдел — причина» — префикс отдела в каждой строке
        src = _pattern_src("KKFailReasonLines24h")
        assert '" — форма ответа: "' in src
        assert '" — валидатор отклонил "' in src
        assert '" — спорный исход: "' in src
        for frag in ('KKDeptName(f_dept) + " — форма ответа: "',
                     'KKDeptName(dept) + " — валидатор отклонил "',
                     'KKDeptName(d_dept) + " — спорный исход: "'):
            assert frag in src, frag

    def test_three_reason_sources_of_naryad(self):
        # источники причин наряда: note (kk_answers), kk_rej_flat (оба
        # UTC-дня окна — сегодня + вчера), evidence_quote (спорные)
        src = _pattern_src("KKFailReasonLines24h")
        assert "trim(a.note) != ''" in src
        assert 'kv_get("kk_rej_flat:" + dept + ":" + KKDayUtc())' in src
        assert 'kv_get("kk_rej_flat:" + dept + ":" + KKDayPrevUtc())' in src
        assert "o.evidence_quote AS why" in src
        # kk_outcomes без id — rowid (не o.id: SQL падал бы на проде)
        assert "ORDER BY o.rowid DESC" in src

    def test_no_second_count_implementation(self):
        # запрет аудитора 07.11: KKStats24h — единственный счётчик 24ч;
        # здесь причинные строки не пересчитывают провалы из kk_answers
        # заново (нет COUNT(*)/SUM по окну — только выборка причин)
        src = _pattern_src("KKFailReasonLines24h")
        assert "COUNT(*)" not in src
        assert "SUM(" not in src


class TestCardSection:
    def test_card_renders_reasons_section(self):
        svg = _pattern_src("KKStatsSvg")
        assert "ПРОВАЛЫ (24ч) — причины" in svg
        assert "KKFailReasonLines24h()" in svg
        # секция — до подвала со строкой брифа (бриф остаётся последним)
        i_rsec = svg.index("ПРОВАЛЫ (24ч) — причины")
        i_foot = svg.index("// Подвал — строка брифа дословно")
        assert i_rsec < i_foot
        # сборка SVG включает rsec между рядами отделов и подвалом
        assert "body + rsec + footer" in svg

    def test_section_gated_on_nonempty_reasons(self):
        # чистая ночь — секции нет: гвард «()»/пусто перед отрисовкой
        svg = _pattern_src("KKStatsSvg")
        gate = ('if ct_eq(to_string(reasons), "()") == false '
                'and ct_eq(trim(to_string(reasons)), "") == false then {')
        assert gate in svg

    def test_prev_day_helper_exists(self):
        # окно 24 ч накрывает два UTC-дня — чтение вчерашнего накопителя
        assert "pattern KKDayPrevUtc()" in KK
        prev = _pattern_src("KKDayPrevUtc")
        assert "date('now', '-1 day')" in prev


class TestBriefUntouched:
    def test_brief_line_format_unchanged(self):
        # критерий наряда: бриф остаётся кратким (количества) — причины
        # не добавляются в KKLine24hCore
        core = _pattern_src("KKLine24hCore")
        assert "KKFailReasonLines24h" not in core
        assert "форма ответа" not in core

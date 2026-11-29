#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#786: сбой одной записи outbox не роняет ночные слоты; sent_at — только фактом отправки.

Наряд #786 (пилот OCR 26.11, находки F1/F3):
A.1 Гварды колл-сайтов OutboxPut (app.mlog fo027; scheduler :944 catch-up
    stop, :1084 итог тика) — сбой записи не прерывает NightSlot/NightTickSlot;
    при сбое AuditLog("outbox_put_fail", …), слот продолжается.
A.2 Гвард INSERT внутри OutboxPut — транзиентный write-lock не роняет паттерн;
    честный возврат "failed: insert" расширяет контракт "queued"/"replaced".
A.3 Пометка sent_at ТОЛЬКО по строкам выборки (:600) — цикл по одному id,
    параметризованный UPDATE. Строка, вставленная после выборки (гонка с
    proxy/lz_github.py:858, Flask-поток deliver="outbox"), НЕ помечается
    без отправки — потеря без следа невозможна.
A.4 Эта фикстура — сценарии env N786_SCENARIO: fail (мутация INSERT
    триггером RAISE на source='night-tick') | race | reg. Генератор
    scripts/n786_fixture.py вырезает сегменты из актуального scheduler.mlog.

Мутационная проверка: на blanket-UPDATE (старый код) race-сценарий красный
(race-probe получает sent_at без отправки); на гвардах F1 (старый код)
fail-сценарий умирает до возврата зонда.
"""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

os.environ.setdefault("OWNER_TELEGRAM_ID", "12345")
os.environ.setdefault("ZAI_API_KEY", "fake-key")
os.environ.setdefault("API_SECRET", "test-secret-123")

SCHED = (REPO / "dept" / "scheduler.mlog").read_text(encoding="utf-8")
APP = (REPO / "app.mlog").read_text(encoding="utf-8")


def _segment(src: str, decl: str) -> str:
    start = src.index(decl)
    rest = src[start + len(decl):]
    nxt = rest.find("\npattern ")
    return (decl + rest[:nxt]) if nxt != -1 else (decl + rest)


PUT_SEG = _segment(SCHED, "pattern OutboxPut(")
FLUSH_SEG = _segment(SCHED, "pattern OutboxFlush(")


# ─────────────── статические гварды ───────────────

def test_a1_call_site_guards_present():
    """НАРЯД A.1: все три колл-сайта под гвардом + аудит при сбое."""
    assert 'let opr1084 = try OutboxPut("night-tick", report)' in SCHED
    assert 'if opr1084.ok == false' in SCHED
    assert 'let opr944 = try OutboxPut("night-tick", msg)' in SCHED
    assert 'let opr1855 = try OutboxPut("fo027"' in APP
    assert 'if opr1855.ok == false' in APP
    # аудит сбоя — на каждом слое, best-effort под TryVal (#569 A.4)
    assert SCHED.count('"outbox_put_fail"') >= 2
    assert '"outbox_put_fail"' in APP


def test_a2_insert_guard_and_honest_contract():
    """НАРЯД A.2: INSERT под гвардом; честный "failed: insert" расширяет
    контракт "queued"/"replaced"; колл-сайты возврат игнорируют."""
    assert 'let ins = try db_execute("INSERT INTO owner_outbox' in PUT_SEG
    assert '"failed: insert"' in PUT_SEG
    # контракт №550 не тронут
    assert '"queued"' in PUT_SEG and '"replaced"' in PUT_SEG
    # дедуп и CREATE TABLE — как были (TryVal)
    assert "CREATE TABLE IF NOT EXISTS owner_outbox" in PUT_SEG


def test_a3_marking_by_id_no_blanket():
    """НАРЯД A.3: blanket-UPDATE нет; обе ветки помечают только выборку —
    параметризованный UPDATE по одному id (IN-строка = SQL_DYNAMIC, Category A)."""
    assert "UPDATE owner_outbox SET sent_at = datetime('now') WHERE sent_at IS NULL\"" not in SCHED
    assert 'UPDATE owner_outbox SET sent_at = datetime(\'now\') WHERE sent_at IS NULL AND id = ?1' in FLUSH_SEG
    assert FLUSH_SEG.count("each mrow") == 2, "обе ветки выгрузки (обычная и capped)"


# ─────────────── живой прогон фикстуры ───────────────

def _run_fixture(scenario: str, dbname: str):
    """Генерация фикстуры из актуального scheduler.mlog + mlog run."""
    subprocess.run([sys.executable, str(REPO / "scripts" / "n786_fixture.py"),
                    str(REPO / "test_n786v1.mlog")], check=True, cwd=REPO)
    db = Path(f"/tmp/n786/{dbname}")
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists():
        db.unlink()
    env = dict(os.environ, N786_SCENARIO=scenario,
               DATABASE_URL=f"sqlite:{db}", OWNER_TELEGRAM_ID="12345")
    r = subprocess.run([str(REPO / "bin" / "mlog"), "run", "test_n786v1.mlog"],
                       capture_output=True, text=True, timeout=300, env=env, cwd=REPO)
    assert "flush=[" in (r.stdout + r.stderr), \
        f"фикстура не дошла до выгрузки: {r.stdout[-400:]} {r.stderr[-400:]}"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


class TestLiveFixture:
    """Живые прогоны сегментов scheduler.mlog (мутация INSERT / гонка / регрессия)."""

    def test_fail_insert_slot_survives(self):
        """НАРЯД A.4-fail: INSERT ночной записи падает (мутация-триггер) —
        зонд возвращает отчёт (слот живёт), в аудите outbox_put_fail,
        строка night-tick НЕ вставлена; ДРУГАЯ запись ночи ставится и
        доставляется выгрузкой."""
        conn = _run_fixture("fail", "t_fail.db")
        # слот живёт: зонд дошёл до возврата (probe=[ночной тик…])
        calls = conn.execute("SELECT text FROM tg_calls WHERE kind='tg'").fetchall()
        assert calls, "ночной отчёт не доставлен"
        assert any("Учёт по ключам" in c["text"] for c in calls), \
            "выжившая запись ночи не дошла до доставки"
        # сбой зафиксирован в аудите (слой A.2), без крэша
        fails = conn.execute(
            "SELECT details FROM audit_log WHERE action='outbox_put_fail'").fetchall()
        assert fails, "outbox_put_fail отсутствует в аудите"
        assert any(f["details"].startswith("night-tick") for f in fails)
        # сбойная строка не вставлена — следа нет
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM owner_outbox WHERE source='night-tick'").fetchone()["c"]
        assert cnt == 0, f"мутация вставила night-tick: {cnt}"
        # выжившая запись помечена фактом отправки
        sent = conn.execute(
            "SELECT sent_at FROM owner_outbox WHERE source='usage-by-key'").fetchone()
        assert sent and sent["sent_at"], "usage-by-key не помечена после доставки"

    def test_race_row_inserted_after_select_not_marked(self):
        """НАРЯД A.4-race: строка, вставленная МЕЖДУ выборкой и пометкой
        (модель lz_github.py:858), НЕ получает sent_at — потеря без следа
        невозможна. На blanket-UPDATE (мутация) — красный: строка помечена."""
        conn = _run_fixture("race", "t_race.db")
        for src in ("SourceA", "SourceB"):
            row = conn.execute(
                "SELECT sent_at FROM owner_outbox WHERE source=?", (src,)).fetchone()
            assert row and row["sent_at"], f"{src} не помечена после отправки"
        race = conn.execute(
            "SELECT sent_at FROM owner_outbox WHERE source='race-probe'").fetchone()
        assert race is not None, "строка-гонка не вставлена заглушкой транспорта"
        assert race["sent_at"] is None, \
            "строка, вставленная после выборки, помечена sent_at без отправки (гонка F3)"
        # доставка выборки состоялась
        calls = conn.execute("SELECT COUNT(*) AS c FROM tg_calls WHERE kind='tg'").fetchone()["c"]
        assert calls >= 1

    def test_reg_basic_delivery_untouched(self):
        """НАРЯД A.4-reg: обычная выгрузка не тронута — 3 строки → одно
        сообщение, все строки помечены, аудит owner_outbox_flush на месте."""
        conn = _run_fixture("reg", "t_reg.db")
        unsent = conn.execute(
            "SELECT COUNT(*) AS c FROM owner_outbox WHERE source IN ('S1','S2','S3') "
            "AND sent_at IS NULL").fetchone()["c"]
        assert unsent == 0, f"не помечено: {unsent}"
        calls = conn.execute(
            "SELECT COUNT(*) AS c FROM tg_calls WHERE kind='tg'").fetchone()["c"]
        assert calls == 1, f"ожидалось 1 сообщение, вышло {calls}"
        flushed = conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action='owner_outbox_flush'").fetchone()["c"]
        assert flushed == 1, "аудит выгрузки отсутствует"

"""Гвард наряда №318: LZ→OSP мост — POST /osp/analyze.

Роут обещан LZ Native v2.0 (dept/lz.mlog:129,288), ранее не существовал:
обе стороны глотали 404 через TryVal, OSP-обогащение молча отсутствовало.

Контракт (доказан пробой scripts/probe318qp.{mlog,sh} на живом 0.21):
- auth — secret в query, hash-compare по конвенции /schedules/create (№327);
- вызывающая сторона энкодит секрет replace('+'→%2B, ' '→%20): 0.21 декодирует
  query ('+'→пробел, url_decode_fallback), прокси перекодирует request.args —
  сырому '+' через цепочку mlang→прокси→mlog не выжить (raw+'=403, %2B=200);
- query="ping" — проба живости без LLM-расхода;
- fire-and-forget: таймаут 5.0 на вызывающей стороне, доставка — TG владельцу.
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "app.mlog").read_text(encoding="utf-8")
LZ = (REPO_ROOT / "dept" / "lz.mlog").read_text(encoding="utf-8")

ROUTE_DECL = 'route "/osp/analyze" method=POST'


def _route_block() -> str:
    start = APP.index(ROUTE_DECL)
    # блок до следующего объявления роута
    next_route = APP.index("\n  route ", start + len(ROUTE_DECL))
    return APP[start:next_route]


def test_route_exists_exactly_once():
    assert APP.count(ROUTE_DECL) == 1, "роут /osp/analyze должен быть ровно один"


def test_auth_is_query_secret_hash_compare():
    block = _route_block()
    # #546 A.1 (рецепт Metalogos-#1317): предварительный redact("hash_only") —
    # требование taint-валидатора (untrusted query_param не решает 'if' без
    # one-way-redact, Wave 15); "hash_only" (в отличие от "all") не маскирует
    # токен-подобные значения — класс 403/401 #536 (gh#1317, проба на 0.32.0).
    assert 'redact(query_param("secret"), "hash_only")' in block, \
        "one-way-redact query_param перед решением if (hash_only — gh#1317)"
    assert 'redact(query_param("secret"), "all")' not in block, \
        "redact(...,\"all\") маскирует токен-подобные секреты — запрет #546"
    # #546 A.1: сравнение — единый SecretMatches (двойной фингерпринт с ОБЕИХ
    # сторон). Исторический запрет двойного хэша снят нарядом #546: redact
    # hash_only на 0.32.0 детерминирован, обёртка симметрична — обе формы
    # (raw и hash-form) проходят; живая проба 17/17 в test_secret_compare_serve.py.
    assert 'SecretMatches(secret, "CRON_SECRET") == false' in block, \
        "№546: сравнение секрета через единый SecretMatches"
    assert 'if cron_secret == ""' not in block, \
        "пустой env проверяется внутри SecretMatches (false → 403, fail-closed)"


def test_ping_probe_present_no_llm():
    block = _route_block()
    assert '"ping"' in block, "ping-проба обязательна (проверка живости без LLM)"
    assert '"200 osp-analyze: ok"' in block


def test_route_dispatches_handle_osp_and_tg():
    block = _route_block()
    assert "HandleOSP(" in block, "анализ должен идти через HandleOSP"
    # #401: доставка владельцу — через SendReport (архив Mini App + превью в TG);
    # прямая отправка полным текстом теряла отчёт >4096 символов.
    assert 'SendReport(reply, "osp"' in block, "результат доставляется владельцу через SendReport"
    assert "InitDB()" in block, "AuditLog/RecordAssistantMessage требуют контур БД"


def test_lz_bridge_has_exactly_two_sites():
    # naryad-355: роут /osp/analyze — нативный serve (:10001), не Flask (:4000);
    # прежний адрес :4000/osp/analyze был 404 на каждый вызов
    # #446 A.2 (2026-10-02): третий легитимный сайт — LZInflectionDetect
    # (инфлекшн-алерт, решение владельца: построить через живой /osp/analyze)
    # #784 ст.4b-1: отправители зовут внутренний шов /int/osp-analyze
    # (без секрета — он в mlog-слой не ходит вовсе)
    assert LZ.count("127.0.0.1:10001/int/osp-analyze") == 3, \
        "мост LZ→OSP: ровно 3 вызывающих сайта шва /int/ (гейт + HandleLZ + inflection-alert)"
    assert LZ.count("127.0.0.1:4000/osp/analyze") == 0, \
        "мёртвый Flask-адрес должен исчезнуть полностью"
    assert LZ.count("?secret=") == 0, \
        "секрет в URL больше не допустим (ценз SECRET_EGRESS, ст.4b-1)"


def test_lz_bridge_sends_one_way_hash_not_secret():
    # #784 ст.4b-1: секрет НЕ ходит через mlog-слой вовсе (hash-only тоже не
    # чистит сетевые каналы — probe_ua2 и живой ценз ревизии 1); отправители
    # не несут секрета, шов /int/ без auth и недостижим снаружи
    assert LZ.count('env("CRON_SECRET")') == 0, \
        "env-секрет в мосте LZ→OSP больше не допустим (ст.4b-1)"
    for tail in LZ.split("127.0.0.1:10001/int/osp-analyze")[1:]:
        chunk = tail[:600]
        assert '"application/json", 5.0))' in chunk, \
            "короткий таймаут 5.0 обязателен (fire-and-forget, UX интерактива)"


def test_lz_bridge_body_carries_no_secret():
    # #784 ст.4b-1: тело вызова не несёт секрета вовсе (в mlog-слой не ходит)
    for tail in LZ.split("127.0.0.1:10001/int/osp-analyze")[1:]:
        chunk = tail[:400]
        assert "secret" not in chunk.split("json_encode")[1].split("}")[0], \
            "тело вызова не должно нести секрет (private-egress аудит)"

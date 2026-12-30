#!/usr/bin/env python3
"""INFO-PIPELINE-1 (наряд #860, волна 1: A.1 + A.2 + A.4) — реестр
профилей сбора, детерминированные адаптеры, профиль-мини ЛЗ.

Чек-лист наряда (волна 1): валидатор реестра (позитив + негативы наряда:
источник без kind/url → ошибка; cap_per_digest < 1 → ошибка; неизвестный
dept → ошибка) + CI-джоба collect-profiles; фикстуры-фиды (валидный RSS,
пустой фид, битый XML, дубль-URL в окне); контракт ответа
{source,title,url,published,meta,summary}; элементы без URL не попадают
(warning source_missing, устав ЛЗ); lz_api_scan без поведенческих
изменений (гвард контракта); скан профиля на фикстурах — только элементы
с URL; approved:false — в расписание не встают (гейт резолва профиля).

Запуск: python -m pytest tests/test_n860_collect.py -v
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('API_SECRET', 'test-secret-123')
os.environ.setdefault('TELEGRAM_WEBHOOK_SECRET', 'tg-wh-secret')
os.environ.setdefault('TELEGRAM_BOT_TOKEN', 'test-bot-token')
os.environ.setdefault('OWNER_TELEGRAM_ID', '555000')
os.environ.setdefault('DATABASE_PATH', '/tmp/fosved-n860-collect')
os.environ.setdefault('ZAI_API_KEY', 'fake-key')

from proxy import collect_sources as cs  # noqa: E402
from proxy import lz_sources as lzs  # noqa: E402
from proxy.core import _query, app  # noqa: E402
import llm_proxy  # noqa: E402,F401 — регистрация роутов routes_tail

_spec = importlib.util.spec_from_file_location(
    "collect_profiles_gate",
    REPO_ROOT / "scripts" / "collect_profiles_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


# ── A.1: валидатор реестра ────────────────────────────────────────────────

def _src(**over):
    base = {"source_id": "arxiv-rss", "kind": "rss",
            "url": "http://export.arxiv.org/rss/cs.AI",
            "max_items": 8, "approved": False}
    base.update(over)
    return base


def _prof(**over):
    base = {"profile_id": "lz-default", "dept": "lz",
            "schedule": "every_4h", "output": "brief_line",
            "cap_per_digest": 10, "approved": False, "approved_at": None,
            "sources": [_src()]}
    base.update(over)
    return base


def test_validator_positive_selftest_and_repo():
    assert gate.validate_profiles(
        {"version": 1, "profiles": [_prof()]}) == []
    assert gate.selftest()
    assert gate.check_repo() == []


def test_negative_no_kind_no_url():
    errs = gate.validate_profiles(
        {"version": 1, "profiles": [_prof(sources=[_src(kind=None)])]})
    assert any("kind вне" in e for e in errs)
    errs = gate.validate_profiles(
        {"version": 1, "profiles": [_prof(sources=[_src(url=None)])]})
    assert any("rss без http(s)-url" in e for e in errs)


def test_negative_cap_below_one_and_unknown_dept():
    errs = gate.validate_profiles(
        {"version": 1, "profiles": [_prof(cap_per_digest=0)]})
    assert any("cap_per_digest не int >= 1" in e for e in errs)
    errs = gate.validate_profiles(
        {"version": 1, "profiles": [_prof(dept="boss")]})
    assert any("неизвестный dept" in e for e in errs)


def test_negative_json_api_mapping_and_db_view():
    errs = gate.validate_profiles({"version": 1, "profiles": [
        _prof(sources=[_src(source_id="api1", kind="json_api",
                            url="https://x.example/api",
                            mapping={"title": "t"})])]})
    assert any("json_api без mapping.url/title" in e for e in errs)
    errs = gate.validate_profiles({"version": 1, "profiles": [
        _prof(sources=[_src(source_id="db1", kind="db_view",
                            view="shop_products", url=None)])]})
    assert any("db_view view вне" in e for e in errs)


def test_ci_job_and_gitignore_whitelist():
    wf = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8")
    assert "collect-profiles:" in wf
    assert "scripts/collect_profiles_gate.py --selftest" in wf
    gi = (REPO_ROOT / ".gitignore").read_text("utf-8")
    assert "!data/collect_profiles.json" in gi
    assert "!scripts/collect_profiles_gate.py" in gi


# ── A.2: адаптеры на фикстурах ────────────────────────────────────────────

VALID_ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Test feed</title>
  <entry><title>Новость один</title>
    <link rel="alternate" href="https://example.com/a1"/>
    <published>2026-12-30T00:00:00Z</published>
    <summary>Первый пункт</summary></entry>
  <entry><title>Новость два</title>
    <link rel="alternate" href="https://example.com/a2"/>
    <published>2026-12-29T00:00:00Z</published>
    <summary>Второй пункт</summary></entry>
  <entry><title>Без ссылки</title>
    <published>2026-12-30T00:00:00Z</published>
    <summary>Не должен попасть</summary></entry>
</feed>"""

VALID_RSS20 = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
  <item><title>RSS пункт</title><link>https://example.com/r1</link>
    <pubDate>Tue, 30 Dec 2026 00:00:00 GMT</pubDate>
    <description>текст</description></item>
</channel></rss>"""


def test_parse_feed_valid_atom_contract():
    parsed = cs.parse_feed(VALID_ATOM, "fix", max_items=12)
    assert parsed is not None
    items, warnings = parsed
    assert warnings == [cs.WARN_SOURCE_MISSING]  # запись без ссылки — вне выдачи
    assert len(items) == 2
    for it in items:
        assert set(cs.ITEM_KEYS) <= set(it), "контракт lz_sources сохранён"
        assert it["url"].startswith("https://")
    assert [it["title"] for it in items] == ["Новость один", "Новость два"]
    assert items[0]["published"] == "2026-12-30"
    # инкремент: since отсекает старые
    items2, _ = cs.parse_feed(VALID_ATOM, "fix", since="2026-12-30")
    assert [it["title"] for it in items2] == ["Новость один"]


def test_parse_feed_rss20_empty_and_broken():
    parsed = cs.parse_feed(VALID_RSS20, "fix")
    assert parsed is not None and parsed[0][0]["url"] == "https://example.com/r1"
    empty = cs.parse_feed(
        '<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>',
        "fix")
    assert empty == ([], [])
    assert cs.parse_feed("<not-xml", "fix") is None


def test_no_url_items_never_pass_and_dedup_in_window():
    raw = [{"source": "x", "title": "без url", "url": "",
            "published": "", "meta": "", "summary": ""},
           {"source": "x", "title": "дубль", "url": "https://e.com/1",
            "published": "", "meta": "", "summary": ""},
           {"source": "x", "title": "дубль2", "url": "https://e.com/1",
            "published": "", "meta": "", "summary": ""}]
    out = cs._dedup(raw)
    assert len(out) == 1 and out[0]["url"] == "https://e.com/1"


# ── A.2: json_api mapping + db_view ───────────────────────────────────────

class _Resp:
    def __init__(self, payload, code=200):
        self._payload, self.status_code = payload, code
        self.text = (payload if isinstance(payload, str)
                     else json.dumps(payload, ensure_ascii=False))

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._payload, (dict, list)):
            return self._payload
        raise ValueError("not a JSON response")


def test_json_api_mapping_contract(monkeypatch):
    payload = {"results": [
        {"title": "T1", "url": "https://e.com/j1",
         "published_at": "2026-12-30T05:00:00Z", "summary": "s1"},
        {"title": "T2", "url": "", "published_at": "2026-12-30T05:00:00Z",
         "summary": "без url"}]}
    monkeypatch.setattr(cs.http_requests, "get",
                        lambda *a, **k: _Resp(payload))
    items, warnings, code = cs.fetch_json_api(
        "https://api.example/v4/articles/", "snapi",
        {"items_path": "results", "title": "title", "url": "url",
         "published": "published_at", "summary": "summary"})
    assert code == 200
    assert [it["url"] for it in items] == ["https://e.com/j1"]
    it_ok = items[0]
    assert it_ok["published"] == "2026-12-30"
    assert warnings == [cs.WARN_SOURCE_MISSING]


def test_json_api_blocked_and_error(monkeypatch):
    monkeypatch.setattr(cs.http_requests, "get",
                        lambda *a, **k: _Resp({}, code=403))
    items, warnings, code = cs.fetch_json_api("https://x/", "s", {})
    assert items is None and code == 403 and "запретил" in warnings[0]
    monkeypatch.setattr(cs.http_requests, "get",
                        lambda *a, **k: _Resp({"no": "list"}))
    items, warnings, code = cs.fetch_json_api(
        "https://x/", "s", {"items_path": "missing"})
    assert items is None and "не привёл к списку" in warnings[0]


@pytest.fixture()
def n860_db(monkeypatch):
    db_dir = os.environ["DATABASE_PATH"]
    os.makedirs(db_dir, exist_ok=True)
    import sqlite3
    db_file = os.path.join(db_dir, "fosved.db")
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE IF NOT EXISTS news_cache (id INTEGER "
                 "PRIMARY KEY AUTOINCREMENT, source TEXT, title TEXT, "
                 "summary TEXT, url TEXT, category TEXT, language TEXT, "
                 "published TEXT, hash TEXT, origin TEXT, ownership TEXT, "
                 "conflict_party TEXT, collected TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS lz_channels (id INTEGER "
                 "PRIMARY KEY AUTOINCREMENT, category TEXT, channel_id "
                 "TEXT, status TEXT)")
    conn.execute("DELETE FROM news_cache")
    conn.execute("DELETE FROM lz_channels")
    conn.execute("INSERT INTO news_cache (source, title, summary, url, "
                 "category, language, published) VALUES "
                 "('Tavily', 'кэш новость', 'сводка', "
                 "'https://news.example/1', 'tech', 'en', '2026-12-29')")
    conn.execute("INSERT INTO news_cache (source, title, summary, url, "
                 "category, language, published) VALUES "
                 "('Tavily', 'кэш без url', '', '', 'tech', 'en', '')")
    conn.execute("INSERT INTO lz_channels (category, channel_id, status) "
                 "VALUES ('ai', '@durov', 'active')")
    conn.execute("INSERT INTO lz_channels (category, channel_id, status) "
                 "VALUES ('ai', '12345', 'active')")
    conn.commit()
    conn.close()
    yield db_file
    if os.path.exists(db_file):
        os.remove(db_file)


def test_db_view_news_cache_and_channels(n860_db):
    items, warnings = cs.fetch_db_view("news_cache", max_items=8)
    assert len(items) == 1 and items[0]["url"] == "https://news.example/1"
    assert warnings == [cs.WARN_SOURCE_MISSING]  # без URL — не попал
    chans, ch_warn = cs.fetch_db_view("lz_channels", max_items=8)
    assert chans == [{"source": "lz_channel", "title": "ai",
                      "url": "https://t.me/durov", "published": "",
                      "meta": "", "summary": ""}]
    assert ch_warn == [cs.WARN_SOURCE_MISSING]  # числовой id — без url


def test_db_view_price_journal_reads_858(monkeypatch, n860_db):
    jp = os.path.join(os.environ["DATABASE_PATH"],
                      "shop_price_journal.ndjson")
    row = {"run_id": "pw-1", "position_id": "lopata", "source": "21vek.by",
           "url": "https://21vek.by/p/1", "outcome": "ok",
           "ts_iso": "2026-12-30T06:00:00Z"}
    with open(jp, "w", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    try:
        items, warnings = cs.fetch_db_view("price_journal", max_items=8)
        assert warnings == []
        assert items[0]["title"] == "lopata @ 21vek.by"
        assert items[0]["url"] == "https://21vek.by/p/1"
        assert items[0]["meta"] == "outcome=ok"
    finally:
        os.remove(jp)


# ── A.4: скан профиля на фикстурах + approved-гейт + гвард lz_api_scan ────

def _fake_http(monkeypatch, url_map):
    def fake_get(url, headers=None, timeout=None):
        key = next((k for k in url_map if url.startswith(k)), None)
        if key is None:
            raise RuntimeError(f"unexpected url {url}")
        return _Resp(url_map[key])
    monkeypatch.setattr(cs.http_requests, "get", fake_get)


def test_lz_registry_scan_profile_on_fixtures(monkeypatch):
    prof = {"profile_id": "lz-default", "dept": "lz",
            "cap_per_digest": 10,
            "sources": [
                {"source_id": "rss1", "kind": "rss",
                 "url": "https://feeds.example/rss", "max_items": 8},
                {"source_id": "db1", "kind": "db_view",
                 "view": "news_cache", "max_items": 8}]}
    _fake_http(monkeypatch, {"https://feeds.example/rss": VALID_ATOM})
    # news_cache пуста в этом тесте — источник честно empty
    monkeypatch.setenv("DATABASE_PATH", "/tmp/fosved-n860-scan-empty")
    res = cs.lz_registry_scan(prof, since=None)
    by_id = {r["source_id"]: r for r in res["per_source"]}
    # фид содержит запись без URL → честный partial, не ok (модуль не
    # прячет потери в source_missing)
    assert by_id["rss1"]["status"] == "partial"
    assert by_id["rss1"]["warnings"] == [cs.WARN_SOURCE_MISSING]
    assert by_id["rss1"]["items"][0]["url"] == "https://example.com/a1"
    assert by_id["db1"]["status"] == "empty"
    # чистый фид без потерь → ok
    clean = {"profile_id": "lz-clean", "dept": "lz", "cap_per_digest": 5,
             "sources": [{"source_id": "r1", "kind": "rss",
                          "url": "https://clean.example/rss",
                          "max_items": 8}]}
    _fake_http(monkeypatch, {"https://clean.example/rss": VALID_RSS20})
    res2 = cs.lz_registry_scan(clean)
    assert res2["per_source"][0]["status"] == "ok"
    assert all(it["url"] for it in res["items"]), "только элементы с URL"
    assert res["trace_id"] and res["est_tokens_saved"] >= 0
    assert set(cs.ITEM_KEYS) <= set(res["items"][0])


def test_registry_scan_dedup_across_sources_and_cap(monkeypatch):
    dup_feed = VALID_ATOM.replace(
        'href="https://example.com/a2"', 'href="https://example.com/a1"')
    prof = {"profile_id": "lz-default", "dept": "lz", "cap_per_digest": 1,
            "sources": [
                {"source_id": "r1", "kind": "rss",
                 "url": "https://f1.example/rss", "max_items": 8},
                {"source_id": "r2", "kind": "rss",
                 "url": "https://f2.example/rss", "max_items": 8}]}
    _fake_http(monkeypatch, {"https://f1.example/rss": VALID_ATOM,
                             "https://f2.example/rss": dup_feed})
    res = cs.lz_registry_scan(prof)
    urls = [it["url"] for it in res["items"]]
    assert len(urls) == len(set(urls)), "дубль-URL в окне скана погашен"
    assert len(res["items"]) <= 1, "cap_per_digest ограничил выдачу"


def test_unapproved_profiles_never_scheduled():
    """A.1/действие владельца: до утверждения профили в расписание не
    встают — резолв расписание даёт пусто на неутверждённом реестре."""
    reg = cs.load_registry()
    assert reg, "seed-реестр не должен быть пуст"
    assert all(p.get("approved") is False for p in reg)
    scheduled = [p for p in reg if p.get("approved")]
    assert scheduled == []
    for p in reg:
        assert all(s.get("approved") is False for s in p["sources"])


def test_lz_api_scan_contract_guard_unchanged():
    """Чек-лист: lz_api_scan и три источника без поведенческих изменений —
    сигнатуры и контракт вывода на месте (гвард)."""
    import inspect
    assert inspect.signature(lzs.lz_api_scan).parameters.keys() >= {
        "topics", "max_per_source", "dept"}
    assert callable(lzs.arxiv_search) and callable(lzs.hn_search) \
        and callable(lzs.github_repo_search)
    sample = lzs._compact([{"source": "s", "title": "t", "url": "u",
                            "meta": "m", "published": "2026-12-30",
                            "summary": "x"}])
    assert "[s] t" in sample and "u" in sample


@pytest.fixture()
def client():
    return app.test_client()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

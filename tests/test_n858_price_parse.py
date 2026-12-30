#!/usr/bin/env python3
"""SUPPLY-PRICE-1 (наряд #858, A.2) — детерминированный разбор цен (АСС-3.1).

Фикстуры-страницы по чек-листу наряда: JSON-LD; itemprop (content и текст);
не разобрано; фасовка без парса. Форматы фасовки — набор АСС-3.1 («25 кг»,
«25кг», «25 kg», «5 л», «2,5 м²», «2.5 м2», «мешок 25 кг», «шт»).
Модели ИИ не используются — чистый regex + float.

Запуск: python -m pytest tests/test_n858_price_parse.py -v
"""
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from proxy.shop_price_parse import (  # noqa: E402
    parse_pack,
    parse_page,
    parse_page_price,
    price_per_unit,
)

PAGE_JSON_LD = """<!doctype html><html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Смесь М-200",
 "offers":{"@type":"Offer","price":"12,50","priceCurrency":"BYN"}}
</script></head>
<body><h1>Смесь для бетонных работ М-200, 25 кг</h1>
<ul class="chars"><li>Вес: 25 кг</li></ul></body></html>"""

PAGE_JSON_LD_OFFERS_LIST = """<html><body>
<script type="application/ld+json">
[{"@type":"Product","offers":[{"@type":"Offer","price":15.9}]}]
</script><h1>Цемент ПЦ 500, 25 кг</h1></body></html>"""

PAGE_ITEMPROP_CONTENT = """<html><body>
<div itemscope><span itemprop="price" content="1 250,50">1250,50 р.</span>
<h1>Насос дренажный, 2 шт</h1></div></body></html>"""

PAGE_ITEMPROP_TEXT = """<html><body>
<span itemprop="price">999</span><h1>Шпатель, 3 шт</h1></body></html>"""

PAGE_UNPARSED = """<html><body><h1>Смесь М-200, 25 кг</h1>
<p>Цена по запросу</p></body></html>"""

PAGE_PRICE_NO_PACK = """<html><body>
<script type="application/ld+json">
{"@type":"Product","offers":{"price":"12,50"}}
</script><h1>Смесь М-200 (фасовка не указана)</h1>
<ul class="chars"><li>Цвет: серый</li></ul></body></html>"""


# ── цена ─────────────────────────────────────────────────────────────────

def test_price_json_ld_product_offers():
    r = parse_page_price(PAGE_JSON_LD)
    assert r["ok"] and r["how"] == "json_ld"
    assert r["price_byn"] == pytest.approx(12.50)
    assert r["reason"] == ""


def test_price_json_ld_offers_list_and_number():
    r = parse_page_price(PAGE_JSON_LD_OFFERS_LIST)
    assert r["ok"] and r["how"] == "json_ld"
    assert r["price_byn"] == pytest.approx(15.9)


def test_price_itemprop_content_with_spaces_and_comma():
    r = parse_page_price(PAGE_ITEMPROP_CONTENT)
    assert r["ok"] and r["how"] == "itemprop"
    assert r["price_byn"] == pytest.approx(1250.50)


def test_price_itemprop_text_element():
    r = parse_page_price(PAGE_ITEMPROP_TEXT)
    assert r["ok"] and r["how"] == "itemprop"
    assert r["price_byn"] == pytest.approx(999.0)


def test_price_unparsed():
    r = parse_page_price(PAGE_UNPARSED)
    assert not r["ok"]
    assert r["reason"] == "price_unparsed"
    assert r["price_byn"] is None


def test_json_ld_beats_itemprop():
    """Порядок наряда: JSON-LD → itemprop; при обоих — JSON-LD."""
    html = PAGE_ITEMPROP_TEXT.replace("</body>", """
<script type="application/ld+json">{"@type":"Product","offers":{"price":"42"}}</script>
</body>""")
    r = parse_page_price(html)
    assert r["how"] == "json_ld" and r["price_byn"] == pytest.approx(42.0)


# ── фасовка ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,qty,unit", [
    ("Смесь для бетонных работ М-200, 25 кг", 25, "кг"),
    ("смесь 25кг", 25, "кг"),
    ("Mix 25 kg", 25, "кг"),
    ("мешок 25 кг", 25, "кг"),
    ("Краска фасадная 5 л", 5, "л"),
    ("Масло 5л", 5, "л"),
    ("Грунтовка 2,5 м²", 2.5, "м²"),
    ("Утеплитель 2.5 м2", 2.5, "м²"),
    ("Лопата штыковая, 2 шт", 2, "шт"),
    ("Скотч 2шт.", 2, "шт"),
])
def test_pack_formats_acc(text, qty, unit):
    r = parse_pack(text)
    assert r["ok"], text
    assert r["pack_qty"] == pytest.approx(qty)
    assert r["pack_unit"] == unit


def test_pack_unparsed():
    r = parse_pack("Смесь М-200 (фасовка не указана)")
    assert not r["ok"] and r["reason"] == "pack_unparsed"


def test_pack_rejects_zero_and_garbage():
    assert not parse_pack("0 кг")["ok"]
    assert not parse_pack("")["ok"]
    assert not parse_pack("без числа вообще кг")["ok"]
    assert not parse_pack("кг25 без числа перед единицей")["ok"], \
        "формат АСС — «число единица», не наоборот"


# ── страница целиком + цена за единицу ───────────────────────────────────

def test_parse_page_full():
    r = parse_page(PAGE_JSON_LD)
    assert r["ok"]
    assert r["price_byn"] == pytest.approx(12.5)
    assert r["pack_qty"] == pytest.approx(25)
    assert r["pack_unit"] == "кг"
    assert r["price_per_unit_byn"] == pytest.approx(0.5)
    assert r["reason"] == ""


def test_parse_page_price_unparsed():
    r = parse_page(PAGE_UNPARSED)
    assert not r["ok"] and r["reason"] == "price_unparsed"


def test_parse_page_pack_unparsed():
    r = parse_page(PAGE_PRICE_NO_PACK)
    assert not r["ok"]
    assert r["reason"] == "pack_unparsed"
    assert r["price_byn"] == pytest.approx(12.5), "цена найдена — причина только фасовка"


def test_price_per_unit_guards():
    assert price_per_unit(10, 4) == pytest.approx(2.5)
    assert price_per_unit(10, 0) is None
    assert price_per_unit(10, -3) is None
    assert price_per_unit(10, None) is None

"""SUPPLY-PRICE-1 (наряд #858, A.2) — детерминированный разбор цен (АСС-3.1).

Источник правил: ТЗ АСС §10.3–10.4; эталон реализации —
fosved-acc modules/prices/parse.mlog (ParsePage/ParsePack, коммит 0e75507).
Правила воспроизведены один-в-один по ПОРЯДКУ и ФОРМАТАМ, код не копировался
(mlog → python, наряд: «один источник правил, не копипаст кода АСС»).
Модели ИИ не используются (запрет наряда #858 / открытый Metalogos-#1302).

Порядок разбора страницы (ParsePage):
  1. цена: JSON-LD Product.offers.price → itemprop="price"
     (сначала content="…", затем текст элемента) → иначе ok=false,
     reason="price_unparsed";
  2. фасовка: из <h1> и <ul class="chars"> — «25 кг», «25кг», «25 kg»,
     «5 л», «2,5 м²», «2.5 м2», «мешок 25 кг», «шт»; не прочитана —
     ok=false, reason="pack_unparsed";
  3. price_per_unit = цена / фасовка.
Исключение источника с причиной решает вызывающий (экспорт моста
shop_price_journal.export_for_acc — pack_unparsed).

Разбор фасовки доступен и отдельно (parse_pack) — для названий офферов
снабженца («Смесь М-200, 25 кг») в экспорте моста АСС.
Текст страницы/названия — НЕдоверенные данные: в расчёт попадают только
разобранные числа (цена, фасовка) и единица измерения; никаких eval/HTML-
инъекций — только regex-извлечение и float.
"""
import json
import re

# ── числа: «1 234,56» → 1234.56 (правило PNum из АСС) ────────────────────
_NUM_CLEAN_RE = re.compile(r"(?i)[^\d.,\-]")


def _parse_num(s):
    """Строка с числом (пробелы/запятая как десятичный разделитель) → float."""
    t = str(s or "").strip().replace(" ", "")
    t = _NUM_CLEAN_RE.sub("", t).replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


# ── цена из JSON-LD (Product.offers.price; offers — объект или массив) ───
_LD_BLOCK_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>([\s\S]*?)</script>",
    re.IGNORECASE)


def _json_ld_price(html):
    for m in _LD_BLOCK_RE.finditer(html or ""):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if node.get("@type") in ("Product", ["Product"]):
                    offers = node.get("offers") or {}
                    if isinstance(offers, list):
                        offers = offers[0] if offers else {}
                    if isinstance(offers, dict):
                        price = _parse_num(offers.get("price"))
                        if price is not None and price > 0:
                            return price
            elif isinstance(node, list):
                stack.extend(node)
    return None


# ── цена из itemprop="price": content="…", затем текст элемента ──────────
_IP_CONTENT_RE = re.compile(
    r"itemprop=[\"']price[\"'][^>]*content=[\"']([^\"']+)[\"']", re.IGNORECASE)
_IP_TEXT_RE = re.compile(
    r"itemprop=[\"']price[\"'][^>]*>\s*([0-9][0-9 \u00a0.,]*)<", re.IGNORECASE)


def _itemprop_price(html):
    m = _IP_CONTENT_RE.search(html or "")
    if m:
        price = _parse_num(m.group(1))
        if price is not None and price > 0:
            return price
    m2 = _IP_TEXT_RE.search(html or "")
    if m2:
        price = _parse_num(m2.group(1))
        if price is not None and price > 0:
            return price
    return None


def parse_page_price(html):
    """Цена страницы в порядке АСС-3.1. {ok, price_byn, how, reason}."""
    price = _json_ld_price(html)
    if price is not None:
        return {"ok": True, "price_byn": price, "how": "json_ld", "reason": ""}
    price = _itemprop_price(html)
    if price is not None:
        return {"ok": True, "price_byn": price, "how": "itemprop", "reason": ""}
    return {"ok": False, "price_byn": None, "how": "",
            "reason": "price_unparsed"}


# ── фасовка (ParsePack из АСС): unit ∈ кг | л | м² | шт ──────────────────
_PACK_RULES = (
    # «25 кг», «25кг», «25 kg», «мешок 25 кг»
    ("кг", re.compile(r"(\d+[.,]?\d*)\s*(кг|kg)", re.IGNORECASE)),
    # «5 л», «5л», «5 l» — граница: соседняя буква/цифра не прилипает
    ("л", re.compile(r"(^|[^a-zа-я0-9.])(\d+[.,]?\d*)\s*(л|l)([^a-zа-я0-9]|$)",
                     re.IGNORECASE)),
    # «2,5 м²», «2.5 м2», «2,5 м2»
    ("м²", re.compile(r"(\d+[.,]?\d*)\s*(м²|м2|m²|m2)", re.IGNORECASE)),
    # «2 шт», «2шт», «2 шт.», «2 pc(s)», «2 штуки»
    ("шт", re.compile(r"(\d+[.,]?\d*)\s*(шт|штук|pc|pcs)", re.IGNORECASE)),
)


def parse_pack(text):
    """Фасовка из текста (название/характеристики). {ok, pack_qty, pack_unit,
    pack_label, reason}. Форматы и единицы — ровно набор АСС-3.1."""
    t = str(text or "").lower()
    for unit, rx in _PACK_RULES:
        m = rx.search(t)
        if not m:
            continue
        qty_str = m.group(2) if unit == "л" else m.group(1)
        qty = _parse_num(qty_str)
        if qty is not None and qty > 0:
            return {"ok": True, "pack_qty": qty, "pack_unit": unit,
                    "pack_label": f"{qty:g} {unit}", "reason": ""}
    return {"ok": False, "pack_qty": 0.0, "pack_unit": "",
            "pack_label": "", "reason": "pack_unparsed"}


def price_per_unit(price_byn, pack_qty):
    """Цена за единицу; фасовка ≤ 0 → None (деления не бывает)."""
    try:
        q = float(pack_qty)
        p = float(price_byn)
    except (TypeError, ValueError):
        return None
    if q <= 0:
        return None
    return p / q


# ── страница целиком (ParsePage из АСС) ──────────────────────────────────
_H1_RE = re.compile(r"<h1[^>]*>([\s\S]*?)</h1>", re.IGNORECASE)
_CHARS_RE = re.compile(r"<ul[^>]*class=[\"']chars[\"'][^>]*>([\s\S]*?)</ul>",
                       re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def parse_page(html):
    """Разбор страницы поставщика: цена → фасовка → цена за единицу.

    Возвращает {ok, price_byn, pack_qty, pack_unit, price_per_unit_byn,
    reason}: reason ∈ {"", "price_unparsed", "pack_unparsed"} — причины
    для исключения источника решает вызывающий (наряд A.2).
    """
    pr = parse_page_price(html)
    if not pr["ok"]:
        return {"ok": False, "price_byn": None, "pack_qty": 0.0,
                "pack_unit": "", "price_per_unit_byn": None,
                "reason": pr["reason"]}
    parts = []
    m = _H1_RE.search(html or "")
    if m:
        parts.append(_TAG_RE.sub(" ", m.group(1)))
    m2 = _CHARS_RE.search(html or "")
    if m2:
        parts.append(_TAG_RE.sub(" ", m2.group(1)))
    pk = parse_pack(" ".join(parts))
    if not pk["ok"]:
        return {"ok": False, "price_byn": pr["price_byn"], "pack_qty": 0.0,
                "pack_unit": "", "price_per_unit_byn": None,
                "reason": "pack_unparsed"}
    return {"ok": True, "price_byn": pr["price_byn"],
            "pack_qty": pk["pack_qty"], "pack_unit": pk["pack_unit"],
            "price_per_unit_byn": price_per_unit(pr["price_byn"],
                                                 pk["pack_qty"]),
            "reason": ""}

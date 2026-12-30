#!/usr/bin/env python3
"""proxy/lz_facts.py — VFACTS-1 (наряд #863): детерминированный скоринг
входящих материалов ЛЗ против факт-профиля (data/lz_fact_profiles.json).

Паттерн «verified facts» (эталон SPujol98/lazyhunt v2.1.1): входящее
сопоставляется строго против каталога фактов, данные не генерируются —
«never invent experience». Скоринг детерминированный (правила по токенам
и парам «контекст-значение»); новый LLM-слой оценки не заводится,
семантический скоринг — только отдельным решением владельца (наряд).

Механика (A.2):
  - сопоставление входящего против АКТИВНЫХ фактов профиля:
    match | contradiction | unmatched, с цитатой обеих сторон и URL;
  - contradiction/unmatched — ПОМЕТКИ, не вердикты;
  - каждый пункт карточки несёт [источник](URL) факта; входящее без URL
    в скоринговые пункты не попадает: карточка получает warning
    source_missing и строку «источник не указан» (устав ЛЗ
    «НЕ придумывай ссылки», #738 SRC-2).

Правило сторон и провенанс (A.3):
  - входящее с меткой заявления стороны (party_statement/conflict_party)
    помечается «позиция стороны» и В ФАКТ-ПРОФИЛЬ НЕ ПИШЕТСЯ — путь
    записи в профиль у модуля отсутствует физически;
  - карточка сопровождается провенансом: движок, параметры, дата (#553);
    провенанс не заменяет ссылку на источник.

Disruption-порог (жёсткое правило №1 устава ЛЗ, A.3): disruption-заявление
проводится только при >= 3 независимых подтверждениях; независимость —
разные хосты источников (детерминированный прокси).

Детерминированные правила (без LLM): нормализация (нижний регистр, ё->е,
пунктуация в пробел), стоп-слова ru/en; чистые числа НЕ участвуют в
перекрытии токенов (они живут в парах значений — иначе год из одной
новости «склеивает» её с любым фактом того же года). Пары «(контекст,
значение)» — число и соседний значимый токен («4 апреля» ->
(апреля,4)). КОНФЛИКТ = общий контекст при разных значениях.
РЕДКАЯ СУЩНОСТЬ = значимый токен, встречающийся в активных фактах
профиля только один раз — обязательное условие и для РАСХОЖДЕНИЯ, и для
СОВПАДЕНИЯ (защита от срабатываний на шаблонных токенах «года/премию»
между разнородными фактами). Конфликт/перекрытие без редкой сущности —
unmatched (не додумываем). СОВПАДЕНИЕ = перекрытие >= match_ratio без
конфликтов + редкая сущность. Пороги — параметры движка, видны в
провенансе карточки.

Пересечение с #860 оговорено в наряде: #860 — производитель сырья, этот
модуль — оценщик уже собранного; контракт сбора и run_journal не
трогается, журналирования карточек здесь нет (при решении владельца,
действие 3 наряда, — отдельным шагом по образцу #858 с секрет-гейтом).
"""
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE_PATH = REPO_ROOT / "data" / "lz_fact_profiles.json"

SCOPES = ("tech", "politics", "economics", "events")
VERDICT_MATCH = "match"
VERDICT_CONTRA = "contradiction"
VERDICT_UNMATCHED = "unmatched"

ENGINE = "lz_facts.deterministic-v1"
MATCH_RATIO = 0.5           # доля перекрытия значимых токенов для match;
                            # 0.5 — строгий порог: частичное сходство
                            # (один общий токен) — честный unmatched, не
                            # «совпадение» (урок демо A.4: перефразированное
                            # «достигло 195» давало ложный match с фактом
                            # «193 государства-члена» на токене «оон»)
MIN_DISRUPTION_CONFIRMATIONS = 3  # жёсткое правило №1 устава ЛЗ

_STOP = {
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а",
    "то", "все", "она", "так", "его", "но", "да", "ты", "к", "у", "же",
    "вы", "за", "бы", "по", "только", "ее", "мне", "было", "вот", "от",
    "меня", "еще", "нет", "о", "из", "ему", "теперь", "когда", "даже",
    "ну", "ли", "если", "или", "ни", "быть", "был", "него", "до", "вас",
    "нибудь", "опять", "уж", "вам", "ведь", "там", "потом", "себя", "ничего",
    "ей", "они", "тут", "где", "есть", "надо", "ней", "для", "мы", "тебя",
    "их", "чем", "была", "сам", "чтоб", "без", "будто", "чего", "раз",
    "тоже", "себе", "под", "будет", "кто", "этот", "того", "потому",
    "этого", "какой", "совсем", "ним", "здесь", "этом", "один", "почти",
    "мой", "тем", "чтобы", "нее", "были", "куда", "зачем", "всех", "никогда",
    "можно", "при", "наконец", "два", "об", "другой", "хоть", "после",
    "над", "больше", "тот", "через", "эти", "нас", "про", "них", "какая",
    "много", "разве", "три", "эту", "моя", "свою", "этой", "перед",
    "иногда", "лучше", "чуть", "том", "нельзя", "такой", "им", "более",
    "всегда", "конечно", "всю", "между", "the", "a", "an", "of", "in",
    "on", "at", "to", "for", "and", "or", "is", "was", "were", "be", "by",
    "with", "as", "that", "this", "it", "its", "from", "are", "been",
}

_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+(?:[-'][0-9a-zа-яё]+)*")
_NUM_RE = re.compile(r"^\d+(?:[.,]\d+)?$")


def _clip(text, limit=180):
    """Цитата одной стороны для карточки."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _norm_tokens(text):
    """Нижний регистр, ё->е, токены из букв/цифр (пунктуация в пробел)."""
    return _TOKEN_RE.findall(str(text).lower().replace("ё", "е"))


def _is_content(tok):
    """Значимый токен: не стоп-слово, не одиночный символ, не чистое
    число (числа сопоставляются через пары «контекст-значение»)."""
    return len(tok) > 1 and tok not in _STOP and not tok.isdigit()


def _tokens(text):
    """Значимые токены для подсчёта перекрытия."""
    return [t for t in _norm_tokens(text) if _is_content(t)]


def _value_pairs(text):
    """Пары «(контекст, значение)»: число и соседний значимый токен.
    «4 апреля 2023» -> {(апреля,4), (апреля,2023)}; сторона (слева/
    справа) не входит в ключ — словоизменение порядка не должно
    прятать конфликт значений."""
    toks = _norm_tokens(text)
    pairs = {}
    for i, tok in enumerate(toks):
        if not _NUM_RE.match(tok):
            continue
        value = tok.replace(",", ".")
        for j in (i - 1, i + 1):
            if 0 <= j < len(toks) and _is_content(toks[j]):
                pairs.setdefault(toks[j], value)
    return pairs


def load_profile(path=None):
    """Загрузка факт-профиля (список фактов). Модуль не имеет пути
    ЗАПИСИ профиля — правило «заявление стороны в профиль не пишется»
    enforced отсутствием write-back API (A.3)."""
    import json
    p = Path(path) if path else DEFAULT_PROFILE_PATH
    data = json.loads(p.read_text(encoding="utf-8"))
    facts = data.get("facts")
    if not isinstance(facts, list):
        raise ValueError(f"факт-профиль {p}: facts не список")
    return facts


def active_facts(facts):
    """Активные факты (status=active). Поле approved НЕ фильтрует:
    скоринг работает и на неутверждённом профиле, но карточка честно
    несёт warning profile_not_approved (чек-лист: состав утверждает
    владелец)."""
    return [f for f in facts
            if isinstance(f, dict) and f.get("status") == "active"]


def is_party_claim(incoming):
    """Заявление стороны конфликта (#738 SRC-2): детерминированно по
    полям входящего — party_statement:true или непустой conflict_party.
    Текстовых эвристик нет — метка ставится на этапе сбора (#860)."""
    if isinstance(incoming.get("party_statement"), bool):
        return incoming["party_statement"]
    party = incoming.get("conflict_party")
    return isinstance(party, str) and bool(party.strip())


def _score_against_fact(incoming_text, fact, rare_counts):
    """(verdict, conflicts) одного входящего против одного факта.
    rare_counts — сколько активных фактов профиля содержат каждый токен.
    РЕДКАЯ СУЩНОСТЬ (токен из ровно одного факта профиля) обязательна и
    для РАСХОЖДЕНИЯ, и для СОВПАДЕНИЯ — защита от срабатываний на
    шаблонных токенах; конфликт значения без редкой сущности —
    unmatched (не додумываем)."""
    inc_toks = _tokens(incoming_text)
    fact_toks = _tokens(fact.get("text", ""))
    shared = set(inc_toks) & set(fact_toks)
    denom = max(1, min(len(set(inc_toks)), len(set(fact_toks))))
    overlap = len(shared) / denom
    if not shared:
        return VERDICT_UNMATCHED, []
    has_rare_subject = any(rare_counts.get(t, 0) == 1 for t in shared)
    inc_pairs = _value_pairs(incoming_text)
    fact_pairs = _value_pairs(fact.get("text", ""))
    conflicts = []
    for key in set(inc_pairs) & set(fact_pairs):
        if inc_pairs[key] != fact_pairs[key]:
            conflicts.append({"context": key,
                              "profile_value": fact_pairs[key],
                              "incoming_value": inc_pairs[key]})
    if not has_rare_subject:
        # только шаблонное перекрытие — честный unmatched, не додумываем
        return VERDICT_UNMATCHED, []
    if conflicts and overlap >= MATCH_RATIO:
        return VERDICT_CONTRA, conflicts
    if not conflicts and overlap >= MATCH_RATIO:
        return VERDICT_MATCH, []
    return VERDICT_UNMATCHED, []


def score_incoming(incoming, facts, *, now=None):
    """Карточка оценки входящего против факт-профиля (A.2 + A.3).

    incoming: {text, url?, title?, party_statement?/conflict_party?}.
    facts: список фактов профиля (load_profile). Карточка — словарь;
    render_card() превращает её в текст. Модуль профиль не изменяет."""
    text = str(incoming.get("text") or "")
    url = str(incoming.get("url") or "").strip() or None
    title = str(incoming.get("title") or "").strip()
    party = is_party_claim(incoming)
    warnings = []
    if not text.strip():
        warnings.append("incoming_empty")
    if url is None:
        # без URL пункта в карточке нет — только честная пометка
        warnings.append("source_missing")
    if facts and not all(bool(f.get("approved")) for f in facts):
        warnings.append("profile_not_approved")
    items = []
    acts = active_facts(facts)
    counts = Counter()
    for fact in acts:
        counts.update(set(_tokens(fact.get("text", ""))))
    if url and text.strip():
        for fact in acts:
            verdict, conflicts = _score_against_fact(text, fact, counts)
            items.append({
                "fact_id": fact.get("fact_id"),
                "verdict": verdict,
                "quote_incoming": _clip(text),
                "quote_fact": _clip(fact.get("text", "")),
                "fact_url": fact.get("source_url"),
                "party_claim": party,
                "conflicts": conflicts,
            })
    divergence = sum(1 for it in items
                     if it["verdict"] in (VERDICT_CONTRA, VERDICT_UNMATCHED))
    if now is None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif isinstance(now, str):
        ts = now
    else:
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "incoming_title": title,
        "source_url": url,
        "party_claim": party,
        "items": items,
        "warnings": warnings,
        "contradictions": sum(1 for it in items
                              if it["verdict"] == VERDICT_CONTRA),
        "unmatched_items": sum(1 for it in items
                               if it["verdict"] == VERDICT_UNMATCHED),
        "divergence": divergence,
        "provenance": {
            "engine": ENGINE,
            "params": {"match_ratio": MATCH_RATIO,
                       "min_disruption_confirmations":
                           MIN_DISRUPTION_CONFIRMATIONS},
            "date": ts,
            "model": None,
            "note": "детерминированный скоринг без LLM-слоя; провенанс не "
                    "заменяет ссылку на источник (#553)",
        },
    }


def render_card(card):
    """Текст карточки: каждый пункт с [источник](URL); входящее без URL —
    «источник не указан» и warning source_missing (устав ЛЗ)."""
    lines = ["Карточка оценки ЛЗ (VFACTS-1, детерминированный скоринг)"]
    if card.get("incoming_title"):
        lines.append(f"Входящее: {card['incoming_title']}")
    if card.get("source_url"):
        lines.append(f"Источник входящего: [источник]({card['source_url']})")
    else:
        lines.append("Источник входящего: источник не указан")
    if card.get("party_claim"):
        lines.append("Пометка: позиция стороны конфликта (#738 SRC-2) — "
                     "заявление заинтересованной стороны, в факт-профиль "
                     "не включено")
    if not card.get("items"):
        lines.append("Скоринговые пункты: нет "
                     "(входящее без ссылки или без данных — по уставу не "
                     "оценивается, а помечается)")
    for it in card.get("items", []):
        mark = {"match": "совпадение", "contradiction": "РАСХОЖДЕНИЕ",
                "unmatched": "вне профиля"}[it["verdict"]]
        lines.append(
            f"- [{mark}] {it['fact_id']}: «{it['quote_incoming']}» "
            f"<-> «{it['quote_fact']}» "
            f"[источник]({it['fact_url']})")
        if it.get("conflicts"):
            for c in it["conflicts"]:
                lines.append(
                    f"  конфликт значения: контекст «{c['context']}»: "
                    f"профиль {c['profile_value']} vs "
                    f"входящее {c['incoming_value']}")
    for w in card.get("warnings", []):
        lines.append(f"Предупреждение: {w}")
    total = len(card.get("items", []))
    lines.append(f"Расхождения (пометки, не вердикты): "
                 f"{card.get('divergence', 0)} из {total} пунктов")
    prov = card.get("provenance", {})
    lines.append(f"Провенанс: движок {prov.get('engine')}, параметры "
                 f"{prov.get('params')}, дата {prov.get('date')}; "
                 f"{prov.get('note')}")
    return "\n".join(lines)


def _host(url):
    """Хост URL для проверки независимости подтверждений."""
    try:
        netloc = urlsplit(str(url)).netloc.lower()
    except ValueError:
        return ""
    return netloc[4:] if netloc.startswith("www.") else netloc


def disruption_gate(source_urls, min_confirmations=None):
    """Жёсткое правило №1 устава ЛЗ: disruption alert — не без мин. 3
    независимых подтверждений; независимость — разные хосты (детермини-
    рованный прокси, наряд A.3). Возвращает решение с причиной."""
    need = (MIN_DISRUPTION_CONFIRMATIONS if min_confirmations is None
            else int(min_confirmations))
    urls = [u for u in (source_urls or []) if str(u).strip()]
    hosts = sorted({_host(u) for u in urls if _host(u)})
    allowed = len(hosts) >= need
    return {
        "allowed": allowed,
        "confirmations": len(urls),
        "distinct_hosts": hosts,
        "min_required": need,
        "reason": ("" if allowed else
                   f"меньше {need} независимых подтверждений (разные хосты) "
                   f"— disruption-заявление не проводится (устав ЛЗ, "
                   f"жёсткое правило №1)"),
    }

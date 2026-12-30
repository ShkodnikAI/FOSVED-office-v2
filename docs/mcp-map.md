# Карта MCP-интеграций офиса (MCP-MAP-1, наряд #861) — ЧЕРНОВИК ДО ВЕРДИКТА ВЛАДЕЛЬЦА

> **Статус документа.** Карта подготовлена исполнителем наряда #861 (2026-12-30,
> база `main @ 5e6544f`). **Место карты — решение владельца** (Действия владельца
> п.1: расширить `docs/mcp-tools.md` или держать отдельный файл): до вердикта
> черновик живёт отдельным файлом `docs/mcp-map.md`, README не ссылается.
> Слово владельца 29.12: «протокол в нашем стеке офиса не используется (в
> requirements.txt MCP-пакетов нет); но это карта интеграций на будущее для
> ОСП/ЛЗ при проектировании агентных сценариев». Уточнение предпосылки: в
> pip-зависимостях MCP-пакетов действительно нет (grep `mcp` по
> `requirements.txt` — 0 совпадений, проверено 30.12), но в репо живут **пять
> собственных stdio-серверов** в `mcp_servers/` — карта ведётся от фактического
> состояния.
>
> Соседние документы: регламент допуска `docs/mcp-access-policy.md` (наряд
> #862), реестр допусков `data/mcp_access_registry.json` + гвард
> `scripts/mcp_access_gate.py` + CI-джоба `mcp-access` (#862). Карта —
> документ проектирования, не внедрение: ни одной строки в
> `requirements.txt`, ни одного стороннего сервера в проде.

## 1. Инвентаризация собственных серверов (`mcp_servers/`, 5 позиций)

Итог по каталогу: **5 позиций, 5 живых (используются), 0 мёртвых**; mlog-обёртка
web-сервера определена без вызовов (сервер жив через python-сторону).

Все пять — office-owned stdio-серверы, диалект: legacy MCP (newline-delimited
JSON-RPC 2.0 over stdio), контракт зеркалит `tests/fixtures/mcp_echo_server.py`
из Metalogos (№268); тулзы не бросают — отказ `{"ok": false, "error": ...}`;
весь вывод — недоверенные данные (taint UserInput №268), mlog-сторона прогоняет
через `redact()` до попадания в промпты.

| Сервер | Назначение (источник) | Тулзы | Скоуп/песочница | Где подключён (grep-доказательство) | Живые вызовы (доказательство) | Статус |
|---|---|---|---|---|---|---|
| `filesystem` | Работа с документами в песочнице офиса (FO-014, ADR-0132 v1; шапка `mcp_servers/filesystem:2`) | `read_file`, `write_file`, `list_dir`, `mkdir` | `FOSVED_MCP_FS_ROOT` (default `<repo>/data/documents`, в проде `/office/data/documents`); realpath-контейнмент, выход за корень — громкий `isError`; лимиты 2 МБ чтение/запись | `dept/dev.mlog:1932` — `McpFsServerCmd()` → `"mcp_servers/filesystem"`; вызов `McpFsCall` (`dev.mlog:~1958`); ядерный allowlist: `METALOGOS_MCP_ALLOWLIST` (см. §2 рассинхрон); Guardian: `mcp__filesystem__*` allow всем (`guardian_base.json:47`) | `/docs list` — `dev.mlog:2107`, `/docs read` — `dev.mlog:2132`, `/docs write` — `dev.mlog:2150` | прод (команды dev-департамента) |
| `github` | GitHub-инструменты для dev-департамента (FO-014; шапка `mcp_servers/github:2`) | `create_issue`, `get_issue`, `list_issues`, `list_check_runs` | Токен из env `GITHUB_TOKEN`→`GH_TOKEN`→`GITHUB_TOKEN_METALOGOS`, не из кода; `GITHUB_API_BASE` переопределяется только в тестах | `dept/dev.mlog:1928` — `McpGithubServerCmd()`; вызов `McpGithubCall` (`dev.mlog:~1937`); Guardian: `mcp__github__*` allow всем (`guardian_base.json:42`) | `/issue` — `dev.mlog:2058` (`create_issue`), `/ci` — `dev.mlog:2081` (`list_check_runs`) | прод |
| `markets` | Финансовые/биржевые и макроданные для Finance и ЛЗ (коннекторы; шапка `mcp_servers/markets:2`) | `get_crypto_price`, `get_stock_quote`, `get_forex_rate`, `get_fred_series` (v2) | Ключи из env (Alpha Vantage/FRED), CoinGecko без ключа; честная оговорка в шапке: конкретные пути внешних API вживую не проверялись при написании (сеть песочницы писателя), структура протокола проверена | `dept/utils.mlog:337` — `McpMarketsServerCmd()`; общий параметризованный вызов `McpMarketsCall(dept, ...)` (`utils.mlog:346`); Guardian: `mcp__markets__*` allow **только finance и lz** (`guardian_base.json:52,57`) | `dept/osp.mlog:745` (market data #467), `dept/osp.mlog:859` (`get_fred_series`, monetary/financial) | прод (вызовы из ОСП; оговорка шапки остаётся) |
| `media` | YouTube/TikTok для Лаборатории Загадок (MON-2/MON-3, диспатч #171; шапка `mcp_servers/media:2`) | `youtube_channel_videos`, `youtube_video_transcript` (⚠️ хрупкая основа — неофициальная библиотека), `tiktok_channel_videos` (⚠️ ненадёжная основа, принята владельцем осознанно) | Ключ из env `YOUTUBE_API_KEY`; base-URL переопределяются только в тестах; 3 сбоя подряд → запись в `admin_findings` | `dept/dev.mlog:1990` — `McpMediaServerCmd()`; вызов `McpMediaCall` (`dev.mlog:~1994`); Guardian: allow-правила `mcp__media__*` **НЕТ** (deny-by-default `mcp__*`, `guardian_base.json:37`) — рассинхрон контуров, см. §2 | `dept/lz.mlog:1644` — `tiktok_channel_videos` (digest ЛЗ). YouTube-тулзы сервера: живых вызовов не найдено (grep `youtube_` по `dept/*.mlog` — 0; ЛЗ берёт YouTube через web search `site:youtube.com`, `lz.mlog:1194-1199`) | прод (TikTok-путь ЛЗ); YouTube-тулзы — без вызовов |
| `web` | Транспорт до страниц и JSON API маркетплейсов (WB/Onliner/21vek/Ozon/Kufar) и сайтов производителей для SHOP-3/SHOP-6 (SHOP-2, диспатч #172; шапка `mcp_servers/web:2`) | `fetch_page`, `fetch_json`, `fetch_api_json` (Bearer) | robots.txt уважается (Disallow → `robots_disallow`); rate-limit на хост `WEB_MIN_INTERVAL` (3 с); кэш TTL 900 с ≤128 записей; таймаут 15 с; шапка ответа ≤ 2 МБ; токены из env | **python-сторона**: `proxy/shop_collectors.py:95` — `_WEB_SERVER = _REPO_ROOT / "mcp_servers" / "web"`, spawn `subprocess` (`shop_collectors.py:267`), точка подмены в тестах `FETCH_JSON_FN`; mlog-обёртка `McpWebCall` определена (`dev.mlog:2023`) — **вызовов не найдено** (grep по `dept/*.mlog`, `app.mlog`); Guardian: allow `mcp__web__*` нет (deny-by-default) — фактического деп-допуска нет, вызовы идут мимо Guardian-контура напрямую из python | Весь сбор SHOP: wb/onliner/ym серверно, avby (`proxy/avby_collector.py:40` — «Единый транспорт SHOP-2 (mcp_servers/web)»), generic URL-dossier (`proxy/shop_generic.py:20`) | прод (самый нагруженный сервер офиса) |

### 1.1 Контуры допуска и зафиксированный рассинхрон

Подробная регламентация — `docs/mcp-access-policy.md` (наряд #862, риск-классы
и правила); реестр с вердиктами — `data/mcp_access_registry.json` (все записи
`approved: false` до вердиктов владельца), гвард CI — `scripts/mcp_access_gate.py`.
Карта фиксирует только фактическое состояние контуров:

1. **Ядерный allowlist** (`METALOGOS_MCP_ALLOWLIST`, гейт `mcp_call` из mlog):
   `docs/mcp-tools.md` описывает `github,filesystem` в `render.yaml` —
   **фактически переменной в `render.yaml` нет** (grep 30.12 — 0 совпадений;
   тот же вывод в отчёте #862). Ревизия контура ядра — отдельная задача
   (Действия владельца #862 п.3).
2. **Guardian-контур** (python, `guardian_base.json`, право `mcp__*` для
   департаментских тулз через MCP-клиента): allow — `github`, `filesystem`
   (все), `markets` (только finance и lz); `media`, `web` — **без allow**
   (deny-by-default `mcp__*`). Вызовы `media`/`web` в проде идут через
   mlog-ядро (`mcp_call`) и напрямую из python (spawn) соответственно —
   мимо Guardian-контура; рассинхрон легален и виден, зафиксирован в #862.

## 2. Реестр внешних эталонов

Позиции — только проверенные; у каждой URL и дата сверки. Колонка
**«применимость к офису»** — вердикт владельца (Действия владельца п.2),
исполнителем не заполняется. Дата аудита источника-каталога диспетчером:
29.12.2026 (подача наряда); сверка исполнителем: 30.12.2026.

Каталог-источник: Sagargupta16/awesome-mcp-servers (1.1k★; разделы Official /
Servers — 21 подкатегория / Frameworks & Libraries / Clients; ежемесячные
аудиты «rotting repositories», CI на формат записей) — проверен 29.12 и 30.12.

### 2.1 Official (проверено 30.12 по разделу Official каталога)

| Позиция | URL | Что даёт | Чем закрыто сейчас | Применимость к офису (владелец) |
|---|---|---|---|---|
| MCP Specification | https://modelcontextprotocol.io/specification | Спецификация протокола; источник правил диалекта | Собственные серверы пишут legacy-диалект по контракту №268 (зеркало echo-фикстуры); переход на актуальную спеку — предмет отдельного решения | _ |
| MCP Registry | https://github.com/modelcontextprotocol/registry | Официальный реестр серверов; источник публичных серверов | Не используется; допуск сторонних серверов регламентирован #862 (MCP Inspector обязателен до подключения) | _ |
| MCP Inspector | https://github.com/modelcontextprotocol/inspector | Де-факто стандартный инструмент инспекции/тестирования серверов | Предподключенческий аудит сторонних серверов по #862 (регламент §3); для собственных — протокол-свип №268 в `tests/test_mcp_access.py` | _ |
| MCP Conformance Suite | https://github.com/modelcontextprotocol/conformance | Официальный набор conformance-тестов реализаций | Протокол-свип флота (initialize/tools/list/unknown-tool) в `tests/test_mcp_access.py` покрывает базу; conformance-набор — кандидат при ревизии диалекта | _ |

### 2.2 Frameworks & Libraries (SDK; проверено 30.12 по страницам репо)

| Позиция | URL | Что даёт | Чем закрыто сейчас | Применимость к офису (владелец) |
|---|---|---|---|---|
| modelcontextprotocol/python-sdk | https://github.com/modelcontextprotocol/python-sdk | Официальный Python SDK (v2.4.1, релиз 21.12.2026; коммит 23.12.2026; 25.3k★) | Собственные серверы — stdlib-only без зависимостей (осознанное решение: ноль pip-MCP в `requirements.txt`, слово владельца 29.12) | _ |
| modelcontextprotocol/typescript-sdk | https://github.com/modelcontextprotocol/typescript-sdk | Официальный TypeScript SDK (v2.6.0, релиз 17.12.2026; коммит 23.12.2026; 14.0k★) | Не применим к стеку офиса (Python + mlog); фиксируется как эталон экосистемы для агентных сценариев ОСП/ЛЗ | _ |
| Ilhamyildiz62/make-mcp | https://github.com/Ilhamyildiz62/make-mcp | Эталон дисциплины допуска (479★, Rust, коммит 28.12.2026); урок: stdio-сервер = локальный процесс с портфелем разрешений | Стал основой риск-классов #862 (`fs_scope/net/exec/stdio_channel/domain_data`) | _ |

### 2.3 Clients (кратко)

Офисные **клиенты** MCP описаны в §1 — это два собственных контура: (1) ядро
`bin/mlog` (`mcp_call`/`mcp_list_tools`, Metalogos №268) для dept-файлов и
(2) прямой python-spawn для SHOP-сборщиков (`proxy/shop_collectors.py`).
Сторонние клиенты каталога (раздел Clients каталога, проверен диспетчером
29.12 на существование) исполнителем не верифицировались пофамильно —
карта не ведёт непроверенные позиции; при проектировании агентных сценариев
ОСП/ЛЗ (слово владельца 29.12) список клиентов каталога — первый источник,
верификация — при соответствующем наряде.

## 3. Соседние системы (пересечения оговорены)

- **#858 SUPPLY-PRICE-1** (ценовой дозор, PR #868 смержен 30.12): источник
  фактов о поставщиках — очередь снабженца + журнал исходов; мост для
  калькулятора цен АСС — `docs/price-watch-acc-bridge.md`. Карта не дублирует:
  снабженческий сбор ходит не через MCP, а через очередь `price_watch`
  (`/supply/next` → `/supply/result`).
- **#860 INFO-PIPELINE-1** (информационный конвейер, открыт): реестр профилей
  сбора по отделам поверх ЛЗ — соседний слой; карта — только справочник
  транспортного слоя (MCP), не профилей сбора.
- **#862 MCP-ACCESS-1** (смержен 30.12): регламент допуска + реестр + гвард —
  карта ссылается, не дублирует; вердикты `approved` по 5 серверам — в
  реестре #862 (Действия владельца).
- **ASR-наряды #864/#865/#866** (локальные ASR-тулзы): допуск тулз — через
  процедуру #862; карта при подключении пополняется триггером «новый файл в
  `mcp_servers/`» (см. §4).

## 4. Сопровождение карты

- **Триггеры обновления** (обязательны):
  1. новый/удалённый файл в `mcp_servers/` — гвард CI `mcp-access` всё равно
     потребует записи в реестр #862; карта обновляется тем же коммитом;
  2. решение владельца по вердиктам (реестр #862, колонки §2 этой карты);
  3. смена спецификации MCP / релиз SDK, влияющий на legacy-диалект №268;
  4. изменение контуров допуска (ядро/Guardian) — по итогам ревизии
     `METALOGOS_MCP_ALLOWLIST` (Действия владельца #862 п.3).
- **Владелец карты** — назначает владелец (Действия владельца п.3); до
  назначения сопровождение ведёт исполнитель наряда, заводившего изменения.
- **Период сверки** — квартал (по образцу quarterly-цикла ЛЗ): сверка таблицы
  §1 с `ls mcp_servers/` и реестром #862, раздела §2 — с каталогом.

## 5. Открытые вопросы владельцу

1. Место карты: расширить `docs/mcp-tools.md` (doc v1 описывает только
   github+filesystem и содержит устаревшее про `METALOGOS_MCP_ALLOWLIST` в
   `render.yaml` — см. §1.1) или оставить отдельный `docs/mcp-map.md`.
2. Вердикты «применимость к офису» по позициям §2.1–2.2.
3. Владелец карты и период сверки (§4 — предложение: квартал).
4. YouTube-тулзы сервера `media` без живых вызовов: подключить (после
   вердикта реестра #862 и допуска по регламенту) или срезать в отдельном
   наряде (сервир не переписывается в границах #861).
5. Устаревший doc `docs/mcp-tools.md` (allowlist-таблица про render.yaml) —
   ревизия отдельным нарядом вместе с ревизией контура ядра (#862 п.3).

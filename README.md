<div align="center">

# FOSVED Office V2

**AI-офисная операционная система. 14 департаментов + Admin-агент. Metalogos DSL, собственный контур разработки FORGE, MCP-интеграция, Guardian permission-matrix. Telegram-native, Mini App SPA.**

</div>

---

## Обзор

FOSVED Office — самооптимизирующаяся бизнес-операционная система, построенная на [Metalogos](https://github.com/ShkodnikAI/Metalogos-) — AI-ориентированном DSL на Rust — с прокси-слоем на Python. Система управляет 13 специализированными агентами-департаментами, 1 системным Admin-агентом и собственным контуром разработки (FORGE): хранилищем репозиториев, конвейером проверок и живым превью, целиком реализованным на нативном Metalogos. Задачи поступают через Telegram, маршрутизируются в нужный департамент, обрабатываются с помощью LLM (с бюджетным контролем, канареечным сравнением моделей и параллельным fan-out для сложных запросов) и возвращаются в виде стилизованных Mini App-отчётов.

**~4500 строк** в главном роутере (`app.mlog`), **~21500 строк** в 27 модулях отделов (`dept/*.mlog`), **~17700 строк** в 37 модулях прокси-пакета (`proxy/`), **≈140 таблиц БД**, **106 команд бота**.

## Архитектура

```
Telegram Bot API
       │
       ▼
Reverse Proxy (Flask)
       │
       ├──▶ Metalogos (mlog serve, :10001)
       │       │
       │       ├── app.mlog (~4500 строк, маршрутизация + команды + FORGE-роуты)
       │       ├── dept/*.mlog (27 модулей: 13 департаментов + forge, chain, scheduler, narad, quest, miniapp, utils и др.)
       │       └── SQLite (≈140 таблиц)
       │
       └──▶ LLM Proxy (Flask, :4000)
               │
               ├── llm_proxy.py — тонкий фасад-сборщик (FO-008 стренглер)
               ├── proxy/ — 37 модулей, ~17700 строк:
               │     core, providers, routes_core/admin/sched/tail,
               │     budget, shadow, chain_parallel, chain_durable,
               │     guardian, mcp_server, forge_backup, forge_secrets,
               │     lz_github, lz_sources, news, dialog, compaction,
               │     owner_profile, reports, resilience, review, redact,
               │     kg, telegram, voice, departments
               ├── 8 LLM-провайдеров с фейловером, бюджетным контролем
               │   и канареечным (shadow) сравнением моделей
               └── Mini App SPA статика (/miniapp-spa), FORGE-веб (/repos)
```

**Порядок запуска** (entrypoint.sh): `llm_proxy (:4000)` → `mlog serve (:10001)` → `reverse_proxy`

## Департаменты

Профили читаются из `library/*.md` (основной, активно используемый источник — `read_file("library/" + dept + ".md")` в диспетчере). Параллельно существует более новый декларативный слой `departments/*.md` (frontmatter: `mode`, `temperature` + системный промпт) — младший, не заменяет `library/` целиком.

| Департамент | Роль | Файл |
|---|---|---|
| **Yana** | Руководитель кабинета, маршрутизация, голос | `dept/yana.mlog` |
| **OSP** | Стратегический анализ, планирование | `dept/osp.mlog` |
| **LZ** | Лаборатория знаний — детерминированные API-источники (arXiv, HN Algolia, GitHub Search) + GitHub-скан | `dept/lz.mlog` |
| **Expert** | Технический препаратор | `dept/expert.mlog` |
| **Marketing** | Аудитория, каналы, контент | `dept/marketing.mlog` |
| **Finance** | Денежные потоки, налоги, экономика, инфографика (нативные Metalogos-диаграммы) | `dept/finance.mlog` |
| **Legal** | NDA, GDPR, оценка рисков | `dept/legal.mlog` |
| **Dev** | Архитектура, генерация кода, **интеграция с контуром FORGE** | `dept/dev.mlog` |
| **Design** | UI/UX, вайрфреймы, визуал | `dept/design.mlog` |
| **QA** | Тестирование, хаос-инженерия | `dept/qa.mlog` |
| **Visual** | Инфографика, визуализация данных | `dept/visual.mlog` |
| **Engineering** | Расчёты, нагрузки, технические задачи | `dept/engineering.mlog` |
| **Kavalnya** | Методология, стандарты, обучение | `dept/kavalnya.mlog` |
| **Admin** | Системный агент, ночной цикл, граф знаний, автофикс | `dept/admin.mlog` |

Каждый вызов дисциплинирован диспетчером напрямую на реальный обработчик отдела (`Handle<Dept>`), не через общий проходной маршрут — важное архитектурное свойство, восстановленное после длительного аудита осени 2026.

## Ключевые возможности

### Мультипровайдерный LLM с бюджетом и канареечной оценкой
8 провайдеров с фейловером. **Бюджетный контроль** (soft/hard/stop лимиты в сутки на департамент). **Мягкое исчерпание бюджета** (#827, эталон hydra step_budget): счётчики 0/50/75/90/95% траты вставляются в контекст агента, при исчерпании — финальный вызов без инструментов («дай финальный ответ на основе сделанного», инструменты не пропускает прокси fail-closed), жёсткий потолок = исчерпание + 2 вызова (резерв компакции/финализации), после потолка — обрыв до ролловера дня; инструкция «сохраняй промежуточные результаты» живёт в системном промпте бюджетных департаментов и переживает компакцию. **Shadow-оценка** — канареечный роутинг с сравнением через verifier, без риска для основного трафика. Компакция контекста департаментов (budget + prune + summarize + offload).

### Guardian — permission-matrix
Декларативная политика прав в `guardian_base.json` (версионируется коммитом): правило `deny` **скрывает** инструмент от LLM целиком, не просто блокирует вызов. По умолчанию заперты `http_*`, `web_*`, `search_web*`, `tavily_*`, `exec_*` для всех департаментов — открываются точечно. Overlay на уровне департамента — в таблице `guardian_rules`, оценка last-match-wins.

### MCP — Model Context Protocol
Офис умеет быть **и клиентом, и сервером** MCP:
- `mcp_servers/github`, `mcp_servers/filesystem` — встроенные MCP-серверы, вызываются через `mcp_call`/`mcp_list_tools` (нативные функции Metalogos, stdio-транспорт).
- `proxy/mcp_server.py` — офис сам отдаёт **память наружу** как MCP-сервер (Memory-MCP), с отдельным гейтом на запись (`FOSVED_MCP_ALLOW_WRITE`).

### FORGE — собственный контур разработки
Полный цикл постановки, реализации и передачи проекта, реализованный **целиком на нативном Metalogos**, без внешних CI/CD:
- **Хранилище** — bare git-репозитории на постоянном диске, зеркалирование в приватные репозитории настоящего GitHub (передача заказчику — штатной кнопкой GitHub).
- **Гейт на границе** — секреты, ревью, статическая проверка, тест, документация, линт — до публикации коммита, не после.
- **Стоп-гейты владельца** — задание и план утверждаются перед работой; кнопки в Telegram; история решений по находкам (отклонённое не предлагается повторно).
- **Протокол правок** — теговый разбор ответа модели, нечёткое сопоставление диффов вместо немедленного отказа, метрика доли правок с первой попытки.
- **Изоляция прогонов** — `ulimit`/`unshare` для запуска сгенерированного кода, whitelist опасных паттернов с git-чекпоинтом перед риском.
- **Превью** — статическое (файлы напрямую) и живое (по требованию, с автогашением).
- **Резервный контур** — `git bundle`, ежедневная выгрузка `forge_*` таблиц, checkpoint-метки.
- Веб-интерфейс: `/repos`, `/repos/project`, `/repos/task` — в едином визуальном языке «Диспетчерская» с остальным Mini App.

### Голос (STT/TTS)
- **STT**: голосовые сообщения Telegram → Whisper → текст → обработка департаментом.
- **TTS**: текстовые ответы → edge-tts → голосовое сообщение (мужской/женский голос).
- Стриминг и voice-UX: статусы набора текста, кусочная отдача, voice-render на Python-стороне.

### Цикл обучения
6-типовая классификация ошибок, `/fix`, `/good`, `/debrief`, запланированное самообучение. Review-очередь выведенного знания — approve/decline/undo перед тем, как оно повлияет на поведение.

### Планировщик
Утренний бриф (включает принудительное обновление ЛЗ-скана и сборщика новостей — надёжнее отдельного Cron Job Render), вечерняя сводка, дайджесты, ночной цикл Admin, контрольная проверка предсказаний.

### Кросс-департаментные цепочки
`/chain osp+legal` — последовательное выполнение. **Fan-out + debate** — параллельный запуск нескольких департаментов с последующим судейством. **Durable-степы** — чекпоинты и `resume` для многошаговых цепочек, переживают падение процесса.

### Темпоральный граф знаний
`knowledge_graph`/`knowledge_edges` — версии вместо перезаписи, история изменений сохраняется, не теряется при каждом ночном цикле Admin.

### Снабженец (SHOP-SUPPLY-1, №598)
7 из 10 площадок вотчлиста (ozon, 21vek, tmby, 7745, shopby, tomas, unishop) закрыты антиботом/GeoIP с датацентровых IP Render — серверный сбор для них заменён очередью заданий внешнему клиенту-снабженцу (настоящий браузер на домашнем IP; сам клиент — отдельный проект, волна 2). `refresh_product` для этих площадок ставит задание в `shop_supply_queue` (kind `supply_pending`), wb/onliner/ym собираются сервером как раньше. Контур: `proxy/shop_supply.py` (FIFO, `timeout_s` — по умолчанию 900 с, `env SUPPLY_TASK_TIMEOUT_S`; протухшие задания — `failed`/`task_timeout`, очередь не блокируется) + `GET /supply/next` и `POST /supply/result` (`proxy/routes_tail.py`, публично через префикс `/supply/` в reverse_proxy). Auth: `Authorization: Bearer <SUPPLY_AGENT_TOKEN>` — токен задаётся только в переменных окружения Render, при незаданном токене эндпоинты fail-closed (401). Офферы от снабженца сохраняются тем же путём, что и серверный сбор (`shop_offers`/`shop_price_history`). Контракт провода: `CONTRACT.md` в закрытом репо `fosved-supply-agent`.

Наряд №598 (доводка контура): снабженец при каждом опросе `/supply/next` передаёт заголовок `X-Supply-Platforms` (свои реальные коллекторы) — офис хранит их в `system_settings` (`supply_platforms`, `supply_last_seen`) и ставит задания только площадкам из интерсекции `SUPPLY_AGENT_PLATFORMS ∩ supply_platforms`; остальные снабженческие площадки честно помечаются `collector_not_ready` («сбор по этой площадке ещё не реализован»), без заданий в никуда. Фолбэк для старого снабженца без заголовка: `env SUPPLY_AGENT_COLLECTORS`, дефолт `7745`. Статус связи в досье живой: контакт ≤5 мин — «передано снабженцу (домашний сервер)…», старше — «снабженец недоступен с <время МСК> — задание ждёт его». Когда вся волна заданий товара закрыта (`apply_supply_result`/`expire_stale_tasks`), досье пересобирается тем же `build_snapshot` (без повторного сбора) и владельцу уходит РОВНО одно сообщение «📦 Досье обновлено» (исход по каждой площадке волны + ссылка); защита от дублей — флаг в БД (`shop_supply_waves.notified`); ночью 00:00–06:59 МСК — в `owner_outbox` (доставка слотом night-report 07:15).

### Mini App SPA — «Диспетчерская»
Единый визуальный язык на всех экранах (консолидирован отдельным нарядом после того, как редизайн и старые страницы отчётов разошлись в разные стили): тёплая бумага (`#EFEAE0`/`#FBF8F2`), чернильный текст (`#1C1B18`), кирпично-алый акцент-печать (`#A8321E`), Newsreader + IBM Plex Sans/Mono. Экраны: Главная, Архив, Чат, Наряды, Настройки, Отделы, **Интеграции** (SEC-6), **FORGE/Репозитории**. Телефон/планшет/десктоп — один и тот же источник данных, не отдельные хранилища.

## Команды бота

Живые команды извлекаются из обработчиков `app.mlog` (`starts_with(text, "/...")` и точные `==`)
и гвардятся тестом `tests/test_readme_commands.py`: расхождение live-vs-docs равно нулю в обе стороны.
В бэктиках — точный литерал команды; аргументы указаны после него.

### Служебные и статус

| Команда | Назначение |
|---|---|
| `/start` | приветствие, список департаментов |
| `/help` | справка по командам |
| `/status` | статус системы и департаментов |
| `/office`, `/dept` | веб-панель офиса (ссылки) |
| `/stats` | статистика диалогов |
| `/cost`, `/costs` | расходы по чату |
| `/narads` | последние 10 нарядов |
| `/review` | review-очередь выведенного (approve/decline/undo) |
| `/audit` | последние 20 строк audit-журнала |
| `/brief` | отправить morning brief немедленно |
| `/digest` | вечерняя сводка |
| `/topics` | создать/обновить сайдбар топиков департаментов в личном чате (#818; сообщение в топике уходит профильному отделу без команды) |
| `/calendar` | ближайшие события календаря |
| `/learning` | статистика цикла обучения |

### Департаменты (прямой вызов)

| Команда | Назначение |
|---|---|
| `/yana` | персональный ассистент |
| `/osp`, `/osp deep`, `/osp full`, `/osp wargame` | ОСП: разбор вопроса (режимы глубины, варгейм) |
| `/lz`, `/lz deep`, `/lz osint`, `/lz osint advanced`, `/lz profile` <actor> | Лаборатория знаний: скан, OSINT, профилирование |
| `/lab-watch` | ЛЗ: watchlist-категории — список/статус, add/remove топика (#566) |
| `/lab-score`, `/lab-recalibrate` | ЛЗ: метрики устава (FPR/точность по грейденным ключам, честные пометки «не хватает данных») и калибровка (#559) |
| `/expert` | экспертный департамент |
| `/quickexpert` <тема>, `/deepexpert` <тема> | эксперт: быстрый брифинг (уровень 1), глубокий (уровень 3) |
| `/marketing` | маркетинг |
| `/finance` | финансы |
| `/legal`, `/legal check` <сущность> | юрист; due diligence по сущности |
| `/dev`, `/dev-forge` <запрос> | разработка; запрос в FORGE из dev |
| `/design`, `/design-image` | дизайн; генерация изображения |
| `/qa` | QA |
| `/visual` <type> <source_type> <source_id>, `/visual-card` <id>, `/visual-archive` [фильтр], `/visual-show` <id>, `/visual-template` <type>, `/visual-style`, `/visual-spec` <id>, `/visual-recall` <id> | визуальный департамент: генерация Type 1–5, карточка с автоопределением источника, архив, показ артефакта, шаблоны, стилевой гайд, spec, recall-тест |
| `/visual-image` <prompt> | генерация изображения через визуальный департамент (#637 A2d: маршрут восстановлен — длинный префикс раньше `/visual`) |
| `/engineering` | инженерия |
| `/forge`, `/forge-export` | маршрут в kavalnya; экспорт FORGE-состояния |

### Аналитическая диспетчеризация (маршруты)

| Команда | Маршрут |
|---|---|
| `/analyze`, `/deep`, `/quickanalyze`, `/wargame` | ОСП |
| `/scan` | ЛЗ |
| `/calc`, `/simulate` | инженерия |
| `/campaign`, `/competitors`, `/segment`, `/market-research` | маркетинг |
| `/issue`, `/ci`, `/docs` | dev |

### Маркетинг (рабочие команды)

| Команда | Назначение |
|---|---|
| `/cro` <текст> | рост конверсии |
| `/marketing-ideas` <запрос> | генерация идей |
| `/marketing brand-check` | проверка бренда |
| `/marketing-context`, `/marketing-context set` <json>, `/marketing-context default` | контекст маркетинга |

### FORGE и фабрика

| Команда | Назначение |
|---|---|
| `/newproject` | мастер создания проекта FORGE (форма) |
| `/factory` <запрос> | фабричный заказ |
| `/factory_list` | последние 10 заказов |
| `/factory_deliver`, `/factory_deploy`, `/factory_review` <id> | статус заказа |

### ЛЗ: каналы и мониторы

| Команда | Назначение |
|---|---|
| `/lz channel add` <username> | канал войны в мониторинг osint_ua: живая проверка публичной страницы `t.me/s/<username>` (#741 MON-5), метки #737, сборщик t.me/s |
| `/lz_channel add` <параметры> | добавить канал (общий реестр `lz_channels`) |
| `/lz_channels` | список каналов |
| `/lz_monitor` <тема> | монитор темы |

### Память и обучение

| Команда | Назначение |
|---|---|
| `/remember` <факт> | записать факт в постоянную память |
| `/fix` <текст> | сообщить об ошибке (коррекция) |
| `/good` | записать удачный пример |
| `/rate`, `/rate-yana` <оценка> | оценить ответ Яны |
| `/score` <dept> | оценка департамента |
| `/seam` | шов карточки: таблица замеров и состояния по отделам (#669). Включение отдела: /seam on + отдел — только после замера ok ≥ 80% за 7 дней; выключение: /seam off + отдел, глобальный рубильник: /seam off all |
| `/seam-probe` <dept> | замер хвостов отдела: 20 вопросов, результат придёт отдельным сообщением (#669) |
| `/route-candidates` [N] | сбор кандидатов разметки маршрутизации из истории диалогов (код на проде, по пачке за тик) (#638) |
| `/route-review` | 20 кандидатов на разметку кнопками: подтвердить / исправить / убрать (#638) |
| `/route-set` [freeze v1] | прогресс разметки; фиксация версии с holdout ~30% от 100 утверждённых (#638) |
| `/route-dept` <id> <отдел> | кнопка «другой…»: записать отдел кандидату вручную (#638) |
| `/kk` [on \| off \| <dept> \| dispute id] | тренировочный контур Кавальни: on/off — выключатель; без аргумента — карточка по всем отделам волны; /kk + отдел — карточка отдела с 3 худшими провалами; dispute — пометить исход спорным, балл исключается (#671) |
| `/debrief` [dept] | LLM-анализ корректировок |
| `/quarterly-review` [dept] | ежеквартальный обзор методологии |

### Напоминания и квесты

| Команда | Назначение |
|---|---|
| `/remind`, `/remind once`, `/remind daily`, `/remind weekly`, `/remind yearly`, `/remind del` <id> | напоминания |
| `/quest`, `/quest new`, `/quest send`, `/quest list`, `/quest next`, `/quest approve`, `/quest close`, `/quest status` | квесты |

### Архив

| Команда | Назначение |
|---|---|
| `/archive` [id] | просмотр архива |
| `/autoarchive` <...> | настройки автоархивации |
| `/search` <запрос> | полнотекстовый поиск |

### Модели и бюджет

| Команда | Назначение |
|---|---|
| `/model`, `/model set` <...>, `/model-cost set` <...> | назначение моделей и цен |
| `/budget` <...> | бюджет LLM |

### Админ и безопасность

| Команда | Назначение |
|---|---|
| `/admin` <...> | admin-агент (status и пр.) |
| `/lockdown`, `/unlock` <пароль> | экстренная блокировка / разблокировка |
| `/rate_buttons` on\|off | кнопки оценки «+»/«−» под ответами (режим настройки офиса, №587) |

### Голос, цепочки, прочее

| Команда | Назначение |
|---|---|
| `/voice` | голос: вкл/выкл, мужской/женский |
| `/chain`, `/chain continue` | кросс-департаментная цепочка; режимы parallel/debate (FO-026) |
| `/inject` <...> | инъекция контекста |
| `/verify` <...> | верификация |
| `/shadow` <...> | shadow-прогоны |

## Структура проекта

```
.
├── app.mlog                  # Главный роутер (~4500 строк)
├── bin/mlog                  # Metalogos v0.43.0 бинарник (x86-64, Rust, боевой, ADR-0018/0203; 0.43.0 — плановый релиз-переход (директива владельца 23.12 «Переходим на новый релиз Office и АСС», наряд #851; тег v0.43.0, source commit 0acc0c04, SHA256SUMS verified 365d6d9d, хеш сверен повторным скачиванием артефакта): стенд офиса до выпуска НЕ держали (тело релиза) — стенд-верификация нарядом #851: 0 parse errors app/dept (2 pre-existing warnings), serve-гейт №523 GREEN ([server]-фаза), гвард #604 0 undefined на обоих входах; ценз 8 → 0 (№1140 CLASS 1 loopback-мост + CLASS 2 SQL-шаблонные маркеры — решение владельца 22.12 в #801; PII_EGRESS 5→0, SINK_CLEARANCE 3→0), ребейзлайн BASELINE_app_mlog.txt 8→0 (ужесточение); канарейка самотеста #633 перенесена на derived-SQL лейн (SQL_DYNAMIC, fail-closed negative №1140 «all unchanged»; канарейка-0 «ПДн-литерал в DDL» ретирована — голая строка на SQL-шаблонной позиции теперь trusted template, пробы V1/V2/V3 в #851); mlog test app.mlog --allow-unchecked: 291/291 passed (rc=0, гвард «❌» чист; после перевязки изоляции team-480 ×4 — TeamLoopHumanReset: гард BOT_MAX_ROUNDS_TURN #821 идёт до бюджетных гвардов и ловил счётчик чужих консультаций с TTL 1ч); проба без флага: 290/291 — единственный отказ SINK_CLEARANCE_RUNTIME (print db-производной строки, v2-самопроверка card.mlog, рантайм-гейт №952; на 0.42.0 без флага 0 выполненных — статические гейты отказывали до прогона): флаг остаётся, снятие отдельным нарядом). Предыдущий пин 0.42.0 — плановый релиз-переход (директива владельца 12.12 «Переходи на новый релиз»; тег v0.42.0, source commit 4b1eadbd, SHA256SUMS verified 9fba6295, хеш сверен повторным скачиванием артефакта): ценз ИДЕНТИЧЕН 0.41.0 — 8 содержательных (UD=0 после волны 4 #804; PII 5 + SINK 3 = артефакты #801), BASELINE без изменений; 0 parse errors app/dept; serve-гейт №523 GREEN ([server]-фаза); mlog test app.mlog --allow-unchecked: 290/290 passed (rc=0, гвард «❌» чист); v3-фикстуры n566/n559 ALL PASS (12/18 проверок). Предыдущий пин 0.41.0 — плановый релиз-переход (директива владельца 07.12 «Переходим на новый релиз»; тег v0.41.0, source commit d60c341e, SHA256SUMS verified 8cb6ec98, хеш сверен повторным скачиванием артефакта): окно ZG-линии — №806/B1 (redact-маски "all" больше не деклассифицируют untrusted-решения: 307 UNTRUSTED_DECISION, ребейзлайн BASELINE + наряд #804 (фикc-волна 0.41.x)), №1032 (user-метки + per-sink policy — задел против артефактов #801), №1055/№1057 (query() в destructive-SQL дисциплине), №1033 (encrypt/decrypt несут метку источника; BREAKING authenticate 3-arg — офис не использует), BREAKING №865 (pg_exec_with_grant/ws_broadcast/http_post_stream_open — офис не использует, 0 вхождений); mlog check 0.41.0 локально: 0 parse errors app/dept, 2 pre-existing warnings; mlog test app.mlog --allow-unchecked: 290/290 passed (rc=0, гвард «❌» чист); ценз 8→317 (окно B1/№806 + 2 llm_verifier-egress; PII 5 + SINK 3 — артефакты #801 без изменений). Предыдущий пин 0.40.2 — патч 0.40.1-линии; 0.39.0 — плановый релиз-переход (директива владельца 09.11 «Переходи на новый релиз v0.39.0»; тег v0.39.0, source commit c70e25af, SHA256SUMS verified 8f9b0e20, хеш сверен повторным скачиванием артефакта): финал Phase-8 поезд (waves 76–86, TERMINAL_STOP 13/13, gate_046); №921 vertical-profiles — без [vertical] в манифесте ноль поведенческих мутаций (офис не декларирует); №898-постуре — без изменений с 0.38.3, в проде провайдеры объявлены (llm{} app.mlog); mlog check+audit 0.39.0 локально: 70 passed, 1 pre-existing warning (csrf); предыдущий пин 0.38.3 — внеплановый patch (наряд FOSVED-office-v2#663; тег v0.38.3, source commit 54f8c04, SHA256SUMS verified 4e07d11d, решение владельца 03.11 «офис тоже перейдёт», выпуск 05.11): №915 — serve/mcp-гейты учитывают allow(unchecked_result) в импортируемых модулях (№897 достроен до треугольника check↔run↔serve), №898 — откат №879: call_llm без объявленного провайдера снова громко отказывает, заглушка только по явному флагу (в проде провайдеры объявлены — llm{} app.mlog). Предыдущий пин 0.38.1 (внеплановый patch, наряд FOSVED-office-v2#649; тег v0.38.1, source commit 4f79b31, SHA256SUMS verified 9d1b2f8a, приказ владельца 2026-11-03): тики cron видят allow_carrier (Metalogos-#1735 — на 0.38.0 ночные/утренние тики отказывали IRREVERSIBLE_NO_GRANT). Предыдущий пин 0.38.0 (плановый релиз-переход, наряд FOSVED-office-v2#620; тег v0.38.0, source commit 67b005fe, SHA256SUMS verified da714fd5, приказ владельца 2026-11-01): 0.36.0 — правило capability ADR-0203 (12 carriers отказывают без profile capability { allow_carrier } — декларации в шапках точек входа, три носителя офиса), 0.38.0 — approval-гейт cron_run (в офисе 0 вызовов); 0.35.0 — паспорт моделей (локальных весов нет). Предыдущий пин 0.34.1 (внеплановый fix-релиз №833, fdac4152/0f0f1293, приказ 2026-10-30): №829 — фикс мис-диспетчеризации VM при profile legacy (Metalogos-#1616/#1618), №831 — SQL_DYNAMIC-гейт 5/5 по классификации + гвард идентификаторов db_insert (fail-closed); check-паритет: известные семейства на месте ([PII_EGRESS_OUTPUT] GET /schedules/list — запрет чинить, [BUILTIN_EXPERIMENTAL] db_insert, [SECRET_EGRESS_NETWORK] №781 — audit-события), 0 новых находок на обоих входах; №829 exit: CI-батарея v3 ВОЗВРАЩЕНА на VM-лэйн (--reference снят; окна 0.34.0–0.34.1 по ADR-0197 закрыты), 19/19 на VM, n550v3 — NightSlot-стаб (класс #604, канонка n588_night); №802: profile legacy в test_n550v3/test_n588_night ОСТАЁТСЯ (sink-clearance), стаб call_python в forge1-9v3 ОСТАЁТСЯ (№799/№800); grammar rev 1 без смены; 0 parse errors app/dept, фактическая версия bin/mlog)
├── bin/mlog-0271             # Metalogos 0.27.1 (260a33a) — прошлый-хороший, тест-гвард (ADR-0015)
├── VERSION                   # runtime-генерируется при буте из RENDER_GIT_COMMIT; коммит в git — снимок последнего деплоя
├── llm_proxy.py              # Тонкий фасад-сборщик (FO-008), точка входа
├── proxy/                    # 37 модулей, ~17700 строк — вся логика LLM-прокси
│   ├── core.py                    # Flask-приложение, auth, конфиг
│   ├── providers.py                # 8 LLM-провайдеров (kimi, deepseek, zai, groq, cerebras, glm, openai, anthropic), фейловер
│   ├── budget.py, shadow.py        # Бюджетный контроль, канареечная оценка
│   ├── guardian.py                 # Permission-matrix (FO-015)
│   ├── mcp_server.py               # Memory-MCP офиса наружу (FO-021)
│   ├── forge_backup.py, forge_secrets.py  # Резервный контур и ключи FORGE
│   ├── chain_parallel.py, chain_durable.py  # Fan-out+debate, durable-степы
│   ├── lz_github.py, lz_sources.py, news.py # Источники данных ЛЗ
│   ├── dialog.py, compaction.py    # История диалога, компакция контекста
│   ├── owner_profile.py, reports.py, kg.py  # Профиль владельца, отчёты, граф знаний
│   └── routes_core/admin/sched/tail.py      # HTTP-роуты по назначению
├── reverse_proxy.py          # Маршрутизатор запросов
├── entrypoint.sh             # Docker-запуск (3 процесса)
├── Dockerfile                # ubuntu:24.04, зависимости из requirements.txt
├── secrets_crypto.py         # Шифрование секретов (SEC-5)
├── auto_enricher.py          # Обогащение отчётов (бейджи, таблицы, markdown→HTML)
├── llm_verifier.py           # Верификация ответов моделей
├── doc_extract.py            # Извлечение текста из документов
├── guardian_base.json        # Базовая политика прав (FO-015)
├── report_css.txt            # CSS для страниц отчётов (устаревающий стиль)
├── dept/
│   ├── yana.mlog, osp.mlog, lz.mlog, expert.mlog, marketing.mlog,
│   │   finance.mlog, legal.mlog, dev.mlog, design.mlog, qa.mlog,
│   │   visual.mlog, engineering.mlog, kavalnya.mlog, admin.mlog
│   ├── forge.mlog            # Контур разработки FORGE (~1800 строк)
│   ├── forge_model.mlog      # Модель данных FORGE
│   ├── forge_create_bridge.mlog  # Мост создания FORGE-задач
│   ├── chain.mlog            # Кросс-департаментные цепочки
│   ├── scheduler.mlog        # Cron-планировщики
│   ├── schedules.mlog        # Реестр заданий владельца (SSOT, наряд №419)
│   ├── narad.mlog, quest.mlog, templates.mlog  # Наряды, квесты, шаблоны
│   ├── miniapp.mlog          # Форматирование отчётов
│   └── utils.mlog, context.mlog, handlers_fallback.mlog
├── library/                  # Профили департаментов (.md) — основной источник
├── departments/               # Декларативные профили (frontmatter) — младший слой
├── mcp_servers/
│   ├── github/, filesystem/  # Встроенные MCP-серверы
├── skills_index/              # Индексы скиллов
├── config/                    # Приоритеты моделей/провайдеров по департаментам
├── miniapp/                   # Telegram WebApp SPA (единый файл index.html + assets)
├── memories/                  # FosvedMemory — типизированная память
├── lib/                       # fosved_memory.py
└── docs/                      # FOIP-предложения, аудит веток, параметры ОСП
```

## База данных (≈140 таблиц)

Основные группы:

- **Диалог и обучение**: `dialog_history`, `adapt_corrections`, `error_patterns`, `debriefs`
- **Метрики и аудит**: `dept_metrics`, `token_usage`, `audit_log`, `daily_stats`, `session_log`, `trace_log`, `rate_limits`
- **Архив**: `dept_archive`, `channel_archive`, `miniapp_responses`, `miniapp_notes`
- **Admin / граф знаний**: `admin_reports`, `admin_findings`, `admin_proposals`, `knowledge_graph`, `knowledge_edges`
- **ОСП**: `analysis`, `asymmetric_bet`, `indicator`, `watchlist_item`, `brier_score_log`, `calibration_curve_point`, `research_source`, `dept_verification`
- **ЛЗ**: `lz_monitors`, `lz_telegram_channels`, `lz_github_updates`, `scan_logs`
- **FORGE** (15 таблиц): `forge_projects`, `forge_repos`, `forge_tasks`, `forge_stages`, `forge_briefs`, `forge_remarks`, `forge_finding_decisions`, `forge_gates`, `forge_previews`, `forge_runs`, `forge_project_secrets`, `forge_customer_data`, `forge_step_config`, `forge_whitelist`, `forge_edit_stats`
- **Отделы**: `dev_tasks`, `campaign_verifications`, `legal_assessments`, `training_sessions`, `marketing_ideas`, `visual_artifacts`, `visual_templates`, `design_tokens`, `style_evolution`
- **Прочее**: `narads`, `factory_orders`, `quests`, `quest_files`, `quest_checkpoints`, `system_settings`, `secrets_store`, `webhook_dedup`, `yana_events`, `yana_delegation_log`, `yana_forgetting_incidents`, `chain_steps`

## Быстрый старт

```bash
git clone https://github.com/ShkodnikAI/FOSVED-office-v2.git
cd FOSVED-office-v2
```

Создать `.env` (см. `.env.example` за полным списком):
```
TELEGRAM_BOT_TOKEN=ваш_токен_бота
OWNER_TELEGRAM_ID=ваш_telegram_id
LOCKDOWN_PASSWORD=ваш_пароль
CRON_SECRET=ваш_секрет
SECRETS_MASTER_KEY=ключ_для_шифрования_секретов
ZAI_API_KEY=ваш_ключ
DEEPSEEK_API_KEY=ваш_ключ
# ... остальные ключи провайдеров, GitHub-токен для FORGE-зеркалирования
```

Docker:
```bash
docker build -t fosved .
docker run -p 10000:10000 --env-file .env fosved
```

## Правило деплой-целостности

> **app.mlog, bin/mlog, entrypoint.sh и env-переменные Render меняются только согласованным набором.** Частичный перенос (cherry-pick одного файла) запрещён — бинарник, mlog-грамматика и entrypoint-гейты образуют атомарный юнит. Нарушение этого правила неоднократно приводило к падению прода — от рассинхронизации db-роутов до молчаливого игнорирования `.dockerignore` нужного файла зависимостей.

## Staging-стенд FO-050 (dogfood_staging.mlog)

Стенд `fosved-office-v2-staging` — dogfood-контур на Render free-плане
(`MLOG_ENTRY=dogfood_staging.mlog`, `METALOGOS_SERVE_BACKEND=interpreter`).
Ожидаемая физиология free-плана (office#604 — это НЕ дефекты): **без диска** —
на каждом старте/деплое БД пустая, все данные стенда эфемерны; **без токенов** —
скилл-контекст департаментов пуст (в env нет `GITHUB_TOKEN_SKILLS` и прочих;
добавление токена — только отдельным решением владельца); правки `docs/**`
стенд не пересобирают (Build Filter, включён владельцем 27.10). Обе точки
входа (`app.mlog` и `dogfood_staging.mlog`) замкнуты семантически — CI-гвард
`mlog check --root` не пропускает паттерн, определённый только в одном входе
(класс #604: шов LZLlm живёт в общем модуле `dept/lz_seam.mlog`).

## Как добавить задание в офис (нативный cron, наряд №419)

Планировщик офиса — нативный cron Metalogos; реестр заданий владельца —
`dept/schedules.mlog` (SSOT). **Внесение задания = правка файла → деплой.**

1. Открой `dept/schedules.mlog` и добавь запись в `SchedulesRegistry()`:

   ```
   { name: "my-task", cron: "30 10 * * *", tz: "Europe/Moscow",
     target: "MySlotPattern", catch_up: "run_once", enabled: false }
   ```

   - `cron` — стандартные 5 полей, **время в Москве (MSK = UTC+3)**; `10 30 * * *` = 10:30 МСК.
   - `target` — имя zero-arg паттерна (он обязан существовать: `scheduler.mlog`, `app.mlog` или модуль в `dept/`); бутстрап громко отказывает неизвестной цели (`FAIL(...)`).
   - **Новые записи — `enabled: false`**; включение — отдельная правка (владелец включает сознательно).
2. Разовое задание (напоминание-задание): вместо `cron` укажи `at: <unix-epoch seconds>`.
   Расчёт момента: `date -d "2026-10-01 15:00 +0300" +%s`. Доставка — через
   `remind` в `ReminderCheck`; бутстрап не дублирует то же сообщение и пропускает
   прошедшие моменты.
3. Деплой (merge → Render). При старте `entrypoint.sh` вызывает
   `/schedules/bootstrap` — реестр перерегистрируется идемпотентно по `target`:
   неизменные задания получают `KEEP` (история `run_count`/`last_run` сохраняется),
   изменённые — `REMOVE-STALE`+`ADD`, выключенные — `REMOVE`.
4. Проверка без рестарта (№425: секрет в URL — только percent-кодированным:
   0.21 и Flask декодируют query, литеральный '+' сырой вставкой даёт 403):
   `curl -sG "https://<адрес-вашего-сервиса>/schedules/list" --data-urlencode "secret=$CRON_SECRET"`
   — стор + сверка с реестром; `.../schedules/bootstrap` с тем же
   `--data-urlencode` — ручной перезапуск бутстрапа; `POST
   .../schedules/create|remove` — точечные правки поверх стора (та же
   CRON_SECRET-авторизация, что у `/cron/*`).
5. HTTP-роуты `/cron/*` остаются ручным/аварийным триггером; двойной запуск в
   одном окне безопасен (дедуп №418).

Подробности и статус перехода прод на 0.21 — `docs/render-dashboard.md`,
секция «Native cron Metalogos». **Статус (наряд №422, первый прод-бут на
0.21 от 2026-09-22):** прод работает на 0.21; entrypoint дополнительно ставит
`METALOGOS_HTTP_ALLOW_PRIVATE=1` (SSRF-гвард 0.21 по умолчанию резал
штатный loopback-канал mlog → LLM-прокси), бутстрап нативного реестра
ретраится трижды, version-чек ходит с INTERNAL_API_TOKEN. Тела диалоговых
роутов (`/webhook/telegram`, `/repos/task`, `/cron/night-tick`) вынесены в
паттерны: route-исполнитель 0.21 теряет mut-контекст в ветвлениях
(апстрим-репорт в Metalogos). Известный апстрим-ложняк аудита — эвристика
SECRETS («sk_» совпадает внутри «task_id»/«risk_level», нужен word-boundary).

Дополнение (наряд №423, 2026-09-22): `CRON_SECRET` оставлен без ротации
(решение владельца — периметр приватный; компенсация — access-лог прокси
маскирует `secret=`/`token=`/`password=` значения фильтром
`QuerySecretMasker`, гвард `tests/test_proxy_log_masking.py`; триггеры
пересмотра — в docs/render-dashboard.md). 403 на `/cron/morning` в бут-логе —
рассинхрон секрета между URL cron-job.org и env Render (диагноз пробой на
реальном 0.21: совпадение даёт 200, пустой env даёт 403, отсутствие в
allowlist даёт громкий 500; деталей — docs/render-dashboard.md, §№423).

Дополнение (наряд №424, 2026-09-22): живая проба прода нашла оверрайд
`METALOGOS_ENV_ALLOWLIST` из дашборда Render, затирающий дефолт entrypoint:
env("CRON_SECRET") читался, а env("INTERNAL_API_TOKEN") давал 500
ENV_NOT_PERMITTED — `/version` лежала. Entrypoint теперь держит ценз env()
как нижнюю границу (guard доливает отсутствующие имена к любому оверрайду)
и печатает эффективный список в бут-лог; гвард
`tests/test_env_allowlist_guard.py`. Владельцу: переменную из дашборда
удалить (или оставить только как дополнение); деталей —
docs/render-dashboard.md, §№424.

## Технологический стек

| Компонент | Технология |
|---|---|
| Ядро | Metalogos 0.30.0 (Rust DSL, ~500 встроенных функций: файлы, exec с песочницей, MCP-клиент, нативная графика — chart/diagram, PDF, typed memory + recall + forget/retain-ttl, label-lattice + гранты, timeseries-домен, full statement-kind taint-инференс, security-by-default: семантический гейт run/serve №523, file-ingest gate/env-гейты/serve-контекст, VM-паритет операторов сравнения №629 fail-closed, compile-time отказы №617; прошлый-хороший 0.27.1 вендорен, запасной путь 0.20 удалён 03.11 (решение владельца, #645: провал guard-пробы entrypoint — громкий отказ), см. entrypoint guard-переход, ADR-0005/0006/0007/0008/0009/0012/0015/0017/0018) |
| Прокси-слой | Python 3.12 + Flask, разбит на пакет `proxy/` (37 модулей) |
| База данных | SQLite, ≈140 таблиц (живая база data/fosved.db) |
| Голос STT | Whisper |
| Голос TTS | edge-tts |
| LLM | 8 провайдеров, бюджетный контроль, канареечная (shadow) оценка |
| MCP | Клиент (stdio) + собственный Memory-MCP сервер наружу |
| Контейнер | Docker (ubuntu:24.04), зависимости из `requirements.txt` |
| Интерфейс | Telegram Bot API + WebApp SPA + FORGE веб-панель |

## Качество

Smoke-джоб в CI — локальный подъём фасада перед мержем. Стресс-тест: статический анализ кода. Проверка синхронности зависимостей: `python3 scripts/audit_deps.py`.

## Лицензия

MIT

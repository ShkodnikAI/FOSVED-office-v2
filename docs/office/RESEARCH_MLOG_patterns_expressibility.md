# RESEARCH-MLOG-1 (#825): паттерны моста — выразимость контрактами Metalogos DSL офиса

Наряд #825 (P3, research-only), диспатч #826 дорожка W п.9. Рефрейм черновика
«M2» под офис: модули офиса — это Metalogos DSL (`app.mlog`, `dept/*.mlog`,
27 модулей), значит вопрос «какие паттерны выразимы контрактами/типами DSL» —
офисный вопрос. Источники паттернов: анализ моста telegram-muse-bridge
(fail-closed allowlist, UNKNOWN send state, approval-gate, DEAD_LETTER) и
фичи Bot API 2026 (ephemeral approvals, топики — уже закрыты нарядами
#819/#818 в python/mlog-слоях).

Границы наряда: **ноль** изменений компилятора/VM Metalogos, **ноль** изменений
поведения офиса — только отчёт и рекомендации. Заявки на патч DSL владельцу —
п.4; наряды в Metalogos- не заводим самовольно.

## 1. Инвентаризация: где паттерны «прошиты» сегодня

Живой код: `app.mlog` (v0.43.0 контура офиса), 27 `dept/*.mlog`, `proxy/*`.

| Паттерн | Где сейчас | Слой и видимость |
|---|---|---|
| **UNKNOWN send state** (запрет вслепую дублировать отправку) | `proxy/ingress_queue.py` — `send_ledger.jsonl` (окно 24 ч), врезка в шлюз `/tg-api` (`routes_core.py` ~:756–780) | python runtime-гвард. Для mlog исход неотличим от FAILED: конверт шлюза `{ok:false}` без различения причины |
| **fail-closed канал / allowlist** | `app.mlog` `GroupRouter` (WAKE/AMBIENT/DROP, kv-allowlists `group_router_users/chats/ambient_depts` — пустые = всё DROP) + `WebhookBody` owner-check, `RequireInternalAuth` (itok), LOCKDOWN | DSL-идиома. Параллельные runtime-гварды: reverse_proxy (loopback-only), Guardian FO-015, белый список `/tg-api`, `CALL_PYTHON_ALLOWED` |
| **approval-gate** («что требует явного ДА владельца в момент исполнения») | `proxy/approval.py` — tamper-proof: payload_hash (canonical SHA-256), TTL 30 мин, single-use CONSUMED, ephemeral 10.2 + fallback | python. mlog — только диспетчер кнопок `approval:<id>:approve\|deny` (`app.mlog` callback-ветка). DSL-гейты в dept — **мягкие**: `kavalnya KKCheckOwnerApproval` (kv), `design RunPreApprovalGate` (чеклист), `lz` Tier-3 (call_llm-опрос) — tamper-proof ни один |
| **DEAD_LETTER** (долговечная очередь с ручным разбором отказов) | `proxy/ingress_queue.py` — файловая машина состояний RECEIVED→PENDING→PROCESSING→DONE/RETRY→DEAD_LETTER + `dead_letter.jsonl` | python-only; mlog не видит (delivery_fn — python-колбэк) |

## 2. Поверхность DSL, с которой сверялась выразимость

Живые примитивы в `app.mlog`/`dept/*.mlog`: `pattern` с типизацией параметров
(String/Dict) и возвратом; `let`/`let mut`; `each`; `kv_get`/`kv_set`;
`query`/`db_execute`/`db_execute_with_grant(grant_issue(...))` — grant-эффекты
доступа к БД; `AuditLog`; `OutboxPut`; `TryVal`/`try` (ошибки как значения
«()»); `redact(..., "hash_only"/"all")` (taint/хэш-сравнения);
`call_python` (белый список модулей/функций); `http_post` (env-taint-ценз);
`call_llm`; `starts_with`/`contains`/`ct_eq`/`length`/`trim`/`substring`;
`json_get`/`json_encode`/`parse_json`; `now()`; (PoC-поверхность:
`cron_add`/`cron_run`, `approval_issue` — см. п.3).

## 3. Оценка выразимости по каждому паттерну

### 3.1 UNKNOWN send state — **не выразимо сейчас как контракт**

Данные (статус SENT/FAILED/UNKNOWN + окно 24 ч) могли бы жить в kv, но:
- канонического payload_hash в DSL нет — `redact(..., "hash_only")` хэширует
  строку, но не каноникализирует JSON (sort_keys/separators), а конверт
  `json_encode` не гарантирует порядок ключей;
- прунинг окна требует пересборки записей — без атомарности;
- главное: **контракт неотличим снаружи** — конверт шлюза `/tg-api` не
  раскрывает статус (UNKNOWN от FAILED для mlog одинаковы), а контракт
  «тип результата отправки обязан включать UNKNOWN» — это тип шлюза,
  не DSL-тип.

**Рекомендация:** остаётся runtime-гвардом (`ingress_queue.py` — правильное
место). Заявка на патч DSL НЕ подаётся. Видимость UNKNOWN для mlog, если
понадобится, — простое python-расширение конверта шлюза (поле `send_status`),
отдельная заявка владельцу; не заводится этим отчётом.

### 3.2 fail-closed канал — **выразимо сейчас, идиома**

`GroupRouter` — уже DSL: пустой kv-allowlist → DROP по умолчанию; решение
WAKE/AMBIENT/DROP по полям update zero-token; DROP-журнал — python-эндпоинт
(разделение ответственности: решение — DSL, журнал — runtime). Чего DSL не
даёт: компайл-тайм гарантии «каждый новый ingress-путь обязан пройти
роутер» — исчерпывающей типизации входов нет, защита держится конвенцией
вызова из `WebhookBody` + гвард-тестами (`tests/test_n822_group_router.py`).

**Рекомендация:** патч DSL не нужен — идиома читаема и тестируема; новые
ingress-пути знакомить через тот же паттерн «гвард в WebhookBody + тест».

### 3.3 approval-gate — **не выразимо сейчас (tamper-proof)**

PoC-аудит Metalogos v0.39.0 (`docs/projects/metalogos/audit_2026-11-12/pocs/
4_capability/c05.mlog`) показал: примитив `approval_issue` существует, но
допускает **самоподтверждение** (модуль сам выдаёт себе approval на
`cron_run` — «c05 passes» в таблице аудита), т.е. owner-consent он не даёт.
Tamper-proof-семантика (canonical payload_hash — подмена параметров после
одобрения детектируется; TTL; single-use consume; ephemeral-доставка
кнопок) — за пределами DSL-поверхности.

**Рекомендация:** сейчас — `proxy/approval.py` (правильное место) +
mlog-диспетчер кнопок; мягкие DSL-гейты dept остаются для UX-контроля, не
как security. **Единственная заявка на патч DSL** из этого исследования:
типизированный эффект `approval` с proof-of-owner (закрыть самоподтверждение,
как закрыл grant-модель `grant_issue`). Подаётся владельцу решением —
см. п.4; наряд в Metalogos- НЕ заводится.

### 3.4 DEAD_LETTER — **не выразимо сейчас**

Персистентной очереди с атомарными переходами (flock/fsync), backoff-ретраями
и потолком попыток в DSL нет: kv — не машина состояний, cron-примитивов
оживления с backoff нет, файловой атомарности нет. Это транспорт-слой.

**Рекомендация:** остаётся runtime-гвардом (`ingress_queue.py`). Патч DSL
(durable-queue эффект) НЕ рекомендуется: не вычислительная семантика —
DSL не должен расти в транспорт.

## 4. Сводная таблица и решения владельца

| Паттерн | Выразимость | Рекомендация | Заявка на патч DSL |
|---|---|---|---|
| UNKNOWN send state | не выразимо сейчас | runtime-гвард в python | нет (возможна только заявка на python-расширение конверта `/tg-api` при потребности видимости) |
| fail-closed канал | **выразимо — идиома** | продолжать DSL-идиому GroupRouter; новые ingress — через гвард+тест | нет |
| approval-gate | не выразимо (tamper-proof) | python approval.py + mlog-диспетчер | **да — единственная**: типизированный эффект approval с proof-of-owner (закрытие самоподтверждения) |
| DEAD_LETTER | не выразимо сейчас | runtime-гвард в python | нет (не рекомендуется) |

Решение владельца по заявке (п.3.3) этим отчётом автоматически НЕ запрашивается:
таблица фиксирует позицию для решения (слово владельца — как в #819 D3).
Двух других «нужен патч DSL» в исследовании не возникло — рекомендация
«не заводить» зафиксирована выше.

## Честный объём

- research-only: ноль правок компилятора/VM, ноль правок поведения офиса
  (единственный дифф репозитория — этот файл);
- источники: живой код офиса (app.mlog, 27 dept-модулей, proxy/*) и PoC-аудит
  Metalogos v0.39.0 (docs/projects/metalogos/audit_2026-11-12);
- оценка привязана к поверхности DSL v0.39–0.42: появление типизированных
  эффектов/контрактов в будущих версиях — переоценить таблицу;
- «выразимость» оценивалась по наблюдаемой поверхности примитивов, не по
  внутренностям компилятора; глубина — идентификация паттерна и вердикт,
  без прототипов (границы наряда).

Refs #825, диспатч #826.

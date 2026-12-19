"""FO-008: LLM-провайдеры — цепочки фолбэка, circuit breaker, токенная экономика.

Вырезано из llm_proxy.py вербатим (стренглер, шаг 1; наряд #68, стоп-гейт SG-F2).
Единый HTTP-клиент — requests (блокирующий код). Модуль не знает о Flask-роутах.
"""
import os
import threading
import time
import uuid
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import requests as http_requests

from proxy.core import (
    log,
    get_secret,
    _query,
    _log_error,
    _write_llm_trace,
    DB_PATH,
    CFG_DIR,
    DEPT_NAMES,
)

# FO-022 (#88): free-tier intelligence — failure buckets, квоты 429 (quota.mjs),
# long-cooldown notFound/forbidden. Односторонний импорт: resilience не знает
# о providers (skip-предикат вызывается отсюда).
from proxy.resilience import (  # noqa: F401
    classify_failure as _classify_failure,
    note_rate_limited as _note_rate_limited,
    note_long_cooldown as _note_long_cooldown,
    provider_skipped as _resilience_skipped,
    trace_fallback_event as _trace_fallback,
)

# FO-016 (#82): полный конвейер компакции — budget + prune + summarize +
# offload — в proxy/compaction.py. Импорт односторонний: compaction НЕ
# импортирует providers (разрыв цикла — summarize_fn передаётся параметром).
from proxy.compaction import (  # noqa: F401
    compact_context,
    get_context_budget,
    PROVIDER_CONTEXT_LIMITS,
    TOOL_OUTPUT_DIR,
    restore_tool_output,
    cleanup_tool_output_files,
    estimate_tokens as _estimate_tokens,
)

def _qwen_base_url():
    """№586 A.1: база Qwen (OpenAI-совместимый режим DashScope).
    Международный регион по умолчанию; китайский — через QWEN_BASE_URL
    (Render env: https://dashscope.aliyuncs.com/compatible-mode/v1)."""
    return os.environ.get("QWEN_BASE_URL", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1")


# ──────────────────────────── PROVIDERS ────────────────────────────
PROVIDERS = {
    "zai": {"url": "https://api.z.ai/api/paas/v4/chat/completions", "env_key": "ZAI_API_KEY", "format": "openai", "timeout": 120},
    "deepseek": {"url": "https://api.deepseek.com/v1/chat/completions", "env_key": "DEEPSEEK_API_KEY", "format": "openai", "timeout": 120},
    "groq": {"url": "https://api.groq.com/openai/v1/chat/completions", "env_key": "GROQ_API_KEY", "format": "openai", "timeout": 120},
    "anthropic": {"url": "https://api.anthropic.com/v1/messages", "env_key": "ANTHROPIC_API_KEY", "format": "anthropic", "timeout": 120},
    "openai": {"url": "https://api.openai.com/v1/chat/completions", "env_key": "OPENAI_API_KEY", "format": "openai", "timeout": 120},
    "cerebras": {"url": "https://api.cerebras.ai/v1/chat/completions", "env_key": "CEREBRAS_API_KEY", "format": "openai", "timeout": 120},
    # №586 A.1: Qwen (Alibaba DashScope, OpenAI-совместимый режим); регион — QWEN_BASE_URL
    "qwen": {"url": _qwen_base_url() + "/chat/completions", "env_key": "QWEN_API_KEY", "format": "openai", "timeout": 120},
}

# №715 KEYS-2 (решение владельца 12.11 по #708): Grok и NVIDIA удалены из
# цепочки провайдеров. Префиксы моделей остаются в детекции (_provider_for_model),
# чтобы запрос к удалённому провайдеру получал ГРОМКИЙ отказ, а не тихий
# переход на другого провайдера цепочки.
REMOVED_PROVIDERS = {
    "grok": "провайдер удалён решением владельца 12.11 (#708/#715)",
    "nvidia": "провайдер удалён решением владельца 12.11 (#708/#715)",
}

TOKEN_COSTS = {
    "zai": {"input": 0.5, "output": 1.5}, "deepseek": {"input": 0.14, "output": 0.28},
    "groq": {"input": 0.0, "output": 0.0},
    "anthropic": {"input": 3.0, "output": 15.0}, "openai": {"input": 2.5, "output": 10.0},
    "cerebras": {"input": 0.0, "output": 0.0},
    # #727 KEYS-3: kimi выведен из реестра — цена оставлена для учёта
    # исторических usage-строк (живого пути вызова нет: PROVIDER_URLS и
    # ветка маршрутизации сняты)
    "kimi": {"input": 0.6, "output": 2.5},
    # №586 A.1: оценка по публичному прайсу DashScope intl (qwen-plus class) — уточнить по тарифу
    "qwen": {"input": 0.4, "output": 1.2},
}

# Some providers count prompt + max_tokens against a per-minute token budget
# and reject the request outright (Groq answers 413). Cap the ask per provider.
PROVIDER_MAX_TOKENS = {
    "groq": 2048,
}

# ──────────────────────────── CIRCUIT BREAKER ────────────────────────────
class CircuitBreaker:
    """Per-provider circuit breaker: opens after N consecutive failures,
    resets after reset_after_ms. Half-open allows 1 probe request."""
    def __init__(self, threshold=3, reset_after_ms=60000, half_open_requests=1):
        self.threshold = threshold
        self.reset_after_ms = reset_after_ms
        self.half_open_requests = half_open_requests
        self._state = {}  # provider -> {failures: int, opens_at: float, half_open_remaining: int}
        self._lock = threading.Lock()

    def _get(self, provider):
        if provider not in self._state:
            self._state[provider] = {"failures": 0, "opens_at": 0, "half_open_remaining": self.half_open_requests}
        return self._state[provider]

    def can_call(self, provider):
        with self._lock:
            s = self._get(provider)
            if s["failures"] < self.threshold:
                return True
            # Circuit is open
            if time.time() * 1000 < s["opens_at"] + self.reset_after_ms:
                return False
            # Reset period elapsed -> half-open
            s["half_open_remaining"] = self.half_open_requests
            return True

    def record_success(self, provider):
        with self._lock:
            s = self._get(provider)
            s["failures"] = 0
            s["opens_at"] = 0

    def record_failure(self, provider):
        with self._lock:
            s = self._get(provider)
            s["failures"] += 1
            if s["failures"] >= self.threshold:
                s["opens_at"] = time.time() * 1000
                log.warning(f"CircuitBreaker OPEN for {provider} ({s['failures']} consecutive failures)")

    def status(self):
        with self._lock:
            result = {}
            for p, s in self._state.items():
                if s["failures"] < self.threshold:
                    result[p] = "closed"
                elif time.time() * 1000 < s["opens_at"] + self.reset_after_ms:
                    result[p] = "open"
                else:
                    result[p] = "half-open"
            return result

_breaker = CircuitBreaker(threshold=3, reset_after_ms=60000)

# ──────────────────────────── COMBO CHAINS ────────────────────────────
# Each combo is an ordered list of (provider, [models]) tuples.
# call_llm walks the chain: for each provider, try each model until one works.
COMBO_CHAINS = {
    "fosved-free": [
        ("groq", ["openai/gpt-oss-20b"]),
        ("cerebras", ["gpt-oss-120b"]),
        ("deepseek", ["deepseek-chat"]),
    ],
    "fosved-standard": [
        ("deepseek", ["deepseek-chat"]),
        ("zai", ["glm-4.6", "glm-4-plus"]),
        ("groq", ["openai/gpt-oss-20b"]),
        ("cerebras", ["gpt-oss-120b"]),
    ],
    "fosved-deep": [
        ("deepseek", ["deepseek-chat"]),
        ("zai", ["glm-4.6"]),
        ("groq", ["openai/gpt-oss-20b"]),
        ("cerebras", ["gpt-oss-120b"]),
        ("anthropic", ["claude-sonnet-4-20250514"]),
    ],
    "fosved-fusion": [
        ("deepseek", ["deepseek-chat"]),
        ("zai", ["glm-4.6"]),
        ("groq", ["openai/gpt-oss-20b"]),
        ("cerebras", ["gpt-oss-120b"]),
        ("anthropic", ["claude-sonnet-4-20250514"]),
    ],
}

# Map task types to combos (same logic as old TASK_COMBOS, but native)
_TASK_COMBO_MAP = {
    'status': 'fosved-free', 'help': 'fosved-free', 'rate': 'fosved-free',
    'good': 'fosved-free', 'fix': 'fosved-free', 'remember': 'fosved-free',
    'learning': 'fosved-free', 'audit': 'fosved-free', 'voice_confirm': 'fosved-free',
    'dept_standard': 'fosved-standard', 'chain': 'fosved-standard', 'debrief': 'fosved-standard',
    'osp_deep': 'fosved-deep', 'osp_full': 'fosved-deep', 'lz_deep': 'fosved-deep',
    'chain_heavy': 'fosved-deep', 'admin_analyze': 'fosved-deep',
    'osp_fusion': 'fosved-fusion', 'redteam': 'fosved-fusion', 'counter_forecast': 'fosved-fusion',
}


_FREE_DEPTS = {'yana'}


def _combo_for_task(dept, command='', depth=2):
    """Select combo based on task type, dept, and analysis depth."""
    if command in _TASK_COMBO_MAP:
        return _TASK_COMBO_MAP[command]
    if depth >= 4:
        return 'fosved-fusion'
    elif depth >= 3:
        return 'fosved-deep'
    elif dept in _FREE_DEPTS:
        return 'fosved-free'
    else:
        return 'fosved-standard'

# ──────────────────────────── TOKEN COMPRESSION ────────────────────────────
_COMPRESSION_MAX_TOKENS = 64000  # ~128K chars (conservative estimate: 1 token ~ 2 chars for Russian)
_COMPRESSION_KEEP_SYSTEM = True


def _compaction_summarize(summary_prompt):
    """Дешёвая модель для summarize-компакции (race-пул: groq → cerebras).
    Передаётся в compact_context как summarize_fn (разрыв цикла импортов)."""
    try:
        res = _call_single_provider("groq", "openai/gpt-oss-20b", summary_prompt, route="compaction",
                                    dept="system", max_tokens=1024, is_internal=True)
        if res and res.get("reply"):
            return res
    except Exception as e:
        log.warning(f"compaction: groq summarize failed: {e}")
    try:
        return _call_single_provider("cerebras", "gpt-oss-120b", summary_prompt, route="compaction",
                                     dept="system", max_tokens=1024, is_internal=True)
    except Exception as e:
        log.warning(f"compaction: cerebras summarize failed: {e}")
        return None


def _compress_messages(messages, dept='yana'):
    """DEPRECATED (FO-016): совместимость для старых импортов.
    Раньше — rolling summary по порогу 64k; теперь полный конвейер
    compact_context (budget + offload + prune + summarize).
    Returns (compressed_messages, tokens_saved_estimate)."""
    msgs, stats = compact_context(messages, dept, summarize_fn=_compaction_summarize)
    return msgs, max(stats["tokens_before"] - stats["tokens_after"], 0)


def _call_single_provider(provider_name, model, messages, dept='yana', max_tokens=4096, is_internal=False, route=''):
    """Call a single provider+model. Returns result dict or None.
    This is the low-level primitive used by both combo chains and direct calls.

    #602 (shadow): каждая точка выхода пишет строку учётной ленты по ключам
    (proxy/usage_by_key.record_call) — метаданные вызова, ключ ТОЛЬКО маской;
    ошибки учёта глотаются самим учётом и поведение вызова не меняют."""
    prov = PROVIDERS.get(provider_name)
    if not prov:
        # #602 shadow: отказ тоже в ленте (негативный контроль А)
        try:
            from proxy.usage_by_key import record_call
            record_call(provider_name, "(unknown)", "(no provider)", dept, route, False, "no_provider", 0)
        except Exception as e:  # noqa: BLE001
            log.debug(f"[usage_by_key] early record failed: {e}")
        return None
    api_key = get_secret(prov["env_key"])
    if not api_key:
        try:
            from proxy.usage_by_key import record_call
            record_call(provider_name, prov["env_key"], "(no key)", dept, route, False, "no_key", 0)
        except Exception as e:  # noqa: BLE001
            log.debug(f"[usage_by_key] early record failed: {e}")
        return None
    if not _breaker.can_call(provider_name):
        log.debug(f"CircuitBreaker: skipping {provider_name} (open)")
        try:
            from proxy.usage_by_key import record_call
            record_call(provider_name, prov["env_key"], mask_key(api_key), dept, route, False, "breaker_open", 0)
        except Exception as e:  # noqa: BLE001
            log.debug(f"[usage_by_key] early record failed: {e}")
        return None

    _trace_start = time.monotonic()
    _trace_id = uuid.uuid4().hex[:16]
    _trace_ok = False
    _trace_err = None
    _trace_bucket = None

    try:
        # FO-018: температура департамента из departments/<dept>.md (дефолт 0.7 — прежний хардкод)
        try:
            from proxy.departments import temperature_for
            _dept_temp = temperature_for(dept)
        except Exception:
            _dept_temp = 0.7
        if prov["format"] == "openai":
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            body = {"model": model, "messages": messages, "temperature": _dept_temp, "max_tokens": max_tokens}
        else:  # anthropic
            sys_msg = ""
            user_msgs = []
            for m in messages:
                if m["role"] == "system":
                    sys_msg = m["content"]
                else:
                    user_msgs.append(m)
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
            body = {"model": model, "max_tokens": max_tokens, "system": sys_msg, "messages": user_msgs}

        # FO-022: env-redact перед upstream — taint-инвариант: секреты (поля
        # *_API_KEY/... и литеральные значения известных секретов) не уходят
        # к LLM-провайдеру. Общий модуль с FO-021 (proxy/redact.py).
        try:
            from proxy.redact import redact_obj as _redact_obj
            body = _redact_obj(body)
        except Exception as e:
            _log_error(f"payload redact failed (отправка без redact): {e}", dept=dept, kind="redact_error")

        # #829 PROXY-PIN-1 (п.3): агрегатный счётчик upstream-запросов цикла
        # (включая ретраи и race-дубли); is_internal (пробы/внутренние) не
        # считаются — это не трафик агентов. Учёт не роняет вызов.
        if not is_internal:
            try:
                from proxy.route_pins import note_request
                note_request()
            except Exception as e:  # noqa: BLE001 — учёт не роняет вызов
                log.debug(f"[route-pins] note_request failed: {e}")
        # #829 (п.4): redirect НЕ следует (allow_redirects=False) — тело и
        # авторизация не должны уезжать на другой хост (эталон hydra relay).
        resp = http_requests.post(prov["url"], headers=headers, json=body,
                                  timeout=prov["timeout"], allow_redirects=False)
        resp.raise_for_status()
        data = resp.json()

        if prov["format"] == "openai":
            reply = data["choices"][0]["message"]["content"]
            finish_reason = data["choices"][0].get("finish_reason")
            t_in = data.get("usage", {}).get("prompt_tokens", 0)
            t_out = data.get("usage", {}).get("completion_tokens", 0)
        else:
            reply = data["content"][0]["text"]
            finish_reason = data.get("stop_reason")
            t_in = data.get("usage", {}).get("input_tokens", 0)
            t_out = data.get("usage", {}).get("output_tokens", 0)

        # Обрубленный по лимиту длины ответ — не принимаем как успех, тем же
        # принципом, что пустой ответ (FO-022, ниже). Найдено по реальному
        # инциденту (владелец, 2026-09-19): гонка провайдеров брала первого
        # ЗАВЕРШИВШЕГОСЯ без проверки полноты. Первая версия фикса ошибочно
        # ограничивала проверку списком из 6 "глубоких" отделов
        # (yana/admin/osp/lz/expert/engineering) — владелец прямо поправил:
        # "не выдумывай, отчёты ВСЕХ отделов обрезаются". Проверка снята со
        # всех отделов без исключения — обрубленный ответ вреден для любого
        # отдела одинаково, не только для тех, что формально считаются
        # "глубокими". openai formats: "length"; anthropic: "max_tokens".
        #
        # ГРАНИЦА ЗАЩИТЫ (ADR-0010, #399 A.1): эта проверка стоит ТОЛЬКО на
        # Python-пути (auto-memorize, мини-экшены, call_python-вызовы).
        # Нативный call_llm отделов (блок llm {} в app.mlog, провайдеры
        # Metalogos) сюда НЕ приходит — там действует апстрим-лимит 1024
        # токена, сигнала обрезки нет. Снятие — после апстрим-релиза
        # Metalogos-#757: max_tokens в llm{} + видимый finish_reason (#399 A.2,
        # гейт: #757 выпущен И #401 закрыт).
        if finish_reason in ("length", "max_tokens"):
            _breaker.record_success(provider_name)  # сам провайдер жив, не штрафуем его circuit breaker
            log.warning(f"LLM truncated: provider={provider_name} model={model} dept={dept} "
                        f"finish_reason={finish_reason} reply_chars={len(reply)} — отклонено, не принято как успех")
            _write_llm_trace({
                "trace_id": _trace_id,
                "ts": datetime.now(timezone.utc).isoformat(),
                "gen_ai.system": provider_name,
                "gen_ai.request.model": model,
                "gen_ai.usage.input_tokens": t_in,
                "gen_ai.usage.output_tokens": t_out,
                "latency_ms": round((time.monotonic() - _trace_start) * 1000),
                "dept": dept,
                "ok": False,
                "error": f"truncated: {finish_reason}",
                "failure_bucket": "truncated",
                "is_internal": is_internal,
            })
            _trace_bucket = "truncated"
            return None

        # FO-022: пустой ответ = отказ (bucket empty), а не успех —
        # иначе цепь примет пустышку и клиент получит ничего.
        if not reply or not str(reply).strip():
            _breaker.record_failure(provider_name)
            log.warning(f"LLM empty reply: provider={provider_name} model={model}")
            _trace_bucket = "empty"
            _write_llm_trace({
                "trace_id": _trace_id,
                "ts": datetime.now(timezone.utc).isoformat(),
                "gen_ai.system": provider_name,
                "gen_ai.request.model": model,
                "gen_ai.usage.input_tokens": 0,
                "gen_ai.usage.output_tokens": 0,
                "latency_ms": round((time.monotonic() - _trace_start) * 1000),
                "dept": dept,
                "ok": False,
                "error": "empty reply",
                "failure_bucket": _trace_bucket,
                "is_internal": is_internal,
            })
            return None

        _breaker.record_success(provider_name)
        _trace_ok = True

        if not is_internal:
            costs = TOKEN_COSTS.get(provider_name, {"input": 1, "output": 1})
            cost = t_in * costs["input"] / 1_000_000 + t_out * costs["output"] / 1_000_000
            now = datetime.utcnow().isoformat()
            try:
                _query("INSERT INTO token_usage (provider,model,input_tokens,output_tokens,cost_usd,dept,created_at) VALUES (?,?,?,?,?,?,?)",
                       (provider_name, model, t_in, t_out, round(cost, 6), dept, now))
            except Exception as e:
                _log_error(f"token_usage insert failed: {e}", dept=dept, kind="metrics_loss")
            finally:
                from proxy.budget import invalidate as budget_invalidate
                budget_invalidate()  # FO-024: счётчик дня — по каждой записи
            log.info(f"LLM ok: provider={provider_name} model={model} dept={dept} "
                     f"t_in={t_in} t_out={t_out} reply_chars={len(reply)} reply_head={reply[:120]!r}")

        # FO-004: write JSONL trace (OTel GenAI semantic conventions)
        _write_llm_trace({
            "trace_id": _trace_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "gen_ai.system": provider_name,
            "gen_ai.request.model": model,
            "gen_ai.response.model": data.get("model", model),
            "gen_ai.usage.input_tokens": t_in,
            "gen_ai.usage.output_tokens": t_out,
            "latency_ms": round((time.monotonic() - _trace_start) * 1000),
            "dept": dept,
            "ok": True,
            "is_internal": is_internal,
            "reply_chars": len(reply) if reply else 0,
        })

        return {"reply": reply, "provider": provider_name, "model": model, "tokens_in": t_in, "tokens_out": t_out}
    except Exception as e:
        _breaker.record_failure(provider_name)
        _trace_err = str(e)[:200]
        # FO-022: категоризация отказа (failure buckets) + реакция фолбэка.
        _resp = getattr(e, "response", None)
        _status = getattr(_resp, "status_code", None)
        _body_text = ""
        if _resp is not None:
            try:
                _body_text = _resp.text[:2000]
            except Exception as e2:
                log.debug(f"429 body read failed: {e2}")
        if isinstance(e, http_requests.exceptions.Timeout):
            _kind = "timeout"
        elif isinstance(e, http_requests.exceptions.ConnectionError):
            _kind = "conn"
        elif _resp is not None:
            _kind = "http"
        else:
            _kind = None
        # секретные значения не попадают в трейсы (taint-инвариант FO-022)
        try:
            from proxy.redact import redact_values_in_text as _rvit
            _trace_err = _rvit(_trace_err)[:200]
        except Exception as e2:
            log.debug(f"trace redact failed: {e2}")
        _trace_bucket = _classify_failure(status_code=_status, error_text=f"{_trace_err} {_body_text[:300]}", kind=_kind)
        if _status == 429:
            try:
                _note_rate_limited(provider_name, model, body_text=_body_text,
                                   headers=dict(getattr(_resp, "headers", {}) or {}))
            except Exception as e2:
                log.warning(f"quota note failed: {e2}")
        if _trace_bucket in ("notFound", "forbidden"):
            _note_long_cooldown(provider_name, f"{_trace_bucket}: {_trace_err}")
        log.warning(f"LLM fail: provider={provider_name} model={model} bucket={_trace_bucket} err={_trace_err}")
        # FO-004: trace the failure too
        _write_llm_trace({
            "trace_id": _trace_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "gen_ai.system": provider_name,
            "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": 0,
            "gen_ai.usage.output_tokens": 0,
            "latency_ms": round((time.monotonic() - _trace_start) * 1000),
            "dept": dept,
            "ok": False,
            "error": _trace_err,
            "failure_bucket": _trace_bucket,
            "is_internal": is_internal,
        })
        return None
    finally:
        # #602 shadow (негативный контроль А): каждый выход из вызова — строка
        # учётной ленты; невалидный ключ (upstream 401/403 → bucket "forbidden")
        # попадает как отказ, не проходит мимо. Секрет — только маской
        # (негативный контроль Б); ошибки учёта глотаются самим учётом.
        try:
            from proxy.usage_by_key import record_call, mask_key
            record_call(provider_name, prov["env_key"], mask_key(api_key), dept, route,
                        _trace_ok, (_trace_bucket if not _trace_ok else None),
                        (time.monotonic() - _trace_start) * 1000)
        except Exception as _uk_err:  # noqa: BLE001 — shadow: не роняем вызов
            log.debug(f"[usage_by_key] shadow record failed: {_uk_err}")

# ──────────────────────────── CONFIG LOADING ────────────────────────────
_cfg_cache = {"priority_provider": "zai", "priority_model": None, "overrides": {}}

def _load_cfg():
    try:
        p = CFG_DIR / "priority_provider.txt"
        if p.exists(): _cfg_cache["priority_provider"] = p.read_text().strip().split()[0]
    except Exception as e: log.warning(f"[config] priority_provider read failed: {e}")
    try:
        p = CFG_DIR / "priority_model.txt"
        if p.exists(): _cfg_cache["priority_model"] = p.read_text().strip()
    except Exception as e: log.warning(f"[config] priority_model read failed: {e}")
    # #292: сначала чистим кэш оверрайдов — сброс/изменение override-файла
    # должен снимать кэш без рестарта (пустой файл = оверрайда нет)
    _cfg_cache["overrides"] = {}
    for dept in DEPT_NAMES:
        try:
            p = CFG_DIR / f"override_{dept}.txt"
            if p.exists():
                val = p.read_text().strip()
                if val:
                    _cfg_cache["overrides"][dept] = val
        except Exception as e: log.warning(f"[config] override_{dept} read failed: {e}")
    _cfg_cache["_mtimes"] = _cfg_files_mtime_snapshot()

# №586 C.3: mtime-кэш override_*/priority_* — запись /model из бота (файл пишет
# mlog напрямую) действует без рестарта; проверка не чаще раза в 5 с.
_CFG_RELOAD_INTERVAL_S = 5.0


def _cfg_files_mtime_snapshot():
    """№586 C.3: mtime-снимок override_*/priority_* (None = файла нет)."""
    snap = {}
    names = ["priority_provider.txt", "priority_model.txt"] + [f"override_{d}.txt" for d in DEPT_NAMES]
    for n in names:
        try:
            p = CFG_DIR / n
            snap[n] = p.stat().st_mtime_ns if p.exists() else None
        except OSError:
            snap[n] = None
    return snap


def _maybe_reload_cfg():
    """№586 C.3: перечитать конфиг, если mtime override_*/priority_* изменился.
    Проверка не чаще раза в _CFG_RELOAD_INTERVAL_S (5 с)."""
    now = time.monotonic()
    if now - _cfg_cache.get("_last_check", 0.0) < _CFG_RELOAD_INTERVAL_S:
        return
    _cfg_cache["_last_check"] = now
    if _cfg_files_mtime_snapshot() != _cfg_cache.get("_mtimes"):
        _load_cfg()


_load_cfg()  # стартовый прогон — после объявления всех хелперов кэша


def _dept_override_models(dept):
    """№586 C.1: назначенные модели отдела из override_<dept>.txt (построчно).
    Формат файла НЕ меняется — его читает и mlog-цепь (GetModelFallbackChain)."""
    raw = _cfg_cache["overrides"].get(dept)
    if not raw:
        return []
    return [ln.strip() for ln in str(raw).splitlines() if ln.strip() and not ln.strip().startswith("#")]


def _split_explicit_model(model):
    """№586 A.2: явная форма «провайдер:модель» (например qwen:qwen-plus) →
    (провайдер, модель без префикса). Если провайдер не из PROVIDERS или
    модель после двоеточия пуста — (None, model) без изменений."""
    if ":" in model:
        prov, rest = model.split(":", 1)
        if prov in PROVIDERS and rest:
            return prov, rest
    return None, model


def _provider_for_model(model):
    """FO-025: детекция провайдера по алиасу модели (единая точка —
    используется прямым вызовом call_llm и shadow-зеркалом).
    №586 A.2: сначала явная форма «провайдер:модель» (если провайдер из
    PROVIDERS); затем префиксы в порядке, где gpt-oss проверяется РАНЬШЕ gpt
    (gpt-oss-* — cerebras, openai/gpt-oss-* — groq; прежний порядок отправлял
    gpt-oss в OpenAI), добавлены qwen; ветки kimi/moonshot и sakana нет (#727: kimi выведен;
    установка sakana отменена владельцем 21.11 — ролей не передавал)."""
    explicit, rest = _split_explicit_model(model)
    if explicit:
        return explicit
    provider = _cfg_cache["priority_provider"]
    # порядок важен (№586 A.2): gpt-oss и openai/gpt-oss раньше gpt
    if model.startswith("gpt-oss"):
        provider = "cerebras"
    elif model.startswith("openai/gpt-oss"):
        provider = "groq"
    elif model.startswith("gpt"):
        provider = "openai"
    elif model.startswith("qwen"):
        provider = "qwen"
    elif model.startswith("claude"):
        provider = "anthropic"
    elif model.startswith("deepseek"):
        provider = "deepseek"
    elif model.startswith("grok"):
        # №715 KEYS-2: провайдер удалён — ветка оставлена СОЗНАТЕЛЬНО,
        # чтобы детекция возвращала «grok» и вызывающая сторона могла
        # дать громкий отказ (REMOVED_PROVIDERS), а не тихий фолбэк.
        provider = "grok"
    elif model.startswith("glm"):
        provider = "zai"
    elif model.startswith("llama") or model.startswith("mixtral") or model.startswith("gemma"):
        provider = "groq"
    elif model.startswith("nvidia/"):
        # №715 KEYS-2: см. ветку grok выше — детекция без тихого фолбэка
        provider = "nvidia"
    elif model.startswith("zai-glm"):
        provider = "cerebras"
    return provider


def _call_llm_impl(dept, messages, model_override=None, combo=None, command='', depth=2, chat_id=None, tools=None, max_tokens=None):
    """Тело call_llm (FO-025: вынесено, чтобы зеркало вешалось снаружи).

    Call LLM via native combo chain with circuit breaker and context compaction.

    Flow:
    0. FO-024: budget enforcement (soft 80% alert / hard 100% econom / stop 120%)
    0b. #827 BUDGET-1: мягкое исчерпание Hydra-стиля (счётчики в контекст,
        финальный вызов без инструментов, резерв +2, обрыв после потолка)
    1. FO-016: compact context if over budget (offload → prune → summarize)
    2. Select combo chain (or use model_override for direct single-provider call)
    3. Walk the chain: for each (provider, odels]), try each model until one works
    4. Circuit breaker skips providers with recent consecutive failures
    5. If combo chain exhausted, fall back to legacy priority-provider ordering
    """
    # 0. FO-024: enforcement бюджета ДО любой точки расхода. admin и аварийные
    # команды не стопятся (см. proxy/budget.py). stop → честный отказ департаменту.
    # №586 C.3: перед этим — mtime-перечитка override_*/priority_* (запись /model
    # из бота пишет файл напрямую, кэш Python обязан обновиться без рестарта).
    try:
        _maybe_reload_cfg()
    except Exception as e:  # noqa: BLE001 — перечитка не должна ронять вызов
        _log_error(f"cfg mtime reload failed: {e}", dept=dept, kind="cfg_reload")
    try:
        from proxy.budget import enforce as budget_enforce
        bstate = budget_enforce(dept, command=command)
    except Exception as e:  # бюджет не должен ронять вызовы LLM
        _log_error(f"budget enforce failed: {e}", dept=dept, kind="budget_enforce")
        bstate = {"state": "unknown"}
    if bstate.get("state") == "stop":
        return {"reply": ("[Budget] Суточный бюджет департамента исчерпан (>120%). "
                          "Вызовы остановлены до ролловера дня (UTC). "
                          "Аварийные команды (/status /budget /admin) живы."),
                "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
                "budget_state": "stop"}

    # 0b. #827 BUDGET-1: мягкое исчерпание (эталон hydra step_budget +
    # FORCE_ANSWER): бюджет не рвёт работу агента, а доводит её до ответа.
    # Счётчики 0/50/75/90/95% и финальная пометка — в контекст агента
    # (system-роль, до компакции: блок проходит её насквозь — system-роли
    # prune/summarize не трогают); финальный вызов не пропускает инструменты
    # (fail-closed); жёсткий потолок = исчерпание + 2 вызова, после — обрыв.
    # Слой fail-open: отказ soft-слоя не роняет вызов (гвард как у enforce).
    try:
        from proxy.budget_soft import budget_gate as _budget_soft_gate
        soft = _budget_soft_gate(dept, bstate, messages, tools=tools)
    except Exception as e:  # noqa: BLE001 — soft-слой не роняет вызовы LLM
        _log_error(f"budget soft gate crashed: {e}", dept=dept, kind="budget_soft")
        soft = {"inject": [], "final": False, "cutoff": False, "tools": tools,
                "trace": None}
    if soft.get("cutoff"):
        from proxy.budget_soft import CUTOFF_REPLY as _BUDGET_CUTOFF_REPLY
        return {"reply": _BUDGET_CUTOFF_REPLY,
                "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
                "budget_state": "stop", "budget_cutoff": "reserve_exhausted"}
    if soft.get("inject"):
        from proxy.budget_soft import inject_system_blocks
        messages = inject_system_blocks(messages, soft["inject"])
    tools = soft.get("tools")
    _soft_final = bool(soft.get("final"))

    # 0c. #829 PROXY-PIN-1: пины маршрута (модель + output-cap) и агрегатный
    # гейт цикла (--max-requests) — часть политики Guardian, стоят рядом с
    # budget.enforce/budget_soft и не обходят их. Отказ самой проверки —
    # fail-open (гвард класса #581): пины не роняют вызов при своей ошибке.
    try:
        from proxy.route_pins import enforce_route_policy
        _pin_reject = enforce_route_policy(dept, model_override, max_tokens,
                                           command=command)
    except Exception as e:  # noqa: BLE001 — проверка не должна ронять вызов
        _log_error(f"route pins check failed (пины пропущены): {e}", dept=dept, kind="route_pins")
        _pin_reject = None
    if _pin_reject is not None:
        return _pin_reject
    # #829: валидированный агентский output-cap и пин маршрута сужают дефолты
    # маршрута ниже; потолок провайдера PROVIDER_MAX_TOKENS применяется
    # в точках вызова как раньше. model_override=None и max_tokens=None —
    # поведение прежнее (дефолты маршрута, пин только сужает).
    try:
        from proxy.route_pins import output_cap_for
        _pin_cap = output_cap_for(dept)
    except Exception:  # noqa: BLE001
        _pin_cap = None
    _agent_cap = None
    if max_tokens is not None:
        try:
            _agent_cap = max(int(max_tokens), 1)
        except (TypeError, ValueError):
            _agent_cap = None

    # 1. FO-016: компакция контекста (наряд #82) — offload → prune → summarize.
    # Бюджет = флор окон провайдеров combo-цепи − резерв ответа (compaction.py);
    # полные метрики конвейера — в трейсах FO-004 (event=compaction).
    combo_pre = combo if combo is not None else _combo_for_task(dept, command=command, depth=depth)
    chain_pre = COMBO_CHAINS.get(combo_pre, COMBO_CHAINS["fosved-standard"])
    messages, comp_stats = compact_context(messages, dept, chain=chain_pre,
                                           summarize_fn=_compaction_summarize,
                                           chat_id=chat_id)
    compression_saved = max(comp_stats["tokens_before"] - comp_stats["tokens_after"], 0)

    # FO-018: модель департамента из departments/<dept>.md (если не задан явный override)
    # №586 C.1: НО раньше неё — назначенные отделу модели (Mini App / TG /model):
    # иерархия — назначение из Mini App/бота → model: из departments/<dept>.md → combo.
    # FO-024 (запрет прохода №586): при hard ≥100% эконом-модель важнее назначения —
    # обход назначенных не выполняется (hard-блок ниже уже подменил model_override).
    _override_models = _dept_override_models(dept) if model_override is None else []
    if _override_models and bstate.get("state") != "hard":
        _ov_fails = []
        for _m in _override_models:
            _eprov, _mmodel = _split_explicit_model(_m)
            _prov = _eprov or _provider_for_model(_mmodel)
            # №715 KEYS-2: назначение отдела на удалённый провайдер — громкая
            # запись и пропуск этой модели (не тихий обход другим провайдером).
            if _prov in REMOVED_PROVIDERS:
                _log_error(f"override на удалённый провайдер: dept={dept} model={_m} ({_prov})",
                           dept=dept, kind="provider_removed")
                log.warning(f"[override] dept={dept}: модель {_m} на удалённом провайдере {_prov} — пропуск (№715)")
                _ov_fails.append(f"{_m} ({REMOVED_PROVIDERS[_prov]})")
                continue
            _res = _call_single_provider(_prov, _mmodel, messages, dept=dept,
                                         max_tokens=_agent_cap, route="override", tools=tools)
            if _res and _res.get("reply"):
                if compression_saved > 0:
                    _res["compression_saved"] = compression_saved
                if _soft_final:
                    _res["budget_final"] = True
                log.info(f"[override] dept={dept}: ответ от {_prov}/{_mmodel} (назначение отдела, №586 C.1)")
                return _res
            _ov_fails.append(f"{_prov}/{_mmodel}")
        # №586 C.2: режим «только эти модели» — фолбэк в combo запрещён
        _only = False
        try:
            _only = (CFG_DIR / f"override_{dept}.only").exists()
        except Exception:  # noqa: BLE001
            _only = False
        if _only:
            _detail = ", ".join(_ov_fails)
            log.warning(f"[override] dept={dept}: only-режим, назначенные недоступны: {_detail}")
            return {"reply": (f"Назначенные модели отдела {dept} недоступны: {_detail}. "
                              "Фолбэк на общие цепи отключён (режим «только эти модели»)."),
                    "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
                    "override_only": True}
        log.warning(f"[override] dept={dept}: назначенные недоступны ({', '.join(_ov_fails)}), прежний маршрут")

    if model_override is None:
        try:
            from proxy.departments import model_for
            model_override = model_for(dept)
        except Exception as e:
            log.warning(f"[departments] model_for({dept}) failed, combo as usual: {e}")

    # FO-024 (hard ≥100%): эконом-режим — модель = последний элемент fallback-цепи
    # (самая дешёвая, зеркало GetModelFallbackChain), heavy-модели deny.
    if bstate.get("state") == "hard":
        model_override = bstate.get("econom_model") or model_override
        log.info(f"[budget] hard≥100% dept={dept}: econom model={model_override}")

    # 2. If model_override is set, do direct single-provider call
    if model_override:
        # Единая детекция провайдера (FO-025: helper переиспользует shadow).
        # №586 A.2: явная форма «провайдер:модель» уходит провайдеру БЕЗ префикса.
        _eprov, _mmodel = _split_explicit_model(model_override)
        provider = _eprov or _provider_for_model(_mmodel)
        # №715 KEYS-2: запрос к удалённому провайдеру — ГРОМКИЙ отказ,
        # не тихий переход на другого провайдера цепочки.
        if provider in REMOVED_PROVIDERS:
            _log_error(f"запрос к удалённому провайдеру: dept={dept} model={model_override} ({provider})",
                       dept=dept, kind="provider_removed")
            log.warning(f"[provider-removed] dept={dept}: {model_override} — {REMOVED_PROVIDERS[provider]}")
            return {"reply": f"[Oshibka] Модель {model_override} недоступна: "
                            f"{REMOVED_PROVIDERS[provider]}. Укажите модель живого провайдера.",
                    "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0,
                    "removed_provider": provider}
        result = _call_single_provider(provider, _mmodel, messages, dept=dept,
                                       max_tokens=_agent_cap, route="direct", tools=tools)
        if result and result.get("reply"):
            if compression_saved > 0:
                result["compression_saved"] = compression_saved
            if _soft_final:
                result["budget_final"] = True
            return result
        # If direct call failed, fall through to combo chain
        log.warning(f"Direct call failed for {provider}/{model_override}, falling back to combo chain")

    # 3. Select combo
    if combo is None:
        combo = _combo_for_task(dept, command=command, depth=depth)

    # 4. Walk combo chain — race first 2 providers in parallel, then sequential fallback
    chain = COMBO_CHAINS.get(combo, COMBO_CHAINS["fosved-standard"])
    # Parallel race: launch first 2 (provider, model) pairs concurrently
    race_entries = []
    for prov_name, models in chain:
        if not _breaker.can_call(prov_name):
            continue
        for model in models:
            # FO-022: квота 429 / long-cooldown (notFound/forbidden) → пара вычеркнута
            skip_reason = _resilience_skipped(prov_name, model)
            if skip_reason:
                log.info(f"[resilience] skip {prov_name}/{model}: {skip_reason}")
                continue
            max_tok = 16384  # владелец, 2026-09-20: "не выдумывай, отчёты ВСЕХ отделов обрезаются" — единый бюджет для всех, не только для 6 "глубоких"
            cap = PROVIDER_MAX_TOKENS.get(prov_name)
            if cap:
                max_tok = min(max_tok, cap)
            # #829: пин output-cap маршрута и валидированный агентский cap сужают
            if _pin_cap:
                max_tok = min(max_tok, _pin_cap)
            if _agent_cap:
                max_tok = min(max_tok, _agent_cap)
            race_entries.append((prov_name, model, max_tok))
            if len(race_entries) >= 2:
                break
        if len(race_entries) >= 2:
            break

    if len(race_entries) >= 2:
        def _race_call(entry):
            prov_name, model, max_tok = entry
            return _call_single_provider(prov_name, model, messages, dept=dept, max_tokens=max_tok, route="race")
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {pool.submit(_race_call, e): e for e in race_entries}
                for fut in as_completed(futures, timeout=30):
                    try:
                        result = fut.result(timeout=25)
                        if result and result.get("reply"):
                            if compression_saved > 0:
                                result["compression_saved"] = compression_saved
                            if _soft_final:
                                result["budget_final"] = True
                            result["combo"] = combo
                            log.info(f"Race winner: {result.get('provider')}/{result.get('model')}")
                            return result
                    except Exception:
                        continue
        except Exception:
            pass  # Fall through to sequential

    # Sequential fallback for remaining chain entries (skip already-raced)
    raced_set = {(p, m) for p, m, _ in race_entries}
    for prov_name, models in chain:
        if not _breaker.can_call(prov_name):
            continue
        for model in models:
            if (prov_name, model) in raced_set:
                continue
            # FO-022: квота 429 / long-cooldown → пара вычеркнута
            skip_reason = _resilience_skipped(prov_name, model)
            if skip_reason:
                log.info(f"[resilience] skip {prov_name}/{model}: {skip_reason}")
                continue
            max_tok = 16384  # владелец, 2026-09-20: "не выдумывай, отчёты ВСЕХ отделов обрезаются" — единый бюджет для всех, не только для 6 "глубоких"
            cap = PROVIDER_MAX_TOKENS.get(prov_name)
            if cap:
                max_tok = min(max_tok, cap)
            # #829: пин output-cap маршрута и валидированный агентский cap сужают
            if _pin_cap:
                max_tok = min(max_tok, _pin_cap)
            if _agent_cap:
                max_tok = min(max_tok, _agent_cap)
            result = _call_single_provider(prov_name, model, messages, dept=dept, max_tokens=max_tok, route="combo:" + combo_pre)
            if result and result.get("reply"):
                if compression_saved > 0:
                    result["compression_saved"] = compression_saved
                if _soft_final:
                    result["budget_final"] = True
                result["combo"] = combo
                return result

    # 5. Fallback: legacy priority-provider ordering (all providers, priority first)
    log.warning(f"Combo chain '{combo}' exhausted, falling back to legacy ordering")
    # FO-022: событие исчерпания цепи в трейс — причина фолбэка читается за 10 секунд
    _trace_fallback("combo_chain", "exhausted", "chain_exhausted", combo=combo, dept=dept)
    priority = _cfg_cache["priority_provider"]
    fallback_model = _cfg_cache["overrides"].get(dept) or _cfg_cache["priority_model"] or "glm-4.6"
    order = [p for p in [priority] + [k for k in PROVIDERS if k != priority] if p in PROVIDERS]
    last_err = None
    for prov_name in order:
        if not _breaker.can_call(prov_name):
            continue
        if _resilience_skipped(prov_name, fallback_model):
            log.info(f"[resilience] skip legacy {prov_name}/{fallback_model}")
            continue
        use_model = fallback_model
        # Auto-adapt model to provider
        if prov_name == "anthropic" and use_model.startswith("gpt"):
            use_model = "claude-sonnet-4-20250514"
        elif prov_name == "deepseek" and not use_model.startswith("deepseek"):
            use_model = "deepseek-chat"
        elif prov_name == "groq" and not any(m in use_model for m in ("openai/gpt-oss", "llama", "mixtral", "gemma")):
            use_model = "openai/gpt-oss-20b"
        elif prov_name == "cerebras" and not use_model.startswith("gpt-oss"):
            use_model = "gpt-oss-120b"
        fb_max = PROVIDER_MAX_TOKENS.get(prov_name, 4096)
        # #829: пин output-cap маршрута и валидированный агентский cap сужают
        if _pin_cap:
            fb_max = min(fb_max, _pin_cap)
        if _agent_cap:
            fb_max = min(fb_max, _agent_cap)
        result = _call_single_provider(prov_name, use_model, messages, dept=dept, max_tokens=fb_max, route="fallback")
        if result and result.get("reply"):
            if compression_saved > 0:
                result["compression_saved"] = compression_saved
            if _soft_final:
                result["budget_final"] = True
            return result
        last_err = f"{prov_name}/{use_model}"

    return {"reply": f"[Oshibka] Vse providery nedostupny (combo={combo}): {last_err}", "provider": None, "model": None, "tokens_in": 0, "tokens_out": 0}


def call_llm(dept, messages, model_override=None, combo=None, command='', depth=2, chat_id=None, tools=None, max_tokens=None):
    """FO-025: публичная точка вызова LLM — после основного вызова дублирует
    трафик shadow-кандидату (если настроен shadow_<dept>), НЕ меняя ответ.
    Ответ кандидата никому не уходит; метрики — парные trace-записи.
    #827: tools — инструменты вызова (граница прокси); на финальном вызове
    (исчерпание бюджета) гейт не пропускает их fail-closed (budget_soft)."""
    started = time.monotonic()
    result = _call_llm_impl(dept, messages, model_override=model_override,
                            combo=combo, command=command, depth=depth,
                            chat_id=chat_id, tools=tools, max_tokens=max_tokens)
    try:
        from proxy.shadow import maybe_shadow
        latency_ms = (time.monotonic() - started) * 1000
        maybe_shadow(dept, messages, result, main_latency_ms=latency_ms)
    except Exception as e:
        # гард-рейл наряда: shadow не может повлиять на основной ответ
        _log_error(f"shadow hook failed: {e}", dept=dept, kind="shadow_error")
    return result

# ──────────────────────────── IMAGE GENERATION ─────────────────────────────

_ZAI_CONFIG_PATHS = ['/etc/.z-ai-config', os.path.expanduser('~/.z-ai-config'), '.z-ai-config']
_ZAI_CONFIG = None


def _load_zai_config():
    """Load z-ai SDK config (baseUrl, apiKey, headers) from file."""
    global _ZAI_CONFIG
    if _ZAI_CONFIG is not None:
        return _ZAI_CONFIG
    for p in _ZAI_CONFIG_PATHS:
        try:
            with open(p, 'r') as f:
                cfg = json.load(f)
                _ZAI_CONFIG = cfg
                log.info(f"z-ai config loaded from {p}")
                return cfg
        except (FileNotFoundError, json.JSONDecodeError):
            continue
    log.warning("z-ai config not found in any search path")
    return None


def _zai_headers():
    """Build headers dict for z-ai API calls."""
    cfg = _load_zai_config()
    if not cfg:
        return None
    h = {
        'Content-Type': 'application/json',
        'Authorization': f"Bearer {cfg.get('apiKey', '')}",
        'X-Z-AI-From': 'Z',
    }
    if cfg.get('chatId'):
        h['X-Chat-Id'] = cfg['chatId']
    if cfg.get('userId'):
        h['X-User-Id'] = cfg['userId']
    if cfg.get('token'):
        h['X-Token'] = cfg['token']
    return h


_IMG_DIR = os.path.join(DB_PATH, 'generated_images')
_ALLOWED_SIZES = ('1024x1024', '768x1344', '864x1152', '1344x768', '1152x864', '1440x720', '720x1440')


def _generate_image(prompt, size='1024x1024'):
    """Call z-ai image generation API and return (local_path, error)."""
    if size not in _ALLOWED_SIZES:
        size = '1024x1024'
    headers = _zai_headers()
    if not headers:
        return None, 'z-ai config not found'
    cfg = _load_zai_config()
    url = f"{cfg['baseUrl']}/images/generations"
    payload = {'prompt': prompt, 'size': size}
    try:
        # Step 1: request generation
        log.info(f"Image generation request: {prompt[:80]}...")
        resp = http_requests.post(url, json=payload, headers=headers, timeout=120,
                              allow_redirects=False)  # #829 п.4: redirect не следует
        resp.raise_for_status()
        data = resp.json()
        images = data.get('data', [])
        if not images:
            return None, 'API returned no images'
        image_url = images[0].get('url', '')
        if not image_url:
            return None, 'API returned no image URL'
        # Step 2: download the generated image
        img_resp = http_requests.get(image_url, timeout=60)
        img_resp.raise_for_status()
        # Step 3: save locally
        os.makedirs(_IMG_DIR, exist_ok=True)
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        fname = f"img_{ts}_{uuid.uuid4().hex[:6]}.jpg"
        fpath = os.path.join(_IMG_DIR, fname)
        with open(fpath, 'wb') as f:
            f.write(img_resp.content)
        log.info(f"Image saved: {fpath} ({len(img_resp.content)} bytes)")
        return fpath, None
    except Exception as e:
        log.error(f"Image generation failed: {e}")
        return None, str(e)

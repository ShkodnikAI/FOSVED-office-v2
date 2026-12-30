"""ПРОЕКТ тулзы `detect_audio_language` для fosved-media (наряд #865, B.3).

СТАТУС: проект, НЕ подключён к серверу — прод-путь закрыт до допуска по
MCP-ACCESS-1 (#862, запись media: классы exec + domain_data, approved:false —
вердикт владельца не проставлен). Точка интеграции (при допуске):
mcp_servers/media, tools/call — тулза возвращается по тому же контракту,
что остальные тулзы media.

Эталон: dkaraush/tinyasr @ c2e03f26442ab2e4b9e14c3919a85eede2f86d84
(>= ded454fb — Apache-2.0; ниже пина GPL-3.0 — не использовать). tinylid —
LID-модель 3,9 MiB того же пина (79 классов: коды ISO 639-1 + варианты
вроде ku-Sorani; фактический count модели на пине — 79, наряд называл 78).
CLI-обёрт tinylid_cli (см. tinylid_cli.c рядом с этим файлом / отчёт
наряда #865) собирается из пина: cargo build --release --features c-api;
бинарник и модели НЕ в репо — пути только из env.

Контракт (наследует media, №268):
  - тулза НИКОГДА не бросает: отказ {"ok": false, "error": ...} (isError=false,
    чтобы диагностика не терялась в mlog-try);
  - весь вывод — недоверенные данные (taint UserInput №268): mlog-сторона
    обязана прогонять через redact() до попадания в промпты;
  - stdout тулзы — только JSON (здесь — dict результата); поля — по
    фактическому API обёртки B.1: уверенность `p` пишем как есть (float),
    без речи `lang` = None (честная пустота, не угадывание).

Границы (честно):
  - tinylid — АУДИО-LID: язык определяется по звуку, не по тексту и не по
    URL; разметка языка текстовых источников — вне этой тулзы;
  - заявленная точность не принималась: замер наряда #865 (B.2) — реальная
    речь EN 1/1 верно (p=0.88); синтетика espeak-ng 2/6 по top1 predict —
    синтетика НЕ доказательство пригодности (урок #864 повторяется);
    RU/UK на реальной речи — «не подтверждено» до корпуса владельца;
  - без VAD модель угадывает и на тишине/шуме (uz на тишине p=0.15):
    режим тулзы всегда с Silero VAD (no_speech → честный null);
  - 79 языков != все языки; модель пина 30.12 — снимок API 0.1.0
    (bus factor 1: единственный автор), судьба зависит от #864;
  - модель tinylid 3,9 MiB + VAD 2,1 MiB на диске; пик RSS процесса
    LID ~29 MiB; латентность ~0.15-0.25 с на файл (замер B.2, x86_64).
"""
import json
import os
import subprocess


MAX_INPUT_BYTES = 64 * 1024 * 1024      # лимит входного WAV (64 MiB ≈ 34 мин 16k mono)
DEFAULT_TIMEOUT_S = 120                 # секунд на процесс LID
LID_BIN_ENV = "FOSVED_TINYLID_BIN"      # путь к CLI-обёрту tinylid_cli (пин c2e03f26)
MODELS_DIR_ENV = "FOSVED_ASR_MODELS_DIR"  # тот же каталог моделей, что у #864


def _fs_root():
    """Корень песочницы документов — тот же источник, что у filesystem-сервера."""
    env = os.environ.get("FOSVED_MCP_FS_ROOT", "")
    if env.strip():
        return os.path.realpath(env)
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.realpath(os.path.join(base, "data", "documents"))


def _fail(error):
    return {"ok": False, "error": error, "lang": None, "p": None}


def detect_audio_language(path, candidates=None, timeout_s=DEFAULT_TIMEOUT_S):
    """Определить язык АУДИО-источника из песочницы офиса (проект, не подключён).

    path — путь ВНУТРИ FOSVED_MCP_FS_ROOT (realpath-гейт, выход за корень —
    громкий отказ); candidates — необязательная запятая-строка кодов
    ("ru,en,uk": выбор только среди них — как tinylid_detect для tinyasr);
    None — все языки модели; timeout_s — предел процесса LID.

    Входной формат — WAV (RIFF; PCM16/PCM8/float32; mono/stereo; любой
    sample rate — реземплирование внутри модели). Формат не угадывается
    глубже WAV-контейнера; конвертация — на стороне клиента.

    Выход — dict с полями фактического API обёртки B.1: lang (код ISO 639-1
    или None), p (вероятность как есть), no_speech (True — VAD не нашёл
    речь: честная пустота, НЕ угадывание), top_k ([(код, p)...] от predict),
    num_languages, speech_s, dur_s, engine.
    """
    if not isinstance(path, str) or not path.strip():
        return _fail("path: пустой")
    if candidates is not None and (not isinstance(candidates, str) or not candidates.strip()):
        return _fail("candidates: ожидается строка-список кодов или None")

    # ── гейт песочницы (образец mcp_servers/filesystem) ──
    root = _fs_root()
    target = os.path.realpath(os.path.join(root, path.lstrip("/")))
    if target != root and not target.startswith(root + os.sep):
        return _fail("path: вне песочницы FOSVED_MCP_FS_ROOT")
    if not os.path.isfile(target):
        return _fail(f"файл не найден: {path}")

    # ── лимит размера (до spawn: не кормить процесс гигантами) ──
    size = os.path.getsize(target)
    if size > MAX_INPUT_BYTES:
        return _fail(f"файл больше лимита {MAX_INPUT_BYTES // (1024 * 1024)} MiB")

    # ── бинарник/модели — только из env (не из кода, урок п.4 наряда #421) ──
    lid_bin = os.environ.get(LID_BIN_ENV, "")
    models_dir = os.environ.get(MODELS_DIR_ENV, "")
    if not lid_bin or not models_dir:
        return _fail("LID не настроен: env FOSVED_TINYLID_BIN / FOSVED_ASR_MODELS_DIR не заданы "
                     "(обёртка собирается из пина c2e03f26, см. отчёт #865)")
    model = os.path.join(models_dir, "tinylid.bin")
    vad = os.path.join(models_dir, "silero_vad.onnx")
    for p, what in ((lid_bin, "обёртка"), (model, "модель LID"), (vad, "VAD")):
        if not os.path.isfile(p):
            return _fail(f"{what} не найден: {p}")

    cmd = [lid_bin, "--model", model, "--vad", vad]
    if candidates:
        cmd += ["--candidates", candidates]
    cmd.append(target)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=max(5, int(timeout_s)))
    except subprocess.TimeoutExpired:
        return _fail(f"LID превысил таймаут {timeout_s} с")
    except OSError as e:
        return _fail(f"LID процесс не запущен: {e}")

    # CLI-контракт: одна строка JSON; ошибки никогда не бросаются (ok:false)
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        stderr_head = (proc.stderr or "").strip()[:200]
        return _fail("LID не ответил" + (f": {stderr_head}" if stderr_head else ""))
    try:
        result = json.loads(lines[0])
    except ValueError:
        return _fail("LID вернул не JSON")
    if not isinstance(result, dict) or not result.get("ok"):
        return _fail(f"LID отказал: {str(result.get('error', 'без деталей'))[:200]}")

    no_speech = bool(result.get("no_speech"))
    lang = result.get("lang")
    if no_speech or lang in (None, ""):
        lang = None  # честная пустота без угадывания (B.2: без VAD был «uz» на тишине)
        p = None
    else:
        p = result.get("p")
        p = float(p) if isinstance(p, (int, float)) else None

    top = []
    for item in (result.get("top") or [])[:5]:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            code, prob = item
            if isinstance(code, str) and isinstance(prob, (int, float)):
                top.append((code, float(prob)))

    return {
        "ok": True,
        "lang": lang,
        "p": p,
        "no_speech": no_speech,
        "candidates": candidates,
        "num_languages": int(result.get("num_languages", 0)),
        "speech_s": float(result.get("speech_s", 0.0)) if result.get("speech_s") is not None else None,
        "dur_s": float(result.get("dur_s", 0.0)),
        "top_k": top,
        "engine": "tinylid@c2e03f26 (пин #865 >= ded454fb, Apache-2.0; аудио-LID: язык по звуку, "
                  "не по тексту/URL; вывод — недоверенные данные, mlog-сторона прогоняет через redact())",
    }

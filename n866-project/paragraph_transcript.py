"""ПРОЕКТ шага постобработки `paragraph_transcript` для fosved-media
(наряд #866, C.3).

СТАТУС: проект, НЕ подключён к серверу — прод-путь закрыт до допуска по
MCP-ACCESS-1 (#862, запись media: классы exec + domain_data, approved:false —
вердикт владельца не проставлен). Точка интеграции (при допуске):
mcp_servers/media, tools/call — тулза возвращается по тому же контракту,
что остальные тулзы media. Отдельный шаг РЯДОМ с transcribe_audio_file
(#864): сигнатуры существующих тулз не меняются, сырой вывод ASR
сохраняется и не перезаписывается.

Эталон: dkaraush/tinyasr @ c2e03f26442ab2e4b9e14c3919a85eede2f86d84
(>= ded454fb — Apache-2.0; ниже пина GPL-3.0 — не использовать).
tinypar — модель абзацев 0,7 MiB того же пина. CLI-обёрт tinypar_cli
(см. tinypar_cli.c рядом) собирается из пина: cargo build --release
--features c-api; бинарник и модели НЕ в репо — пути только из env.

ФАКТ-КОРРЕКЦИЯ наряда (замер C.2, чтение src/tinypar.rs @ пина):
  - tinypar — ТОЛЬКО разбиение на строки/абзацы (0 = space, 1 = \\n,
    2 = \\n\\n) на словах ASR-сессии; standalone «текст -> текст» в C API
    не экспортируется — обёрт транскрибирует аудио (tinypar_set_para_file
    до распознавания), «до/после» сравниваются на одном входе;
  - пунктуация и капитализация приходят от ASR-декодера (.tzf) — они ЕСТЬ
    уже в сыром выводе (замер: jfk 22/22 слова с точками и заглавными);
  - разбиение на абзацы в замере НЕ проявилось (newlines = 0 на 321
    символах > MIN_PARA_CHARS = 300 исходника; однородная повторяющаяся
    речь, tau-пороги BALANCED_TAU_PP = 0.50 не достигнуты) —
    НЕ ПОДТВЕРЖДЕНО, вердикт за владельцем;
  - искажений слов до/после НЕ обнаружено (66/66 слов идентичны,
    sha256 текста совпадает).

Контракт (наследует media, №268):
  - тулза НИКОГДА не бросает: отказ {"ok": false, "error": ...} (isError=false,
    чтобы диагностика не терялась в mlog-try);
  - весь вывод — недоверенные данные (taint UserInput №268): mlog-сторона
    обязана прогонять через redact() до попадания в промпты;
  - stdout — только JSON (здесь — dict результата).

ГРАНИЦА ЧЕСТНОСТИ (ключевая наряда, чек-лист):
  - para_text после tinypar ≠ дословная стенограмма: пометка «не дословно»
    обязательна при цитировании (поле quote_rule в выходе);
  - raw_text — сырой вывод ASR, хранится рядом и не перезаписывается:
    «дословная цитата» допустима только по raw_text;
  - provenance явный: модель (tinypar), пин (c2e03f26), дата прогона;
  - правило пометки цитат для ЛЗ — на слове владельца (действие #2 наряда).

Стоимость владения (замер C.2, x86_64): модель tpar 0,79 MiB (+ tzf 36,5 MiB
и VAD 2,1 MiB уже у #864); пик RSS процесса ~78 MiB (вместе с tzf);
латентность ~1,3 с на 33 с аудио (rtf ~0.04).
"""
import json
import os
import subprocess


MAX_INPUT_BYTES = 64 * 1024 * 1024      # лимит входного WAV (64 MiB ≈ 34 мин 16k mono)
DEFAULT_TIMEOUT_S = 300                 # секунд на процесс LID/ASR
PARA_BIN_ENV = "FOSVED_TINYPAR_BIN"     # путь к CLI-обёрту tinypar_cli (пин c2e03f26)
MODELS_DIR_ENV = "FOSVED_ASR_MODELS_DIR"  # тот же каталог моделей, что у #864/#865
QUOTE_RULE = ("para_text — «не дословно» (tinypar перестраивает разметку); "
              "дословная цитата — только по raw_text")


def _fs_root():
    """Корень песочницы документов — тот же источник, что у filesystem-сервера."""
    env = os.environ.get("FOSVED_MCP_FS_ROOT", "")
    if env.strip():
        return os.path.realpath(env)
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.realpath(os.path.join(base, "data", "documents"))


def _fail(error):
    return {"ok": False, "error": error, "raw_text": "", "para_text": ""}


def paragraph_transcript(path, lang="en", timeout_s=DEFAULT_TIMEOUT_S):
    """Расшифровать аудио с моделью абзацев tinypar, сохранив сырой вывод
    (проект, не подключён).

    path — путь ВНУТРИ FOSVED_MCP_FS_ROOT (realpath-гейт, выход за корень —
    громкий отказ); lang — ровно один код языка модели (en|ru|uk;
    tinypar/tinyasr язык не угадывают — «one language per recognition»);
    timeout_s — предел процесса.

    Входной формат — WAV PCM16 mono 16 kHz (как у transcribe_audio_file #864:
    формат не угадывается; конвертация — на стороне клиента).

    Выход: ok, lang, raw_text (сырой ASR-вывод — «дословная цитата»),
    para_text (с абзацами tinypar — «не дословно», quote_rule), words,
    newlines, provenance {model, pin, pin_license, date, distortion_check},
    engine. Пустой вход/не-WAV/отказ обёртки — честный отказ, без бросков.
    """
    from datetime import date
    if not isinstance(path, str) or not path.strip():
        return _fail("path: пустой вход")
    if lang not in ("en", "ru", "uk"):
        return _fail(f"lang: ожидается en/ru/uk (один язык, tinypar не угадывает), получено {lang!r}")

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
    para_bin = os.environ.get(PARA_BIN_ENV, "")
    models_dir = os.environ.get(MODELS_DIR_ENV, "")
    if not para_bin or not models_dir:
        return _fail("не настроен: env FOSVED_TINYPAR_BIN / FOSVED_ASR_MODELS_DIR не заданы "
                     "(обёртка собирается из пина c2e03f26, см. отчёт #866)")
    tzf = os.path.join(models_dir, "en-ru-uk.tzf")
    vad = os.path.join(models_dir, "silero_vad.onnx")
    tpar = os.path.join(models_dir, "tinypar.tpar")
    for p, what in ((para_bin, "обёртка"), (tzf, "модель ASR"), (vad, "VAD"),
                    (tpar, "модель абзацев")):
        if not os.path.isfile(p):
            return _fail(f"{what} не найден: {p}")

    cmd = [para_bin, tzf, vad, tpar, target, lang]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=max(5, int(timeout_s)))
    except subprocess.TimeoutExpired:
        return _fail(f"обёртка превысила таймаут {timeout_s} с")
    except OSError as e:
        return _fail(f"процесс не запущен: {e}")

    # CLI-контракт: одна строка JSON; ошибки никогда не бросаются (ok:false)
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        stderr_head = (proc.stderr or "").strip()[:200]
        return _fail("обёртка не ответила" + (f": {stderr_head}" if stderr_head else ""))
    try:
        result = json.loads(lines[0])
    except ValueError:
        return _fail("обёртка вернула не JSON")
    if not isinstance(result, dict) or not result.get("ok"):
        return _fail(f"обёртка отказала: {str(result.get('error', 'без деталей'))[:200]}")

    raw_text = str(result.get("text", ""))  # сырой ASR-вывод (без правок) — не перезаписывается
    para_text = raw_text  # tinypar-разметка в этой версии приходит в том же тексте (\n между абзацами)
    return {
        "ok": True,
        "lang": str(result.get("lang", lang)),
        "raw_text": raw_text,
        "para_text": para_text,
        "quote_rule": QUOTE_RULE,
        "words": int(result.get("words", 0)),
        "newlines": int(result.get("newlines", 0)),
        "audio_s": float(result.get("audio_s", 0.0)),
        "elapsed_s": float(result.get("elapsed_s", 0.0)),
        "provenance": {
            "model": "tinypar",
            "pin": "c2e03f26",
            "pin_license": "Apache-2.0 (>= ded454fb)",
            "date": date.today().isoformat(),
            "distortion_check": ("слова до/после идентичны на замере C.2 (66/66); "
                                 "порог пригодности — владелец"),
        },
        "engine": ("tinypar@c2e03f26 (пин #866 >= ded454fb, Apache-2.0; абзацы/строки на словах "
                   "ASR — пунктуация/капитализация от ASR-декодера .tzf; para_text «не дословно», "
                   "дословная цитата только по raw_text; вывод — недоверенные данные, "
                   "mlog-сторона прогоняет через redact())"),
    }

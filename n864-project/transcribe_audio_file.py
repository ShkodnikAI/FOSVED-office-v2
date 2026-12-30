"""ПРОЕКТ тулзы `transcribe_audio_file` для fosved-media (наряд #864, A.3).

СТАТУС: проект, НЕ подключён к серверу — прод-путь закрыт до допуска по
MCP-ACCESS-1 (#862), класс риска `exec` (subprocess-вызов ASR-бинарника).
Подключение = отдельное слово владельца + запись реестра с approved:true.
Точка интеграции (при допуске): mcp_servers/media, tools/call — тулза
возвращается по тому же контракту, что остальные тулзы media.

Эталон: dkaraush/tinyasr @ c2e03f26442ab2e4b9e14c3919a85eede2f86d84
(>= ded454fb — Apache-2.0; ниже пина GPL-3.0 — не использовать). CLI-обёрт
(см. отчёт наряда #864) собирается из пина: cargo build --release
--features c-api; бинарник и модели НЕ в репо — пути из env.

Контракт (наследует media, №268):
  - тулза НИКОГДА не бросает: отказ {"ok": false, "error": ...} (isError=false,
    чтобы диагностика не терялась в mlog-try);
  - весь вывод — недоверенные данные (taint UserInput №268): mlog-сторона
    обязана прогонять через redact() до попадания в промпты;
  - stdout тулзы — только JSON-RPC ответ (здесь — dict результата).

Границы (честно):
  - WER != 0: это резервный ASR, не точный субтитровый путь;
  - модель en-ru-uk ~36,5 MiB на диске, пик RSS процесса ASR ~71-79 MiB
    (замер наряда #864);
  - латентность ~0.05-0.07x realtime (x86_64) на замере;
  - атрибуция: модели обучены на YODAS v3 (ESPnet, CC BY 3.0) — при
    подключении указывать источник в доке тулзы;
  - «резерв, не замена субтитров»: youtube_video_transcript остаётся
    основным путём; ASR снимает ограничения языков [ru,en] и обрезки 20k
    символов, но качество может быть ниже на шумной разговорной речи.
"""
import json
import os
import subprocess


MAX_INPUT_BYTES = 64 * 1024 * 1024      # лимит входного WAV (64 MiB ≈ 34 мин 16k mono)
DEFAULT_TIMEOUT_S = 300                 # секунд на процесс ASR
ASR_BIN_ENV = "FOSVED_ASR_BIN"          # путь к CLI-обёрту (пин c2e03f26)
ASR_MODELS_ENV = "FOSVED_ASR_MODELS_DIR"  # каталог с en-ru-uk.tzf, silero_vad.onnx, tinylid.bin, tinypar.tpar
ALLOWED_LANGS = ("auto", "ru", "en", "uk")


def _fs_root():
    """Корень песочницы документов — тот же источник, что у filesystem-сервера."""
    env = os.environ.get("FOSVED_MCP_FS_ROOT", "")
    if env.strip():
        return os.path.realpath(env)
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.realpath(os.path.join(base, "data", "documents"))


def _fail(error):
    return {"ok": False, "error": error, "text": "", "lang": ""}


def transcribe_audio_file(path, lang="auto", timeout_s=DEFAULT_TIMEOUT_S):
    """Расшифровать аудиофайл из песочницы офиса (проект, не подключён).

    path — путь ВНУТРИ FOSVED_MCP_FS_ROOT (realpath-гейт, выход за корень —
    громкий отказ); lang ∈ auto|ru|en|uk (auto — tinylid по 78 языкам с
    выбором среди языков модели); timeout_s — предел процесса ASR.

    Входной формат — WAV PCM16 mono 16 kHz (как у filesystem-сервера:
    формат не угадывается; конвертация — на стороне клиента или отдельная
    тулза в следующей итерации).
    """
    if lang not in ALLOWED_LANGS:
        return _fail(f"lang: ожидается {'/'.join(ALLOWED_LANGS)}, получено {lang!r}")
    if not isinstance(path, str) or not path.strip():
        return _fail("path: пустой")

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
    asr_bin = os.environ.get(ASR_BIN_ENV, "")
    models_dir = os.environ.get(ASR_MODELS_ENV, "")
    if not asr_bin or not models_dir:
        return _fail("ASR не настроен: env FOSVED_ASR_BIN / FOSVED_ASR_MODELS_DIR не заданы "
                     "(бинарник собирается из пина c2e03f26, см. отчёт #864)")
    model = os.path.join(models_dir, "en-ru-uk.tzf")
    vad = os.path.join(models_dir, "silero_vad.onnx")
    lid = os.path.join(models_dir, "tinylid.bin")
    para = os.path.join(models_dir, "tinypar.tpar")
    for p, what in ((asr_bin, "бинарник"), (model, "модель"), (vad, "VAD")):
        if not os.path.isfile(p):
            return _fail(f"{what} не найден: {p}")

    cmd = [asr_bin, model, vad, target, lang, lid, para]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=max(5, int(timeout_s)))
    except subprocess.TimeoutExpired:
        return _fail(f"ASR превысил таймаут {timeout_s} с")
    except OSError as e:
        return _fail(f"ASR процесс не запущен: {e}")

    # CLI-контракт: одна строка JSON; ошибки никогда не бросаются (ok:false)
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        stderr_head = (proc.stderr or "").strip()[:200]
        return _fail("ASR не ответил" + (f": {stderr_head}" if stderr_head else ""))
    try:
        result = json.loads(lines[0])
    except ValueError:
        return _fail("ASR вернул не JSON")
    if not isinstance(result, dict) or not result.get("ok"):
        return _fail(f"ASR отказал: {str(result.get('error', 'без деталей'))[:200]}")

    text = str(result.get("text", ""))
    return {
        "ok": True,
        "text": text,
        "lang": str(result.get("lang", "")),
        "words": int(result.get("words", 0)),
        "audio_s": float(result.get("audio_s", 0.0)),
        "elapsed_s": float(result.get("elapsed_s", 0.0)),
        "rtf": float(result.get("rtf", 0.0)),
        "engine": "tinyasr@c2e03f26 (пин #864, Apache-2.0; YODAS v3 CC BY 3.0 — атрибуция при использовании)",
    }

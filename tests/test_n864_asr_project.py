#!/usr/bin/env python3
"""NIGHT-наряд #864 (A.3): контракт-тест ПРОЕКТА тулзы transcribe_audio_file.

Тулза-проект живёт в n864-project/ (НЕ подключена к mcp_servers/media —
прод-путь закрыт до допуска по MCP-ACCESS-1 #862). Тест проверяет:
- успех: стаб-«бинарник» печатает JSON ok:true — тулза возвращает результат
  с redact-заметкой engine (контракт №268: вывод — недоверенные данные,
  mlog-сторона прогоняет через redact());
- 3 отказа по наряду: файл вне корня песочницы; не-аудио (стаб-«бинарник»
  возвращает ok:false — отказ CLI передаётся честно, не бросая); таймаут
  (стаб спит дольше лимита);
- тулза НИКОГДА не бросает (контракт media): любой ввод — dict, не исключение;
- env-конфигурация (FOSVED_ASR_BIN/FOSVED_ASR_MODELS_DIR) — не из кода.

Запуск: python -m pytest tests/test_n864_asr_project.py -v
"""
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "n864-project"))

from transcribe_audio_file import (  # noqa: E402
    MAX_INPUT_BYTES,
    transcribe_audio_file,
)

STUB_OK = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    print(json.dumps({"ok": True, "text": "And so my fellow Americans.",
                      "lang": "en", "words": 5, "audio_s": 2.0,
                      "elapsed_s": 0.2, "rtf": 0.1}))
    """)

STUB_REJECT = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    print(json.dumps({"ok": False, "error": "wav: ожидается PCM16 mono 16000 Hz"}))
    """)

STUB_SLOW = textwrap.dedent("""\
    #!/usr/bin/env python3
    import time
    time.sleep(10)
    """)

STUB_NOT_JSON = textwrap.dedent("""\
    #!/usr/bin/env python3
    print("не JSON вообще")
    """)


def _write_stub(tmp: Path, name: str, body: str) -> str:
    p = tmp / name
    p.write_text(body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.fixture()
def env_setup(tmp_path, monkeypatch):
    """tmp-песочница FOSVED_MCP_FS_ROOT + tmp-«модели»; env чистится."""
    fs = tmp_path / "documents"
    fs.mkdir()
    models = tmp_path / "models"
    models.mkdir()
    for name in ("en-ru-uk.tzf", "silero_vad.onnx", "tinylid.bin", "tinypar.tpar"):
        (models / name).write_bytes(b"x")
    monkeypatch.setenv("FOSVED_MCP_FS_ROOT", str(fs))
    monkeypatch.setenv("FOSVED_ASR_MODELS_DIR", str(models))
    monkeypatch.delenv("FOSVED_ASR_BIN", raising=False)
    return {"fs": fs, "models": models, "tmp": tmp_path}


def test_success_with_stub_bin(env_setup, monkeypatch):
    """Успех: стаб-«бинарник» ok:true → тулза возвращает текст + метрики."""
    stub = _write_stub(env_setup["tmp"], "asr_stub.py", STUB_OK)
    monkeypatch.setenv("FOSVED_ASR_BIN", stub)
    audio = env_setup["fs"] / "recordings"
    audio.mkdir()
    (audio / "call.wav").write_bytes(b"RIFF...." * 10)
    r = transcribe_audio_file("recordings/call.wav", lang="en", timeout_s=30)
    assert r["ok"] is True, r
    assert r["text"] == "And so my fellow Americans."
    assert r["lang"] == "en" and r["words"] == 5
    assert "c2e03f26" in r["engine"] and "Apache-2.0" in r["engine"]
    assert "YODAS" in r["engine"], "атрибуция CC BY 3.0 в результате"


def test_fail_path_outside_root(env_setup, monkeypatch):
    """Отказ 1: файл вне песочницы (realpath-гейт, выход за корень)."""
    monkeypatch.setenv("FOSVED_ASR_BIN", _write_stub(env_setup["tmp"], "asr_ok.py", STUB_OK))
    r = transcribe_audio_file("../../etc/passwd", lang="en")
    assert r["ok"] is False
    assert "вне песочницы" in r["error"]
    assert r["text"] == ""


def test_fail_not_audio(env_setup, monkeypatch):
    """Отказ 2: не-аудио — отказ CLI передаётся честно (тулза не бросает)."""
    monkeypatch.setenv("FOSVED_ASR_BIN", _write_stub(env_setup["tmp"], "asr_rej.py", STUB_REJECT))
    (env_setup["fs"] / "junk.wav").write_bytes(b"not audio at all")
    r = transcribe_audio_file("junk.wav", lang="ru")
    assert r["ok"] is False
    assert "PCM16 mono 16000" in r["error"]


def test_fail_timeout(env_setup, monkeypatch):
    """Отказ 3: таймаут процесса ASR (стаб спит дольше лимита)."""
    monkeypatch.setenv("FOSVED_ASR_BIN", _write_stub(env_setup["tmp"], "asr_slow.py", STUB_SLOW))
    (env_setup["fs"] / "slow.wav").write_bytes(b"RIFF....")
    r = transcribe_audio_file("slow.wav", lang="auto", timeout_s=5)
    assert r["ok"] is False
    assert "таймаут" in r["error"]


def test_fail_not_json_output(env_setup, monkeypatch):
    """Кривой вывод CLI (не JSON) — честный отказ, не падение."""
    monkeypatch.setenv("FOSVED_ASR_BIN", _write_stub(env_setup["tmp"], "asr_nj.py", STUB_NOT_JSON))
    (env_setup["fs"] / "a.wav").write_bytes(b"RIFF")
    r = transcribe_audio_file("a.wav", lang="uk")
    assert r["ok"] is False and "не JSON" in r["error"]


def test_fail_missing_env(env_setup):
    """Без env FOSVED_ASR_BIN — честный «не настроен» (конфиг не в коде)."""
    (env_setup["fs"] / "x.wav").write_bytes(b"RIFF")
    r = transcribe_audio_file("x.wav", lang="auto")
    assert r["ok"] is False
    assert "не настроен" in r["error"] and "FOSVED_ASR_BIN" in r["error"]


def test_fail_bad_lang_and_empty_path(env_setup):
    """Кривые аргументы: lang вне allowlist, пустой path — отказ без исключений."""
    r1 = transcribe_audio_file("x.wav", lang="de")
    assert r1["ok"] is False and "lang" in r1["error"]
    r2 = transcribe_audio_file("", lang="auto")
    assert r2["ok"] is False and "path" in r2["error"]


def test_never_raises_contract(env_setup, monkeypatch):
    """Контракт №268/media: тулза НИКОГДА не бросает — любой ввод → dict."""
    monkeypatch.setenv("FOSVED_ASR_BIN", "/nonexistent/asr")
    for args in (
        (None, "auto"),
        (12345, "auto"),
        ("/abs/path.wav", "auto"),
        ("x.wav", "de"),
        ("x.wav", None),
    ):
        r = transcribe_audio_file(*args)
        assert isinstance(r, dict) and "ok" in r, f"бросок на {args!r}"
        if r["ok"] is False:
            assert r["text"] == ""


def test_size_limit_constant():
    """Лимит входного файла заявлен и положителен (64 MiB)."""
    assert MAX_INPUT_BYTES == 64 * 1024 * 1024


def test_redact_contract_documented():
    """№268: taint/redact-контракт обязан быть в докстринге проекта."""
    src = (REPO_ROOT / "n864-project" / "transcribe_audio_file.py").read_text(encoding="utf-8")
    assert "redact()" in src
    assert "недоверенные данные" in src
    assert "YODAS" in src, "атрибуция датасета обязательна"
    assert "резерв, не замена субтитров" in src

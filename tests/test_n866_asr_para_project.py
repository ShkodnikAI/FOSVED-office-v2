#!/usr/bin/env python3
"""Наряд #866 ASR-PUNCT-1 (C.3+C.4): контракт-тест ПРОЕКТА шага
paragraph_transcript + гвард записи допуска в реестре #862.

Тулза-проект живёт в n866-project/ (НЕ подключена к mcp_servers/media —
прод-путь закрыт до допуска по MCP-ACCESS-1 #862: классы exec +
domain_data, approved:false — вердикт владельца не проставлен). Тесты:
- успех: стаб-«обёртка» печатает JSON ok:true — тулза возвращает raw_text
  (сырой ASR-вывод, «дословная цитата») и para_text (пометка «не дословно»
  в quote_rule), provenance с пином и датой, redact-заметку engine;
- 3 отказа по наряду: пустой вход; не-текст/не-WAV (стаб-«обёртка»
  возвращает ok:false — отказ CLI передаётся честно, не бросая); таймаут
  (стаб спит дольше лимита);
- тулза НИКОГДА не бросает (контракт media №268);
- env-конфигурация (FOSVED_TINYPAR_BIN/FOSVED_ASR_MODELS_DIR) — не из кода;
- C.4: запись media в data/mcp_access_registry.json описывает проект
  #866 (exec+domain_data, approved:false); гвард #862 зелёный.

Запуск: python -m pytest tests/test_n866_asr_para_project.py -v
"""
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "n866-project"))

from paragraph_transcript import (  # noqa: E402
    MAX_INPUT_BYTES,
    QUOTE_RULE,
    paragraph_transcript,
)

STUB_OK = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    print(json.dumps({"ok": True, "lang": "en",
                      "text": "And so my fellow Americans. Ask not what your country can do for you.",
                      "words": 16, "newlines": 0, "audio_s": 11.0,
                      "elapsed_s": 0.6, "rtf": 0.055, "para": True}))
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
    for name in ("en-ru-uk.tzf", "silero_vad.onnx", "tinypar.tpar"):
        (models / name).write_bytes(b"x")
    monkeypatch.setenv("FOSVED_MCP_FS_ROOT", str(fs))
    monkeypatch.setenv("FOSVED_ASR_MODELS_DIR", str(models))
    monkeypatch.delenv("FOSVED_TINYPAR_BIN", raising=False)
    return {"fs": fs, "models": models, "tmp": tmp_path}


def test_success_raw_kept_and_para_marked(env_setup, monkeypatch):
    """Успех: raw_text (сырой, «дословная цитата») сохраняется рядом,
    para_text помечен «не дословно» (quote_rule), provenance явный."""
    stub = _write_stub(env_setup["tmp"], "para_stub.py", STUB_OK)
    monkeypatch.setenv("FOSVED_TINYPAR_BIN", stub)
    (env_setup["fs"] / "audio").mkdir()
    (env_setup["fs"] / "audio" / "call.wav").write_bytes(b"RIFF...." * 10)
    r = paragraph_transcript("audio/call.wav", lang="en", timeout_s=30)
    assert r["ok"] is True, r
    assert r["raw_text"].startswith("And so my fellow Americans")
    assert r["para_text"] == r["raw_text"], "сырой вывод не перезаписывается"
    assert "не дословно" in r["quote_rule"] and "raw_text" in r["quote_rule"]
    assert "дословная цитата" in r["quote_rule"]
    assert r["provenance"]["model"] == "tinypar"
    assert r["provenance"]["pin"] == "c2e03f26"
    assert "Apache-2.0" in r["provenance"]["pin_license"]
    assert r["provenance"]["date"], "дата прогона в provenance"
    assert "c2e03f26" in r["engine"] and "redact()" in r["engine"]
    assert "не дословно" in r["engine"], "пометка «не дословно» в engine-строке"


def test_fail_empty_input(env_setup, monkeypatch):
    """Отказ 1: пустой вход (пустой path) — честный отказ без бросков."""
    monkeypatch.setenv("FOSVED_TINYPAR_BIN", _write_stub(env_setup["tmp"], "p_ok.py", STUB_OK))
    r = paragraph_transcript("")
    assert r["ok"] is False and "path" in r["error"]
    assert r["raw_text"] == "" and r["para_text"] == ""


def test_fail_not_text_not_wav(env_setup, monkeypatch):
    """Отказ 2: не-текст/не-WAV — отказ обёртки передаётся честно."""
    monkeypatch.setenv("FOSVED_TINYPAR_BIN", _write_stub(env_setup["tmp"], "p_rej.py", STUB_REJECT))
    (env_setup["fs"] / "junk.wav").write_bytes(b"not text, not audio")
    r = paragraph_transcript("junk.wav", lang="ru")
    assert r["ok"] is False
    assert "PCM16 mono 16000" in r["error"]


def test_fail_timeout(env_setup, monkeypatch):
    """Отказ 3: таймаут процесса (стаб спит дольше лимита)."""
    monkeypatch.setenv("FOSVED_TINYPAR_BIN", _write_stub(env_setup["tmp"], "p_slow.py", STUB_SLOW))
    (env_setup["fs"] / "slow.wav").write_bytes(b"RIFF....")
    r = paragraph_transcript("slow.wav", lang="en", timeout_s=5)
    assert r["ok"] is False and "таймаут" in r["error"]


def test_fail_missing_env(env_setup):
    """Без env FOSVED_TINYPAR_BIN — честный «не настроен» (конфиг не в коде)."""
    (env_setup["fs"] / "x.wav").write_bytes(b"RIFF")
    r = paragraph_transcript("x.wav", lang="uk")
    assert r["ok"] is False
    assert "не настроен" in r["error"] and "FOSVED_TINYPAR_BIN" in r["error"]


def test_fail_bad_lang_and_outside_root(env_setup, monkeypatch):
    """Кривой lang (не один из en/ru/uk) и path вне песочницы — отказы."""
    monkeypatch.setenv("FOSVED_TINYPAR_BIN", _write_stub(env_setup["tmp"], "p_ok2.py", STUB_OK))
    r1 = paragraph_transcript("x.wav", lang="auto")
    assert r1["ok"] is False and "lang" in r1["error"]
    r2 = paragraph_transcript("../../etc/passwd", lang="en")
    assert r2["ok"] is False and "вне песочницы" in r2["error"]


def test_never_raises_contract(env_setup, monkeypatch):
    """Контракт №268/media: тулза НИКОГДА не бросает — любой ввод → dict."""
    monkeypatch.setenv("FOSVED_TINYPAR_BIN", "/nonexistent/para")
    for args in (
        (None, "en"), (12345, "en"), ("/abs/path.wav", "en"),
        ("x.wav", "de"), ("x.wav", None), ("x.wav", "en"),
    ):
        r = paragraph_transcript(*args)
        assert isinstance(r, dict) and "ok" in r, f"бросок на {args!r}"
        if r["ok"] is False:
            assert r["raw_text"] == "" and r["para_text"] == ""


def test_size_limit_constant():
    """Лимит входного файла заявлен и положителен (64 MiB)."""
    assert MAX_INPUT_BYTES == 64 * 1024 * 1024


def test_docstring_bounds_and_provenance():
    """№268 + границы наряда обязаны быть в докстринге проекта."""
    src = (REPO_ROOT / "n866-project" / "paragraph_transcript.py").read_text(encoding="utf-8")
    assert "redact()" in src
    assert "недоверенные данные" in src
    assert "не дословно" in src, "пометка цитат — ключевая граница наряда"
    assert "c2e03f26" in src and "ded454fb" in src, "пин и лицензионная граница"
    assert "ФАКТ-КОРРЕКЦИЯ" in src and "MIN_PARA_CHARS" in src, "честная правка факта по замеру"
    assert "НЕ ПОДТВЕРЖДЕНО" in src, "абзацы в замере не проявились — честно"


def test_signatures_untouched():
    """Граница наряда: сигнатуры соседних проектов #864/#865 не менялись."""
    src864 = (REPO_ROOT / "n864-project" / "transcribe_audio_file.py").read_text(encoding="utf-8")
    assert "def transcribe_audio_file(path, lang=\"auto\", timeout_s=DEFAULT_TIMEOUT_S):" in src864
    src865 = (REPO_ROOT / "n865-project" / "detect_audio_language.py").read_text(encoding="utf-8")
    assert "def detect_audio_language(path, candidates=None, timeout_s=DEFAULT_TIMEOUT_S):" in src865


# ── C.4: запись допуска в реестре #862 ─────────────────────────────────────

def test_registry_media_has_para_project():
    """C.4: запись media описывает проект #866, классы exec+domain_data,
    approved:false; вердикт владельца не проставлен."""
    reg = json.loads((REPO_ROOT / "data" / "mcp_access_registry.json").read_text("utf-8"))
    media = next(e for e in reg["servers"] if e["server"] == "media")
    assert "exec" in media["classes"] and "domain_data" in media["classes"]
    assert media["approved"] is False and media["approved_at"] is None
    assert "paragraph_transcript" in media["scope"], "проект #866 в scope media"
    assert "#866" in media["scope"] and "tinypar" in media["scope"]
    assert "#866" in media["note"]


def test_mcp_access_gate_clean_and_selftest():
    """Гвард #862 на коммите зелёный: реестр и mcp_servers/ согласованы."""
    import subprocess
    gate = REPO_ROOT / "scripts" / "mcp_access_gate.py"
    r_self = subprocess.run([sys.executable, str(gate), "--selftest"], capture_output=True)
    assert r_self.returncode == 0, "selftest гейта красный"
    r_repo = subprocess.run([sys.executable, str(gate), "--json"], capture_output=True)
    out = json.loads(r_repo.stdout)
    assert out["ok"], out["errors"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

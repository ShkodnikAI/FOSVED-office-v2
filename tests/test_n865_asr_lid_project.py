#!/usr/bin/env python3
"""Наряд #865 ASR-LID-1 (B.3+B.4): контракт-тест ПРОЕКТА тулзы
detect_audio_language + гвард записи допуска в реестре #862.

Тулза-проект живёт в n865-project/ (НЕ подключена к mcp_servers/media —
прод-путь закрыт до допуска по MCP-ACCESS-1 #862: классы exec +
domain_data, approved:false — вердикт владельца не проставлен). Тесты:
- успех: стаб-«обёртка» печатает JSON ok:true с lang/p/top — тулза
  возвращает поля фактического API B.1 и redact-заметку engine
  (контракт №268: вывод — недоверенные данные);
- no_speech: стаб возвращает lang:null, no_speech:true — тулза отдаёт
  lang=None (честная пустота, НЕ угадывание);
- 3 отказа по наряду: файл вне корня песочницы; не-аудио (стаб-«обёртка»
  ok:false — отказ CLI передаётся честно, не бросая); таймаут (стаб спит
  дольше лимита);
- тулза НИКОГДА не бросает (контракт media №268);
- env-конфигурация (FOSVED_TINYLID_BIN/FOSVED_ASR_MODELS_DIR) — не из кода;
- B.4: запись media в data/mcp_access_registry.json описывает проект
  #865 с классами exec+domain_data и approved:false; гвард #862 зелёный.

Запуск: python -m pytest tests/test_n865_asr_lid_project.py -v
"""
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "n865-project"))

from detect_audio_language import (  # noqa: E402
    MAX_INPUT_BYTES,
    detect_audio_language,
)

STUB_OK = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    print(json.dumps({"ok": True, "lang": "en", "p": 0.8817, "no_speech": False,
                      "candidates": None, "num_languages": 79,
                      "speech_s": 8.99, "dur_s": 11.0, "exact": 0,
                      "top": [["en", 0.886], ["my", 0.0125]]}))
    """)

STUB_NO_SPEECH = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    print(json.dumps({"ok": True, "lang": None, "p": 0.0, "no_speech": True,
                      "candidates": None, "num_languages": 79,
                      "speech_s": 0.0, "dur_s": 2.0, "exact": 0, "top": []}))
    """)

STUB_REJECT = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json
    print(json.dumps({"ok": False, "error": "wav: не RIFF/WAVE"}))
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
    for name in ("tinylid.bin", "silero_vad.onnx"):
        (models / name).write_bytes(b"x")
    monkeypatch.setenv("FOSVED_MCP_FS_ROOT", str(fs))
    monkeypatch.setenv("FOSVED_ASR_MODELS_DIR", str(models))
    monkeypatch.delenv("FOSVED_TINYLID_BIN", raising=False)
    return {"fs": fs, "models": models, "tmp": tmp_path}


def test_success_with_stub_bin(env_setup, monkeypatch):
    """Успех: стаб-«обёртка» ok:true → поля фактического API B.1 + redact-заметка."""
    stub = _write_stub(env_setup["tmp"], "lid_stub.py", STUB_OK)
    monkeypatch.setenv("FOSVED_TINYLID_BIN", stub)
    (env_setup["fs"] / "audio").mkdir()
    (env_setup["fs"] / "audio" / "clip.wav").write_bytes(b"RIFF...." * 10)
    r = detect_audio_language("audio/clip.wav", timeout_s=30)
    assert r["ok"] is True, r
    assert r["lang"] == "en" and r["p"] == pytest.approx(0.8817)
    assert r["no_speech"] is False
    assert r["top_k"] == [("en", 0.886), ("my", 0.0125)]
    assert r["num_languages"] == 79
    assert "c2e03f26" in r["engine"] and "Apache-2.0" in r["engine"]
    assert "redact()" in r["engine"], "№268: заметка redact в результате"
    assert "аудио-LID" in r["engine"], "граница «язык по звуку» в результате"


def test_no_speech_honest_null(env_setup, monkeypatch):
    """Без речи (VAD) — lang=None, p=None: честная пустота, не угадывание."""
    stub = _write_stub(env_setup["tmp"], "lid_ns.py", STUB_NO_SPEECH)
    monkeypatch.setenv("FOSVED_TINYLID_BIN", stub)
    (env_setup["fs"] / "silence.wav").write_bytes(b"RIFF....")
    r = detect_audio_language("silence.wav")
    assert r["ok"] is True and r["no_speech"] is True
    assert r["lang"] is None and r["p"] is None


def test_fail_path_outside_root(env_setup, monkeypatch):
    """Отказ 1: файл вне песочницы (realpath-гейт, выход за корень)."""
    monkeypatch.setenv("FOSVED_TINYLID_BIN", _write_stub(env_setup["tmp"], "lid_ok.py", STUB_OK))
    r = detect_audio_language("../../etc/passwd")
    assert r["ok"] is False
    assert "вне песочницы" in r["error"]
    assert r["lang"] is None and r["p"] is None


def test_fail_not_audio(env_setup, monkeypatch):
    """Отказ 2: не-аудио — отказ CLI передаётся честно (тулза не бросает)."""
    monkeypatch.setenv("FOSVED_TINYLID_BIN", _write_stub(env_setup["tmp"], "lid_rej.py", STUB_REJECT))
    (env_setup["fs"] / "junk.wav").write_bytes(b"not audio at all")
    r = detect_audio_language("junk.wav")
    assert r["ok"] is False
    assert "RIFF/WAVE" in r["error"]


def test_fail_timeout(env_setup, monkeypatch):
    """Отказ 3: таймаут процесса LID (стаб спит дольше лимита)."""
    monkeypatch.setenv("FOSVED_TINYLID_BIN", _write_stub(env_setup["tmp"], "lid_slow.py", STUB_SLOW))
    (env_setup["fs"] / "slow.wav").write_bytes(b"RIFF....")
    r = detect_audio_language("slow.wav", timeout_s=5)
    assert r["ok"] is False
    assert "таймаут" in r["error"]


def test_fail_missing_env(env_setup):
    """Без env FOSVED_TINYLID_BIN — честный «не настроен» (конфиг не в коде)."""
    (env_setup["fs"] / "x.wav").write_bytes(b"RIFF")
    r = detect_audio_language("x.wav")
    assert r["ok"] is False
    assert "не настроен" in r["error"] and "FOSVED_TINYLID_BIN" in r["error"]


def test_fail_bad_candidates_and_empty_path(env_setup):
    """Кривые аргументы: пустая candidates, пустой path — отказ без исключений."""
    r1 = detect_audio_language("x.wav", candidates="   ")
    assert r1["ok"] is False and "candidates" in r1["error"]
    r2 = detect_audio_language("")
    assert r2["ok"] is False and "path" in r2["error"]


def test_never_raises_contract(env_setup, monkeypatch):
    """Контракт №268/media: тулза НИКОГДА не бросает — любой ввод → dict."""
    monkeypatch.setenv("FOSVED_TINYLID_BIN", "/nonexistent/lid")
    for args in (
        (None,), (12345,), ("/abs/path.wav",), ("x.wav",),
        ("x.wav", "ru,en"), ("x.wav", 42),
    ):
        r = detect_audio_language(*args)
        assert isinstance(r, dict) and "ok" in r, f"бросок на {args!r}"
        if r["ok"] is False:
            assert r["lang"] is None and r["p"] is None


def test_size_limit_constant():
    """Лимит входного файла заявлен и положителен (64 MiB)."""
    assert MAX_INPUT_BYTES == 64 * 1024 * 1024


def test_redact_and_bounds_documented():
    """№268: taint/redact-контракт и граница аудио-LID обязаны быть в докстринге."""
    src = (REPO_ROOT / "n865-project" / "detect_audio_language.py").read_text(encoding="utf-8")
    assert "redact()" in src
    assert "недоверенные данные" in src
    assert "АУДИО-LID" in src, "граница «язык по аудио, не по тексту/URL»"
    assert "не подтверждено" in src, "честная оговорка о точности (RU/UK)"
    assert "bus factor" in src, "риск зависимости от единственного автора"
    assert "c2e03f26" in src and "ded454fb" in src, "пин и лицензионная граница"


# ── B.4: запись допуска в реестре #862 ─────────────────────────────────────

def test_registry_media_has_lid_project():
    """B.4: запись media описывает проект #865, классы exec+domain_data,
    approved:false; вердикт владельца не проставлен."""
    reg = json.loads((REPO_ROOT / "data" / "mcp_access_registry.json").read_text("utf-8"))
    media = next(e for e in reg["servers"] if e["server"] == "media")
    assert "exec" in media["classes"] and "domain_data" in media["classes"]
    assert media["approved"] is False and media["approved_at"] is None
    scope = media["scope"]
    assert "detect_audio_language" in scope, "проект #865 в scope media"
    assert "#865" in scope and "c2e03f26" in scope
    assert "tinylid" in scope
    note = media["note"]
    assert "#865" in note, "проект #865 упомянут в note media"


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

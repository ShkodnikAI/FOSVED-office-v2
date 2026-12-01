#!/usr/bin/env python3
"""proxy/forge_secrets.py — FO-035 A.2: secrets_store (минимальный SEC-5).

Шифрование AES-256-GCM (тот же алгоритм, что нативные encrypt/decrypt ядра)
через cryptography (уже в requirements). Ключ — env FORGE_MASTER_KEY
(64 hex); отсутствие/битый ключ — ГРОМКАЯ ошибка, не молчаливое хранение
в открытом виде.

Почему не нативные encrypt/decrypt в mlog (зафиксировано в отчёт наряда):
ядро возвращает opaque Value::Encrypted (values.rs: Display → "[Encrypted]"),
строковой репрезентации для персистентности в SQLite из mlog нет. Схема
наряда соблюдена: secrets_store(key PK, value_encrypted, updated_at);
mlog-паттерны SetSecret/GetSecret вызывают эту плоскость через call_python
(whitelist + Guardian py_forge_secrets_*).

Мост: call_python("forge_secrets", "set", [key, plaintext]) → "ok"/"ОТКАЗ: ..."
      call_python("forge_secrets", "get", [key])               → plaintext/""
      call_python("forge_secrets", "write_env_file",
                  [project_slug, env_path])          → "ok"/"ОТКАЗ: ..." (n784 ст.3)
      call_python("forge_secrets", "write_git_askpass",
                  [askpass_path])                    → "ok"/"ОТКАЗ: ..." (n784 ст.3)

#784 SEC-A ст.3 (SECRET_LEAK/SECRET_TO_EXEC): сырые секреты больше НЕ
# пересекают mlog-слой. Было: _RunInScratch/ForgePreviewUp строили
# KEY="value"-префикс прямо в тексте скрипта (→ write_file на диск =
# SECRET_LEAK, exec = SECRET_TO_EXEC у ценза 0.40.x), а ForgeMirror клал
# forge_github_token в push-URL (на диск + в argv git). Стало: env-файл и
# git-askpass пишутся ЗДЕСЬ (python-плоскость, 0600/0700), mlog-скрипты
# ссылаются на них по путям; секреты в mlog-строках нет.
"""
import base64
import os
import re

from proxy.core import _log_audit, _log_error, _query, log

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _CRYPTO_OK = True
except Exception as e:  # громкая диагностика при старте
    _CRYPTO_OK = False
    log.critical(f"[forge_secrets] cryptography unavailable: {e}")


def _master_key() -> bytes:
    raw = os.environ.get("FORGE_MASTER_KEY", "")
    if not raw:
        raise RuntimeError(
            "FORGE_MASTER_KEY не установлен — secrets_store отказывает "
            "(хранение в открытом виде запрещено)")
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        raise RuntimeError("FORGE_MASTER_KEY битый (ожидается 64 hex)")
    if len(key) != 32:
        raise RuntimeError(f"FORGE_MASTER_KEY должен быть 32 байта (64 hex), получено {len(key)}")
    return key


def _get_secret(key_bytes: bytes, ref: str) -> str:
    """Внутренний get (общий для get и write_env_file): plaintext или ""."""
    rows = _query("SELECT value_encrypted FROM secrets_store WHERE key = ?",
                  (ref,), fetch=True)
    if not rows:
        return ""
    blob = rows[0]["value_encrypted"] or ""
    if not blob.startswith("v1:"):
        _log_error(f"forge_secrets get: битый формат записи ({ref})",
                   source="forge", dept="dev", kind="forge_secrets")
        return ""
    raw = base64.b64decode(blob[3:])
    return AESGCM(key_bytes).decrypt(raw[:12], raw[12:], None).decode("utf-8")


# n784 ст.3: значение, опасное для одинарных кавычек KEY="value"-строки
# (маскируется/ломает shell), в env-файл не пишем — честный пропуск ключа.
_ENV_KEY_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


def _write_env_file(key_bytes: bytes, project_slug: str, env_path: str) -> str:
    """n784 ст.3: env-файл секретов проекта (0600), минуя mlog-слой."""
    rows = _query(
        "SELECT env_key, secret_ref FROM forge_project_secrets WHERE project_slug = ?",
        (project_slug,), fetch=True)
    lines = []
    for r in rows:
        env_key = (r.get("env_key") or "").strip()
        secret_ref = (r.get("secret_ref") or "").strip()
        if not env_key or not secret_ref or not _ENV_KEY_RE.fullmatch(env_key):
            continue
        val = _get_secret(key_bytes, secret_ref)
        if not val:
            continue
        if any(c in val for c in '"$\n\\`'):
            _log_error(f"forge_secrets write_env_file: значение {env_key} "
                       "содержит запрещённые для env-файла символы — ключ пропущен",
                       source="forge", dept="dev", kind="forge_secrets")
            continue
        lines.append(f'{env_key}="{val}"')
    if not lines:
        return "ok"  # секретов нет — файл не нужен, прогон без него
    content = "\n".join(lines) + "\n"
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    _log_audit("forge_secret_env_file",
               {"project": project_slug, "keys": len(lines)}, dept="dev")
    return "ok"


def _write_git_askpass(key_bytes: bytes, askpass_path: str) -> str:
    """n784 ст.3: git-askpass для зеркала — токен НЕ в URL/argv.

    Пишет askpass-скрипт (0700) и токен-файл (0600, <askpass>.tok, без
    перевода строки). git сам зовёт askpass на Username/Password промпты;
    GIT_TERMINAL_PROMPT=0 у вызывающей стороны — fail-closed.
    """
    token = _get_secret(key_bytes, "forge_github_token")
    if not token:
        return "ОТКАЗ: нет forge_github_token"
    tok_path = askpass_path + ".tok"
    fd = os.open(tok_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token)
    script = (
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  Username*) echo "x-access-token" ;;\n'
        f'  *) cat "{tok_path}" ;;\n'
        "esac\n"
    )
    fd = os.open(askpass_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(script)
    _log_audit("forge_secret_askpass", {"path": askpass_path}, dept="dev")
    return "ok"


def handle(module: str, function: str, args: list):
    """Точка входа call_python-моста (вызывается как forge_secrets.<function>(*args))."""
    if module != "forge_secrets":
        return f"ОТКАЗ: unknown module {module}"
    try:
        if not _CRYPTO_OK:
            raise RuntimeError("cryptography package unavailable")
        key_bytes = _master_key()

        if function == "set":
            if len(args) < 2:
                return "ОТКАЗ: set требует (key, plaintext)"
            key, plaintext = str(args[0]), str(args[1])
            nonce = os.urandom(12)
            ct = AESGCM(key_bytes).encrypt(nonce, plaintext.encode("utf-8"), None)
            blob = "v1:" + base64.b64encode(nonce + ct).decode()
            _query("INSERT OR REPLACE INTO secrets_store (key, value_encrypted, updated_at) "
                   "VALUES (?, ?, datetime('now'))", (key, blob))
            _log_audit("forge_secret_set", {"key": key}, dept="dev")
            return "ok"

        if function == "get":
            if not args:
                return ""
            return _get_secret(key_bytes, str(args[0]))

        if function == "write_env_file":
            # n784 ст.3: env-файл секретов проекта (mlog его только сорсит)
            if len(args) < 2:
                return "ОТКАЗ: write_env_file требует (project_slug, env_path)"
            return _write_env_file(key_bytes, str(args[0]), str(args[1]))

        if function == "write_git_askpass":
            # n784 ст.3: askpass для зеркала (токен не в URL/argv)
            if not args:
                return "ОТКАЗ: write_git_askpass требует (askpass_path)"
            return _write_git_askpass(key_bytes, str(args[0]))

        return f"ОТКАЗ: unknown function {function}"
    except Exception as e:
        _log_error(f"forge_secrets {function} failed: {e}", source="forge",
                   dept="dev", kind="forge_secrets")
        if function == "set":
            return f"ОТКАЗ: {e}"
        return ""  # get: "" при недоступности — mlog-контракт (fallback «руками»)

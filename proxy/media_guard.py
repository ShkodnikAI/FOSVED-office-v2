#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Наряд #823 OPS-HARDEN-1 п.1: медиа-харднед Telegram-ingress.

Проблема: /extract-document и /download-telegram-file скачивали файл
ЦЕЛИКОМ в память до любых проверок. Расширение проверялось только
ПОСЛЕ скачивания (doc_extract ValueError), размер — текстом в сообщении
об ошибке («возможно, больше 20 МБ»). file_size, который Telegram отдаёт
прямо в ответе getFile, не проверялся вовсе; tmp-имя собиралось из
пользовательского file_name (os.path.splitext) без санитизации.

Решение (капа ДО скачивания, allowlist ДО скачивания, чистое tmp-имя):
- check_meta(file_size, file_name) — гардероб одного вызова: капа размера
  (file_size из getFile / Content-Length) + extension allowlist (множество
  форматов doc_extract: TEXT_LIKE ∪ OFFICE_LIKE ∪ xlsx); избыточные
  расширения — через env TG_DOC_EXT_EXTRA (запятая/пробел-разделение,
  «.ext» без точки — тоже принимается);
- safe_suffix(file_name) — суффикс для tmp-имени: только [a-z0-9]{1,12},
  один ведущий «.»; слэши, «..», скрытые файлы (".bashrc" → суффикса нет),
  юникод-подделки ("pdf\u0304") → честная пустая строка (tmp без суффикса);
- MAX_FILE_BYTES — единый потолок и для streaming-скачивания
  (_tg_download_file читает чанками и обрывает при превышении — не
  доверяет Content-Length, который может отсутствовать/врать).

Shadow-модель (урок #581): функции гварда никогда не бросают исключения
наружу — при невозможности прочитать env/расширение возвращают отказ или
пустой суффикс (деградация к прежнему поведению, не падение).

Аудит: отказ пишется вызывающим в audit_log действием media_rejected
(детали: причина, имя, размер) — без содержимого файла.
"""
import os
import re
import unicodedata

# ── Капа размера (env-изирована, как весь офис) ─────────────────────────────

def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def max_file_bytes():
    """Потолок одного скачиваемого файла, байт.

    Дефолт 20 МБ — фактический потолок Telegram Bot API для getFile
    (сообщение об ошибке «больше 20 МБ» уже было в /extract-document).
    Env TG_MAX_FILE_BYTES — только ВНИЗ от дефолта не ограничиваем:
    допускаются любые значения ≥ 1 (харднед — потолок, не приглашение).
    """
    return max(1, _env_int("TG_MAX_FILE_BYTES", 20 * 1024 * 1024))


# ── Extension allowlist (множество форматов doc_extract) ────────────────────

# Базовое множество — ровно то, что doc_extract.extract_text умеет парсить:
# .txt/.text/.md/.markdown/.csv/.tsv/.json/.log/.yaml/.yml/.xml/.sql (TEXT_LIKE)
# + .docx/.pptx/.pdf (OFFICE_LIKE) + .xlsx (отдельная ветка openpyxl).
# Всё прочее скачивать бессмысленно: ValueError ПОСЛЕ скачивания.
_DOC_EXT_BASE = frozenset({
    ".txt", ".text", ".md", ".markdown", ".csv", ".tsv",
    ".json", ".log", ".yaml", ".yml", ".xml", ".sql",
    ".docx", ".pptx", ".pdf", ".xlsx",
})

_ALLOWED_RE = re.compile(r"^\.[a-z0-9]{1,12}$")


def _extra_exts():
    """Избыточные расширения из env TG_DOC_EXT_EXTRA (конфиг-сторона наряда).

    Формат: «.heic,.webp …» или «heic webp» — точка опциональна, регистр
    не важен. Каждое добавленное должно существовать в парсере вызывающего:
    гвард отвечает только за транспорт, а не за умение парсить (честный
    объём: extract всё равно откажет ValueError'ом, но уже осознанно).
    """
    raw = os.environ.get("TG_DOC_EXT_EXTRA", "")
    out = set()
    for tok in re.split(r"[,\s]+", raw or ""):
        if not tok:
            continue
        ext = tok.lower()
        if not ext.startswith("."):
            ext = "." + ext
        if _ALLOWED_RE.match(ext):
            out.add(ext)
    return frozenset(out)


def allowed_exts():
    return _DOC_EXT_BASE | _extra_exts()


# ── Санитизация имени ────────────────────────────────────────────────────────

_EXT_SAFE_RE = re.compile(r"^[a-z0-9]{1,12}$")


def safe_suffix(file_name):
    """Безопасный суффикс tmp-имени из пользовательского file_name.

    Контракт: результат либо пуст, либо «.» + [a-z0-9]{1,12} —
    в tmp-пути (os.path.join("/tmp", f"doc_...{suffix}")) нет ни
    разделителей, ни «..», ни юникод-приёмников подделки (NFKD-нормализация
    до проверки: «pdf\u0304» → «pdf» теряет комбинирующий штрих и входит
    как легальный «pdf» — совпадает с буквой, а не с обходом).

    Скрытые файлы (".bashrc") — Path.suffix у них и так пуст; здесь то же.
    """
    try:
        if not file_name:
            return ""
        name = unicodedata.normalize("NFKD", str(file_name))
        name = name.encode("ascii", "ignore").decode("ascii")
        name = name.strip().lower()
        # только последний сегмент имени — слэши и «..» отбрасываются
        # вместе с правой частью перед последним «/» или «\\»
        name = re.split(r"[/\\]+", name)[-1]
        # последний «.» — кандидаты на суффикс; без точки или «..»-хвост — нет
        dot = name.rfind(".")
        if dot <= 0:  # нет точки / точка в начале (скрытый файл) / только «.»
            return ""
        ext = name[dot + 1:]
        if not _EXT_SAFE_RE.match(ext):
            return ""
        return "." + ext
    except Exception:  # noqa: BLE001 — суффикс не может уронить скачивание
        return ""


# ── Гвард метаданных (вызов ДО скачивания) ──────────────────────────────────

def check_meta(file_size, file_name):
    """Проверка метаданных файла до скачивания.

    Возвращает (ok, reason): reason — человекочитаемая причина отказа
    (попадает в сообщение роута и audit media_rejected) или "".
    file_size может быть None (Telegram не всегда отдаёт) — тогда проверка
    размера переносится на streaming-фазу _tg_download_file (честно:
    отказ «размер неизвестен» не пишем — не отказ вовсе).
    """
    try:
        cap = max_file_bytes()
        if file_size is not None:
            try:
                sz = int(file_size)
            except (TypeError, ValueError):
                return False, "размер файла не распознан"
            if sz > cap:
                return False, (f"файл {sz} байт превышает капу {cap} байт"
                               " (TG_MAX_FILE_BYTES) — скачивание отклонено до загрузки")
        ext = safe_suffix(file_name)
        if not ext:
            return False, ("расширение файла не распознано или запрещено "
                           "(allowlist doc_extract + TG_DOC_EXT_EXTRA)")
        if ext not in allowed_exts():
            return False, (f"расширение {ext} не в allowlist — скачивание "
                           "отклонено до загрузки")
        return True, ""
    except Exception as e:  # noqa: BLE001 — гвард не роняет ingest
        return False, f"media_guard не смог разобрать метаданные: {str(e)[:120]}"

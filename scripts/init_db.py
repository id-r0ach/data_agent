"""Инициализация хранилища: ``storage/meta.db`` и ``storage/datasets.db``.

Запуск (идемпотентен):

    python scripts/init_db.py
    python scripts/init_db.py --storage-dir ./storage --quiet

Источник схемы: ``specs/001-data-agent-mvp/data-model.md`` §3 и §4,
контракт — ``contracts/storage-contracts.md`` §1 и §5.
"""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys
from pathlib import Path

# Скрипт запускается как файл, поэтому корень проекта добавляется в путь явно:
# иначе импорт data_layer зависит от текущего рабочего каталога.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from data_layer.db import (  # noqa: E402
    META_SCHEMA_VERSION,
    DatasetWriter,
    MetaWriter,
    SchemaVersionError,
    Settings,
    init_storage,
)


def _configure_console() -> None:
    """Включает UTF-8 в выводе консоли.

    На Windows консоль по умолчанию работает в cp1251/cp866, из-за чего русские
    сообщения скрипта превращаются в «кракозябры». Переключение безопасно: при
    отсутствии атрибута (перенаправленный вывод, тестовый перехват) оно пропускается.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8", errors="replace")


def _integrity_check(path: Path) -> str:
    """Возвращает результат ``PRAGMA integrity_check`` для файла базы."""
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        connection.close()


def _journal_mode(path: Path) -> str:
    """Текущий режим журнала базы."""
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        connection.close()


def _foreign_keys(settings: Settings, path: Path) -> int:
    """Возвращает ``PRAGMA foreign_keys`` для соединения, созданного как рабочее.

    Важно: ``foreign_keys`` — настройка СОЕДИНЕНИЯ, а не файла. Проверка на «сыром»
    ``sqlite3.connect`` всегда даёт 0 и вводит в заблуждение, поэтому используется
    та же фабрика, что и в приложении.
    """
    factory = MetaWriter if path == settings.meta_db_path else DatasetWriter
    with factory(settings) as connection:
        row = connection.execute("PRAGMA foreign_keys").fetchone()
    return int(row[0]) if row else -1


def _table_count(path: Path) -> int:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        connection.close()


def _schema_version(path: Path) -> str:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("SELECT MAX(version) FROM schema_migration").fetchone()
        return str(row[0]) if row and row[0] is not None else "—"
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Создание и проверка хранилища прототипа «Дата-агент»."
    )
    parser.add_argument(
        "--storage-dir",
        type=Path,
        default=None,
        help="Каталог хранилища (по умолчанию ./storage рядом с корнем проекта).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Не печатать отчёт (только код возврата).",
    )
    args = parser.parse_args(argv)
    _configure_console()

    settings = (
        Settings.from_storage_dir(args.storage_dir)
        if args.storage_dir is not None
        else Settings.default()
    )

    try:
        init_storage(settings)
    except SchemaVersionError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 2

    # --- Проверка результата -------------------------------------------------
    checks: list[tuple[str, str]] = [
        ("meta.db: integrity_check", _integrity_check(settings.meta_db_path)),
        ("datasets.db: integrity_check", _integrity_check(settings.datasets_db_path)),
        ("meta.db: journal_mode", _journal_mode(settings.meta_db_path)),
        ("meta.db: foreign_keys", str(_foreign_keys(settings, settings.meta_db_path))),
        ("meta.db: таблиц", str(_table_count(settings.meta_db_path))),
        ("meta.db: schema_migration", _schema_version(settings.meta_db_path)),
        ("datasets.db: journal_mode", _journal_mode(settings.datasets_db_path)),
        ("datasets.db: foreign_keys", str(_foreign_keys(settings, settings.datasets_db_path))),
        ("datasets.db: таблиц", str(_table_count(settings.datasets_db_path))),
    ]

    if not args.quiet:
        print(f"Хранилище: {settings.storage_dir}")
        for label, value in checks:
            print(f"  {label:32} {value}")
        print(f"  ожидаемая версия схемы:          {META_SCHEMA_VERSION}")

    # --- Вердикт -------------------------------------------------------------
    failures: list[str] = []
    for label, value in checks:
        if "integrity_check" in label and value != "ok":
            failures.append(f"{label}={value}")
        elif label.endswith("journal_mode"):
            expected = "wal" if label.startswith("meta.db") else "delete"
            if value.lower() != expected:
                failures.append(f"{label}={value}, ожидалось {expected}")
        elif label.endswith("foreign_keys") and value != "1":
            failures.append(f"{label}={value}, ожидалось 1")
        elif label.endswith("таблиц") and int(value) == 0:
            failures.append(f"{label}=0")
        elif label.endswith("schema_migration") and value != str(META_SCHEMA_VERSION):
            failures.append(f"{label}={value}, ожидалось {META_SCHEMA_VERSION}")

    if failures:
        print("ПРОВАЛ: " + "; ".join(failures), file=sys.stderr)
        return 1

    if not args.quiet:
        print("OK: хранилище готово.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
